from __future__ import annotations

import json
import time
import uuid
from itertools import islice
from pathlib import Path

from .config import AgentConfig
from .contracts import (CellRef, DetectionBatch, IssueDraft, NextAction, RepairProposal,
                        RequestAnalysis, RequestItem, RequestSpec, RuleDraft, RuleSpec, unique, utc_now)
from .csv_io import InputError, load_csv
from .evidence import EvidenceStore
from .exporter import IntegrityError, build_coverage, export, finalize_issues
from .model_adapter import BudgetExhausted, ModelError, ModelSession, ResponseRejected
from .progressive import BlockReview
from .repairs import PatchManager
from .rules import PARAMETERS, matches, row_ranges, validate_filters, validate_rule
from .tools import TOOL_ARGUMENTS, Tools


class Controller:
    def __init__(self, config: AgentConfig, adapter=None):
        self.config, self.adapter = config, adapter
        self.started, self.started_at = time.monotonic(), utc_now()
        self.trace, self.diagnostics, self.batches, self.issues = [], [], [], {}
        self.issue_index = {}
        self.request_spec = None
        self.partial = False
        self.unavailable = False
        self.request_item_evidence = {}
        self.model = ModelSession(config, adapter, self.started, self.trace)
        self.state = "created"

    def phase(self, name):
        self.state = name
        self.trace.append({"event": "phase", "phase": name, "timestamp": utc_now()})

    def diagnostic(self, code, phase, message, severity="warning"):
        self.diagnostics.append({"code": code, "phase": phase, "severity": severity, "message": message})

    def recover_or_stop(self, error, phase):
        # An elapsed deadline applies to every remaining investigation step.
        # Propagate it once to execute(), which still finalizes and exports.
        if isinstance(error, BudgetExhausted) and self.model.remaining_seconds <= 0:
            self.state = phase
            raise error
        self.model_failure(error, phase)

    def model_failure(self, error, phase):
        self.partial = True
        if isinstance(error, ResponseRejected):
            # Discard only the rejected response. Other independent calls remain usable.
            self.diagnostic("model_response_rejected", phase, str(error))
            return
        code = "budget_exhausted" if isinstance(error, BudgetExhausted) else "model_unavailable"
        self.unavailable = not isinstance(error, BudgetExhausted)
        self.diagnostic(code, phase, str(error))
        for issue in self.issues.values():
            issue["unresolved_reason"] = issue["unresolved_reason"] or code

    def checkpoint(self):
        if self.model.remaining_seconds <= 0:
            raise BudgetExhausted("analysis elapsed-time budget exhausted")

    def verify_request(self, analysis):
        for category in ("directives", "hypotheses", "constraints", "unresolved_items"):
            for item in getattr(analysis, category):
                self.store.span(item.span)
                if len(set(item.target_column_ids)) != len(item.target_column_ids):
                    raise ValueError("duplicate request target columns")
                for col_id in item.target_column_ids:
                    col = self.snapshot.column_index(col_id)
                    name = self.snapshot.header[col]
                    same_name = [self.snapshot.column_ids[i] for i, n in enumerate(self.snapshot.header) if n == name]
                    if item.binding_status == "resolved" and len(same_name) > 1 and col_id not in item.span.quote and not set(same_name) <= set(item.target_column_ids):
                        raise ValueError("ambiguous duplicate header binding; use explicit column IDs or mark ambiguous")
                validate_filters(item.parameters.row_filters, self.snapshot)
                fmt = item.parameters.target_format
                if fmt and fmt.operation in PARAMETERS:
                    PARAMETERS[fmt.operation].model_validate(fmt.options)
                mappings = {}
                for mapping in item.parameters.value_mapping:
                    if mapping.from_value in mappings and mappings[mapping.from_value] != mapping.to_value:
                        raise ValueError("contradictory explicit mappings must remain ambiguous")
                    mappings[mapping.from_value] = mapping.to_value
        if len(set(analysis.intent)) != len(analysis.intent):
            raise ValueError("duplicate request intent")

    def interpret(self):
        analysis = self.model.call("request", {"user_request": self.request, "columns": self.snapshot.columns}, RequestAnalysis, self.verify_request)
        categories = {}
        count = 0
        for category in ("directives", "hypotheses", "constraints", "unresolved_items"):
            categories[category] = []
            for draft in getattr(analysis, category):
                item = RequestItem(item_id=f"q{count:06d}", **draft.model_dump())
                count += 1
                categories[category].append(item)
                self.request_item_evidence[item.item_id] = self.store.span(item.span)
                if item.binding_status != "resolved" or category == "unresolved_items":
                    self.diagnostic("unresolved_request_item", "request", f"{item.item_id}: {item.binding_status}")
                    self.partial = True
        self.request_spec = RequestSpec(intent=analysis.intent, **categories)
        self.manager.request_spec = self.request_spec

    def add_issue(self, draft):
        self.store.validate_draft(draft)
        evidence_ids = list(draft.evidence_ids)
        if draft.model_claim:
            evidence_ids = unique(evidence_ids + [self.store.prior(draft.model_claim)])
        status = draft.detection_status
        if not any(self.store.items[i]["kind"] != "model_prior" for i in evidence_ids):
            status = "suspected"
        signature = (draft.scope, draft.error_type, frozenset(draft.related_cells))
        if signature in self.issue_index:
            issue = self.issue_index[signature]
            if issue["detection_status"] != "dismissed":
                issue["detection_evidence_ids"] = unique(issue["detection_evidence_ids"] + evidence_ids)
                if status == "confirmed":
                    issue["detection_status"] = "confirmed"
                    issue["localized_error_cells"] = unique_cells(issue["localized_error_cells"] + [c.model_dump() for c in draft.localized_error_cells])
                return issue
        identifier = f"i{len(self.issues):06d}"
        issue = {"issue_id": identifier, "scope": draft.scope, "error_type": draft.error_type,
                 "detection_status": status, "related_cells": [c.model_dump() for c in draft.related_cells],
                 "localized_error_cells": [c.model_dump() for c in draft.localized_error_cells],
                 "detection_evidence_ids": evidence_ids, "repair_evidence_ids": [], "repair_status": "not_attempted",
                 "cell_outcomes": [], "decision_reason": draft.rationale, "unresolved_reason": None,
                 "linked_patch_ids": []}
        self.issues[identifier] = self.issue_index[signature] = issue
        return issue

    def rule_origin(self, draft):
        if self.request_spec:
            for item in self.request_spec.directives + self.request_spec.constraints:
                fmt = item.parameters.target_format
                if (item.binding_status == "resolved" and fmt and fmt.operation == draft.template and
                    item.target_column_ids == draft.column_ids and item.parameters.row_filters == draft.filters and
                    PARAMETERS[draft.template].model_validate(fmt.options) == PARAMETERS[draft.template].model_validate(draft.parameters) and
                    self.request_item_evidence[item.item_id] in draft.evidence_ids):
                    return "user_instruction"
        return "model_hypothesis"

    def register_rule(self, draft, origin=None):
        origin = origin or self.rule_origin(draft)
        for rule in self.tools.rules.values():
            if all(getattr(rule, k) == getattr(draft, k) for k in ("template", "column_ids", "parameters", "filters")) and rule.origin == origin:
                return rule.rule_id
        identifier = f"u{len(self.tools.rules):06d}"
        rule = RuleSpec(rule_id=identifier, origin=origin, status="validated", **draft.model_dump())
        self.tools.register_rule(rule)
        return identifier

    def collect_rule_findings(self, result):
        for finding in result["findings"]:
            self.add_issue(IssueDraft(scope=finding["scope"], error_type=finding["template"],
                detection_status="confirmed" if finding["confirmed"] else "suspected",
                related_cells=[CellRef.model_validate(c) for c in finding["cells"]],
                localized_error_cells=[CellRef.model_validate(c) for c in finding["localized"]],
                evidence_ids=unique(finding["evidence_ids"]), rationale="Registered rule returned a violation/candidate on the original table."))

    def initial_rules(self, detect=True):
        identifiers = []
        for template, parameters in (("representation_consistency", {"normalizer": "trim_outer_whitespace", "require_normalized": False}),
                                     ("rare_value_candidate", {"max_frequency_ratio": 0.01, "min_total_count": 20})):
            if detect:
                identifiers.append(self.register_rule(RuleDraft(template=template, column_ids=self.snapshot.column_ids, parameters=parameters), "builtin_general"))
        if self.request_spec:
            for category in ("directives", "constraints", "hypotheses"):
                if not detect and category == "hypotheses":
                    continue
                for item in getattr(self.request_spec, category):
                    fmt = item.parameters.target_format
                    if item.binding_status == "resolved" and item.target_column_ids and fmt and fmt.operation in PARAMETERS:
                        draft = RuleDraft(template=fmt.operation, column_ids=item.target_column_ids, parameters=fmt.options,
                                          filters=item.parameters.row_filters, evidence_ids=[self.request_item_evidence[item.item_id]])
                        identifiers.append(self.register_rule(draft, "model_hypothesis" if category == "hypotheses" else "user_instruction"))
        if detect:
            self.collect_rule_findings(self.tools.invoke("run_rules", {"rule_ids": unique(identifiers)}))

    def policy_candidates(self):
        if not self.request_spec or "repair" not in self.request_spec.intent:
            return
        operations = {"explicit_mapping", "trim_outer_whitespace", "normalize_case", "normalize_number", "replace_literal"}
        directives = sorted(self.request_spec.directives, key=lambda i: i.span.start)
        if not directives:
            return
        for row, record in enumerate(self.snapshot.rows):
            self.checkpoint()
            for col, before in enumerate(record):
                cell = self.snapshot.ref(row, col)
                current, steps, evidence_ids = before, [], [self.store.cell(cell)]
                for item in directives:
                    if item.binding_status != "resolved" or cell.column_id not in item.target_column_ids or not matches(record, item.parameters.row_filters, self.snapshot):
                        continue
                    fmt = item.parameters.target_format
                    operation = "explicit_mapping" if item.parameters.value_mapping else (fmt.operation if fmt else None)
                    if operation not in operations:
                        continue
                    evidence = self.request_item_evidence[item.item_id]
                    # The issue placeholder is not executed; this invokes only the registered transformation validator.
                    proposal = RepairProposal(expected_dataset_version=0, operation_type=operation,
                        parameters={"request_item_id": item.item_id}, changes=[{"cell": cell.model_dump(), "expected_before": current, "proposed_after": current}],
                        issue_ids=["placeholder"], evidence_ids=[evidence_ids[0], evidence])
                    try:
                        after = self.manager.expected_values(proposal)[cell]
                    except (ValueError, KeyError, TypeError, TimeoutError):
                        continue
                    if current != after:
                        steps.append({"operation_type": operation, "request_item_id": item.item_id})
                        current = after
                        evidence_ids = unique(evidence_ids + [evidence])
                if before == current or not steps:
                    continue
                issue = self.add_issue(IssueDraft(scope="cell", error_type="user_policy", detection_status="confirmed",
                    related_cells=[cell], localized_error_cells=[cell], evidence_ids=evidence_ids,
                    rationale="Verified explicit user transformation differs from the original representation."))
                params = {"request_item_id": steps[0]["request_item_id"]} if len(steps) == 1 else {"steps": steps}
                self.manager.propose(RepairProposal(expected_dataset_version=0, operation_type=steps[-1]["operation_type"],
                    parameters=params, changes=[{"cell": cell.model_dump(), "expected_before": before, "proposed_after": current}],
                    issue_ids=[issue["issue_id"]], evidence_ids=evidence_ids))

    def action_payload(self, issue, history):
        policy = self.config.policy
        actions = ["call_tool", "finish_review"]
        if policy.rule_detection:
            actions.append("propose_rule")
        if policy.independent_llm_detection:
            actions.append("propose_issue")
        payload = {"user_request": self.request, "request_spec": self.request_spec.model_dump() if self.request_spec else None,
                "request_evidence": self.request_item_evidence,
                "columns": self.snapshot.columns, "profile": bounded_context(self.profile),
                "issue": issue, "dataset_version": self.manager.version,
                "available_issues": [{k: i[k] for k in ("issue_id", "scope", "detection_status", "related_cells", "localized_error_cells")} for i in list(self.issues.values())[:40]],
                "available_evidence": bounded_context(self.store.summary(unique(issue["detection_evidence_ids"] + issue["repair_evidence_ids"] + list(self.request_item_evidence.values())))) if issue else bounded_context(self.store.summary()[:30]),
                "history": bounded_context(history),
                "allowed_actions": actions + (["propose_patch", "defer_issue"] if issue else []),
                "tools": {**{name: list(model.model_fields) for name, model in TOOL_ARGUMENTS.items()}, "preview_patch": ["proposal"], "validate_patch": ["proposal"]},
                "rule_parameters": {name: list(model.model_fields) for name, model in PARAMETERS.items()},
                "registered_rules": list(self.tools.rules),
                "budgets": {"remaining_calls": self.config.budget.max_llm_calls - self.model.calls,
                            "remaining_seconds": (max(0, self.model.remaining_seconds)
                                                  if self.config.budget.max_elapsed_seconds is not None else None),
                            "max_candidates_per_issue": self.config.policy.max_candidates_per_issue}}

        inspect_schema = TOOL_ARGUMENTS["inspect_csv"].model_json_schema()["properties"]
        payload["tools"]["inspect_csv"] = inspect_schema
        payload["input_handle"] = inspect_schema["handle"]["const"]
        payload["inspection"] = {"parsing_status": "valid", "data_row_count": len(self.snapshot.rows)}
        if not policy.rule_detection:
            payload["tools"].pop("run_rules", None)
            payload["rule_parameters"] = {}
        # Drop optional previews, never the issue being investigated or its evidence.
        for key in ("available_issues", "available_evidence", "profile", "history"):
            if self.model.fits("investigate", payload, NextAction):
                break
            if key == "available_evidence" and issue:
                continue
            if key == "profile":
                payload[key] = self.compact_profile(self.snapshot.column_ids)
            elif key == "history" and history:
                self.fit_latest_result(payload, history[-1])
            else:
                payload[key] = []
            payload.setdefault("abridged", []).append(key)
        return payload

    def fit_latest_result(self, payload, latest):
        """Keep an explicitly partial view of the latest observation and its real evidence IDs."""
        result = latest.get("result", {})
        entry = {"truncated": True, "action": bounded_context(latest.get("action"))}
        payload["history"] = [entry]
        for field in ("records", "findings", "groups"):
            rows = result.get(field)
            if not isinstance(rows, list) or not rows:
                continue
            preview = {"truncated": True, "returned_count": len(rows)}
            entry["result"] = preview
            for size in (8, 4, 2, 1):
                preview[field] = bounded_context(rows[:size])
                if self.model.fits("investigate", payload, NextAction):
                    return
            if field == "records" and rows[0].get("cells"):
                row = rows[0]
                for size in (4, 2, 1):
                    preview[field] = [{"row_id": row["row_id"], "truncated": True,
                                       "cells": bounded_context(row["cells"][:size])}]
                    if self.model.fits("investigate", payload, NextAction):
                        return
            del preview[field]
            return
        compact = bounded_context(latest)
        payload["history"] = [compact]
        if not self.model.fits("investigate", payload, NextAction):
            entry["result"] = {"truncated": True, "evidence_ids": result.get("evidence_ids", [])[:4]}
            payload["history"] = [entry]

    def validate_action(self, response, issue=None):
        action = response.next_action
        name = action.action
        if not self.config.policy.rule_detection and (name == "propose_rule" or (name == "call_tool" and action.tool == "run_rules")):
            raise ValueError("rule detection is disabled")
        if not self.config.policy.independent_llm_detection and name == "propose_issue":
            raise ValueError("independent issue detection is disabled")
        if issue is None and name in {"propose_patch", "defer_issue"}:
            raise ValueError("action is not allowed during global review")
        if name == "call_tool":
            self.tools.validate_arguments(action.tool, action.arguments)
        elif name == "propose_rule":
            self.store.validate_refs(action.rule.evidence_ids)
            validate_rule(RuleSpec(rule_id="pending", origin=self.rule_origin(action.rule), status="validated", **action.rule.model_dump()), self.snapshot)
        elif name == "propose_issue":
            self.store.validate_draft(action.issue)
        elif name == "propose_patch":
            self.manager.validate_references(action.proposal)
            if issue["issue_id"] not in action.proposal.issue_ids:
                raise ValueError("patch must reference the investigated issue")
        elif name == "defer_issue":
            if action.issue_id != issue["issue_id"]:
                raise ValueError("decision must reference the investigated issue")
            self.store.validate_refs(action.evidence_ids)
            if action.disposition == "confirmed" and not any(self.store.items[i]["kind"] != "model_prior" for i in action.evidence_ids):
                raise ValueError("model-prior-only evidence cannot confirm a repair target")

    def investigate(self, issue=None):
        history, seen = [], set()
        lookups = 0
        lookup_limit = self.config.policy.max_additional_investigation_rounds + (1 if issue is None else 0)
        limit = lookup_limit + self.config.policy.max_candidates_per_issue + 1
        for _ in range(limit):
            payload = self.action_payload(issue, history)
            payload["budgets"]["remaining_investigation_rounds"] = lookup_limit - lookups
            def validate(response):
                self.validate_action(response, issue)
                if response.next_action.action in {"call_tool", "propose_rule"} and lookups >= lookup_limit:
                    raise ValueError("additional investigation budget exhausted; decide or defer")
            response = self.model.call("investigate", payload, NextAction, validate)
            action = response.next_action
            self.trace.append({"event": "action", "action": action.action, "issue_id": issue["issue_id"] if issue else None})
            fingerprint = json.dumps(action.model_dump(), sort_keys=True, ensure_ascii=False)
            if fingerprint in seen:
                if issue:
                    issue["unresolved_reason"] = "insufficient_evidence"
                self.diagnostic("repeated_action_stopped", "investigate", "Repeated action without new evidence/candidate stopped.", "info")
                return
            seen.add(fingerprint)
            name = action.action
            if name == "finish_review":
                return
            if name == "call_tool":
                lookups += 1
                result = self.tools.invoke(action.tool, action.arguments)
                if action.tool == "run_rules":
                    self.collect_rule_findings(result)
                history.append({"action": action.model_dump(), "result": result})
            elif name == "propose_rule":
                lookups += 1
                identifier = self.register_rule(action.rule)
                result = self.tools.invoke("run_rules", {"rule_ids": [identifier]})
                self.collect_rule_findings(result)
                history.append({"rule_id": identifier, "result": result})
            elif name == "propose_issue":
                added = self.add_issue(action.issue)
                history.append({"issue_id": added["issue_id"]})
            elif name == "propose_patch":
                try:
                    patch = self.manager.propose(action.proposal)
                    validation = self.tools.invoke("validate_patch", {"proposal": action.proposal.model_dump()})
                    if not validation["applicable"]:
                        patch["validation_results"].extend(validation["checks"])
                        self.manager.event(patch, "rejected", "investigation-time validation failed")
                    history.append({"patch_id": patch["patch_id"], "validation": validation})
                    if sum(issue["issue_id"] in p["issue_ids"] for p in self.manager.patches) >= self.config.policy.max_candidates_per_issue:
                        return
                except ValueError:
                    issue["unresolved_reason"] = "conflicting_candidates"
                    return
            elif name == "defer_issue":
                issue["decision_reason"] = action.reason
                issue["detection_evidence_ids"] = unique(issue["detection_evidence_ids"] + action.evidence_ids)
                if action.disposition == "dismissed":
                    for patch in self.manager.patches:
                        if issue["issue_id"] in patch["issue_ids"]:
                            if patch["status"] == "applied":
                                self.manager.revert(patch["patch_id"], "linked issue dismissed")
                            elif patch["status"] in {"proposed", "validated"}:
                                self.manager.event(patch, "rejected", "linked issue dismissed")
                    issue["detection_status"], issue["localized_error_cells"] = "dismissed", []
                elif action.disposition in {"confirmed", "suspected"}:
                    issue["detection_status"] = action.disposition
                issue["unresolved_reason"] = "insufficient_evidence" if action.disposition == "unresolved" else None
                return
        if issue:
            issue["unresolved_reason"] = "budget_exhausted"
        self.partial = True
        self.diagnostic("investigation_limit", "investigate", "Investigation action budget reached before finish_review.")

    def compact_profile(self, columns):
        return {c: {k: v for k, v in self.profile[c].items() if k != "top_values"} for c in columns}

    def semantic_payload(self, records, columns):
        return {"user_request": self.request, "request_spec": self.request_spec.model_dump() if self.request_spec else None,
                "columns": [c for c in self.snapshot.columns if c["column_id"] in columns],
                "profile": self.compact_profile(columns), "records": records}

    def semantic_batches(self):
        pending = []

        def record(row, columns):
            cells = []
            for col in columns:
                cell = self.snapshot.ref(row, self.snapshot.column_index(col))
                cells.append({"cell": cell.model_dump(), "value": self.snapshot.value(cell), "evidence_id": self.store.cell(cell), "truncated": False})
            return {"row_id": f"r{row:06d}", "cells": cells}

        for row in range(len(self.snapshot.rows)):
            full = record(row, self.snapshot.column_ids)
            if self.model.fits("detect", self.semantic_payload([full], self.snapshot.column_ids), DetectionBatch):
                if pending and not self.model.fits("detect", self.semantic_payload(pending + [full], self.snapshot.column_ids), DetectionBatch):
                    yield pending, self.snapshot.column_ids, []
                    pending = []
                pending.append(full)
            else:
                if pending:
                    yield pending, self.snapshot.column_ids, []
                    pending = []
                for col in self.snapshot.column_ids:
                    single = record(row, [col])
                    cell_data = single["cells"][0]
                    while not self.model.fits("detect", self.semantic_payload([single], [col]), DetectionBatch) and cell_data["value"]:
                        cell_data["value"] = cell_data["value"][:len(cell_data["value"]) // 2]
                        cell_data["truncated"] = True
                    if not self.model.fits("detect", self.semantic_payload([single], [col]), DetectionBatch):
                        self.partial = True
                        self.diagnostic("unpresented_cell", "detect", f"{single['row_id']}/{col}: context exceeds token budget even without cell value.")
                        continue
                    truncated = [cell_data["cell"]] if cell_data["truncated"] else []
                    if truncated:
                        self.partial = True
                        self.diagnostic("truncated_cell_context", "detect", f"{single['row_id']}/{col}: only a marked preview was presented.")
                    yield [single], [col], truncated
        if pending:
            yield pending, self.snapshot.column_ids, []

    def semantic_review(self, batches=None):
        for records, columns, truncated in (self.semantic_batches() if batches is None else batches):
            batch = {"batch_id": f"b{len(self.batches):06d}", "row_ranges": row_ranges([int(r["row_id"][1:]) for r in records]),
                     "column_ids": columns, "truncated_cells": truncated, "response_valid": False, "status": "failed"}
            began_calls = self.model.calls
            try:
                def validate(result):
                    for draft in result.issues:
                        self.store.validate_draft(draft)
                response = self.model.call("detect", self.semantic_payload(records, columns), DetectionBatch, validate)
                self.tools.calls += 1
                for draft in response.issues:
                    self.add_issue(draft)
                batch.update(response_valid=True, status="partial" if truncated else "completed")
            except ModelError as error:
                if self.model.calls > began_calls:
                    if not self.model.last_request_presented:
                        self.trace.append({"event": "semantic_delivery_unconfirmed", "planned_row_ranges": batch["row_ranges"], "planned_column_ids": columns})
                        batch.update(row_ranges=[], column_ids=[], truncated_cells=[])
                    self.batches.append(batch)
                    self.tools.model_batch_ledger.append(json.loads(json.dumps(batch)))
                self.recover_or_stop(error, "detect")
                if isinstance(error, ResponseRejected):
                    continue
                return
            self.batches.append(batch)
            self.tools.model_batch_ledger.append(json.loads(json.dumps(batch)))

    def report(self, status, stop_reason, issues=None, changes=None):
        snapshot = getattr(self, "snapshot", None)
        tools = getattr(self, "tools", None)
        active = [i for i in (issues or []) if i["detection_status"] != "dismissed"]
        return {"schema_version": "1.0.0", "run": {"run_id": self.run_id, "status": status,
            "started_at": self.started_at, "finished_at": utc_now(), "stop_reason": stop_reason,
            "model": {"model_id": self.config.model.model_id, "adapter": self.config.model.adapter,
                      "settings": {"prompt_version": "1.0.0", "policy_version": "1.0.0", "token_count_method": self.model.counter.method,
                                   "adapter_version": "1.0.0", "budget": self.config.budget.model_dump(), "policy": self.config.policy.model_dump(),
                                   "structured_output": self.config.model.structured_output,
                                   "generation_parameters": self.config.model.generation_parameters}}},
            "input_table": snapshot.metadata() if snapshot else None,
            "request": {"text": self.request, "spec": self.request_spec.model_dump() if self.request_spec else None},
            "output": {"csv_filename": None, "csv_digest": None}, "issues": issues or [],
            "evidence": list(self.store.items.values()) if snapshot else [],
            "patches": self.manager.patches if snapshot else [], "net_changes": changes or [],
            "coverage": build_coverage(snapshot, tools.rule_runs, self.batches) if snapshot else None,
            "execution_summary": {"llm_calls": self.model.calls, "tool_calls": tools.calls if tools else 0,
                "input_tokens": self.model.input_tokens if self.model.usage_known and self.model.calls else None,
                "output_tokens": self.model.output_tokens if self.model.usage_known and self.model.calls else None,
                "elapsed_seconds": max(0, time.monotonic() - self.started), "issue_count": len(active),
                "applied_cell_changes": len(changes or []), "unresolved_issue_count": sum(i["detection_status"] == "confirmed" and i["repair_status"] in {"unresolved", "partially_applied"} for i in active),
                "suspected_issue_count": sum(i["detection_status"] == "suspected" for i in active)}, "diagnostics": self.diagnostics}

    def standard_review(self):
        batches = self.semantic_batches()
        if (self.config.policy.independent_llm_detection and not self.unavailable
                and self.config.policy.prioritize_first_semantic_batch):
            # Resume this exact iterator later so the first batch cannot be reviewed twice.
            self.semantic_review(islice(batches, 1))
        if self.request_spec and not self.unavailable:
            try:
                self.investigate()
            except ModelError as error:
                self.recover_or_stop(error, "investigate")
        if self.config.policy.independent_llm_detection and not self.unavailable:
            self.semantic_review(batches)
        self.phase("investigate")
        if self.request_spec and not self.unavailable:
            # New issues discovered while investigating are queued, with the same global budgets.
            visited = set()
            while True:
                remaining = [i for i in self.issues if i not in visited]
                if not remaining:
                    break
                identifier = remaining[0]
                visited.add(identifier)
                issue = self.issues[identifier]
                if issue["detection_status"] == "dismissed":
                    continue
                if issue["error_type"] == "user_policy" and any(identifier in p["issue_ids"] for p in self.manager.patches):
                    continue
                try:
                    self.investigate(issue)
                except ModelError as error:
                    self.recover_or_stop(error, "investigate")
                    if isinstance(error, ResponseRejected):
                        issue["unresolved_reason"] = "validation_failed"
                        continue
                    break

    def execute(self, input_path, request, output_dir):
        self.run_id, self.request = "run_" + uuid.uuid4().hex, request
        output_dir = Path(output_dir)
        if output_dir.exists() or output_dir.resolve() == Path(input_path).resolve():
            raise FileExistsError("output directory must be new and distinct from input")
        exit_code = 0
        try:
            self.phase("load")
            self.snapshot = load_csv(Path(input_path), self.config.csv)
            self.store = EvidenceStore(self.snapshot, request, self.config.model.model_id)
            self.tools = Tools(self.snapshot, self.store, self.trace)
            self.tools.checkpoint = self.checkpoint
            self.manager = PatchManager(self.snapshot, self.store, self.tools, None, self.issues, self.config.policy.max_candidates_per_issue,
                                        supported_formats=self.config.policy.supported_format_repairs)
            self.tools.repairs = self.manager
            self.tools.invoke("inspect_csv", {"handle": "input"})
            self.phase("profile")
            self.profile = self.tools.invoke("profile_columns", {"column_ids": self.snapshot.column_ids})["columns"]
            self.phase("request")
            try:
                self.interpret()
            except ModelError as error:
                self.recover_or_stop(error, "request")
            self.phase("detect")
            self.trace.append({"event": "detection_paths", "rule_detection": self.config.policy.rule_detection,
                               "independent_llm_detection": self.config.policy.independent_llm_detection})
            # Register explicit invariants for post-patch checks even when rule detection is off.
            self.initial_rules(detect=self.config.policy.rule_detection)
            if self.config.policy.rule_detection:
                self.policy_candidates()
            if (self.config.policy.progressive_batch_rows and self.config.policy.rule_detection
                    and self.config.policy.independent_llm_detection and not self.unavailable):
                BlockReview(self).run()
            else:
                self.standard_review()
            self.phase("repair")
            self.manager.commit_all(self.checkpoint)
            coverage = build_coverage(self.snapshot, self.tools.rule_runs, self.batches)
            if self.config.policy.independent_llm_detection and coverage["totals"]["model_unreviewed_unique_cells"]:
                self.partial = True
            issues, changes = finalize_issues(self.snapshot, self.manager)
            status = "partial" if self.partial else "completed"
            report = self.report(status, "planned_review_incomplete" if self.partial else "planned_review_finished", issues, changes)
            exit_code = 10 if self.partial else 0
        except BudgetExhausted as error:
            self.model_failure(error, self.state if self.state in {"load", "profile", "request", "detect", "investigate", "repair"} else "investigate")
            issues, changes = finalize_issues(self.snapshot, self.manager)
            report = self.report("partial", "budget_exhausted", issues, changes)
            exit_code = 10
        except InputError as error:
            self.diagnostic("input_error", "load", str(error), "error")
            report = self.report("failed", "input_error")
            exit_code = 3
        except Exception as error:
            self.diagnostic("execution_error", self.state if self.state in {"load", "request", "profile", "detect", "investigate", "repair"} else "export",
                            "Execution failed: " + type(error).__name__, "error")
            report = self.failure_report("execution_error")
            exit_code = 5
        self.phase("export")
        deadline = time.monotonic() + self.config.budget.finalization_timeout_seconds
        try:
            report = export(report, getattr(self, "snapshot", None), self.manager.rows if hasattr(self, "manager") else None,
                            getattr(self, "tools", None), output_dir,
                            self.trace if self.config.output.write_trace else None, deadline)
        except FileExistsError:
            raise
        except Exception as error:
            self.diagnostic("output_integrity_error", "export", "Output finalization failed: " + type(error).__name__, "error")
            report = self.failure_report("output_integrity_error")
            if time.monotonic() >= deadline:
                return report, 4
            export(report, getattr(self, "snapshot", None), self.snapshot.rows if hasattr(self, "snapshot") else None,
                   getattr(self, "tools", None), output_dir, None,
                   deadline)
            exit_code = 4
        return report, exit_code

    def failure_report(self, reason):
        if hasattr(self, "snapshot"):
            previous_tool_calls = self.tools.calls if hasattr(self, "tools") else 0
            self.store = EvidenceStore(self.snapshot, self.request, self.config.model.model_id)
            self.tools = Tools(self.snapshot, self.store, self.trace)
            self.tools.calls = previous_tool_calls
            self.manager = PatchManager(self.snapshot, self.store, self.tools, None, {})
            self.batches = []
        self.request_spec = None
        return self.report("failed", reason)


def unique_cells(values):
    return [c.model_dump() for c in dict.fromkeys(CellRef.model_validate(v) for v in values)]


def bounded_context(value):
    """Bound investigation context explicitly; these previews never count as semantic batch review."""
    if isinstance(value, str) and len(value) > 800:
        return {"preview": value[:800], "truncated": True, "original_characters": len(value)}
    if isinstance(value, list):
        values = [bounded_context(v) for v in value[:40]]
        return values if len(value) <= 40 else {"items": values, "truncated": True, "total_items": len(value)}
    if isinstance(value, dict):
        return {k: bounded_context(v) for k, v in value.items()}
    return value
