"""Review original row blocks, expanding validated column hypotheses across the snapshot."""
from __future__ import annotations

from copy import deepcopy

from .contracts import BatchReview, CellRef, IssueDraft, RepairProposal, RuleDraft
from .model_adapter import BudgetExhausted, ModelError, OutputTruncated, ResponseRejected
from .rules import row_ranges


def column_rule(test, column):
    if test == "nonempty":
        template, params = "required_value", {"missing_literals": [""]}
    elif test == "decimal":
        template, params = "parseable_number", {}
    else:
        template = "representation_consistency"
        params = ({"normalizer": "casefold", "require_normalized": False} if test == "case_variants"
                  else {"normalizer": test, "require_normalized": True})
    return RuleDraft(template=template, column_ids=[column], parameters=params)


class BlockReview:
    def __init__(self, controller):
        self.agent = controller
        self.snapshot = controller.snapshot
        self.policy = controller.config.policy
        self.active = {}

    def payload(self, rows, columns):
        a = self.agent
        col_numbers = [self.snapshot.column_index(c) for c in columns]
        changes = [[c.row_id, c.column_id, a.manager.value(c)] for c in a.manager.active_cells
                   if c.column_id in columns and self.snapshot.indices(c)[0] in rows]
        return {"user_request": a.request, "request_spec": a.request_spec.model_dump() if a.request_spec else None,
                "columns": [[column, self.snapshot.header[j]] for column, j in zip(columns, col_numbers)],
                "records": [[f"r{i:06d}", *(self.snapshot.rows[i][j] for j in col_numbers)] for i in rows],
                "current_changes": changes, "active_checks": [[c,t] for c,t in self.active if c in columns],
                "truncated": False}

    def fits(self, payload):
        return self.agent.model.fits("batch", payload, BatchReview)

    def blocks(self):
        # Choose each block after the previous one, including new checks and committed changes.
        start = 0
        columns = self.snapshot.column_ids
        total = len(self.snapshot.rows)
        while start < total:
            self.agent.checkpoint()
            low, high = 0, min(self.policy.progressive_batch_rows, total - start)
            if self.fits(self.payload(range(start, start + high), columns)):
                low = high
            else:
                while low < high:
                    mid = (low + high + 1) // 2
                    if self.fits(self.payload(range(start, start + mid), columns)):
                        low = mid
                    else:
                        high = mid - 1
            if low:
                yield range(start, start + low), columns
                start += low
            else:
                for column in columns:
                    yield range(start, start + 1), [column]
                start += 1

    def validate(self, reply, payload):
        columns = {c for c,_ in payload["columns"]}
        rows = {r[0] for r in payload["records"]}
        if payload["truncated"] and (reply.rules or reply.findings):
            raise ValueError("no inference from truncated previews")
        for rule in reply.rules:
            if rule.column_id not in columns:
                raise ValueError("rule refers to a column outside this batch")
        for item in reply.findings:
            if item.column_id not in columns or not set(item.row_ids) <= rows:
                raise ValueError("finding refers to a cell outside this batch")
            if len(set(item.row_ids)) != len(item.row_ids):
                raise ValueError("duplicate row in a batch finding")

    def record_findings(self, response):
        a = self.agent
        for finding in response.findings:
            for row_id in finding.row_ids:
                cell = CellRef(row_id=row_id, column_id=finding.column_id)
                a.add_issue(IssueDraft(scope="cell", error_type="semantic_review",
                    detection_status="suspected" if finding.model_claim else finding.status,
                    related_cells=[cell], localized_error_cells=[cell], evidence_ids=[a.store.cell(cell)],
                    rationale=finding.reason, model_claim=finding.model_claim))

    def apply_check(self, check):
        a = self.agent
        key = (check.column_id, check.test)
        if key in self.active:
            return
        rule = column_rule(check.test, check.column_id)
        identifier = a.register_rule(rule, "model_hypothesis")
        self.active[key] = identifier
        result = a.tools.invoke("run_rules", {"rule_ids": [identifier]})
        a.collect_rule_findings(result)
        operation = {"trim_outer_whitespace": "trim_outer_whitespace",
                     "canonical_decimal": "normalize_number"}.get(check.test)
        if not operation:
            return
        options = a.manager.supported_values(check.column_id, operation)
        for finding in result["findings"]:
            a.checkpoint()
            cell = CellRef.model_validate(finding["cells"][0])
            before = self.snapshot.value(cell)
            if before not in options or cell in a.manager.active_cells:
                continue
            after, witness = options[before]
            evidence = [a.store.cell(cell), *finding["evidence_ids"]]
            issue = a.add_issue(IssueDraft(scope="cell", error_type=rule.template,
                detection_status="confirmed", related_cells=[cell], localized_error_cells=[cell],
                evidence_ids=evidence, rationale="Verified format violation with the normalized spelling in the original column."))
            proposal = RepairProposal(expected_dataset_version=a.manager.version, operation_type=operation,
                parameters={"format_rule_id": identifier, "support_cell": witness.model_dump()},
                changes=[{"cell":cell.model_dump(), "expected_before":before, "proposed_after":after}],
                issue_ids=[issue["issue_id"]], evidence_ids=evidence+[a.store.cell(witness)])
            a.manager.apply(a.manager.propose(proposal))

    def review(self, rows, columns, turn):
        a = self.agent
        payload = self.payload(rows, columns)
        truncated = []
        if not self.fits(payload):
            if len(rows) != 1 or len(columns) != 1:
                # A follow-up can grow after changes. Preserve the first review and record the gap.
                a.partial = True
                a.diagnostic("investigation_limit", "investigate", "Updated block exceeds the prompt budget.")
                return None
            payload["truncated"] = True
            value = payload["records"][0]
            while value[1] and not self.fits(payload):
                value[1] = value[1][:len(value[1])//2]
            a.partial = True
            if not self.fits(payload):
                a.diagnostic("unpresented_cell", "detect", f"{value[0]}/{columns[0]} exceeds prompt budget.")
                return None
            truncated = [CellRef(row_id=value[0], column_id=columns[0]).model_dump()]
            a.diagnostic("truncated_cell_context", "detect", f"{value[0]}/{columns[0]} is a preview.")
        batch = dict(batch_id=f"b{len(a.batches):06d}", row_ranges=row_ranges(rows), column_ids=columns,
                     truncated_cells=truncated, response_valid=False, status="failed")
        calls = a.model.calls
        try:
            response = a.model.call("batch", payload, BatchReview, lambda r: self.validate(r, payload))
            batch.update(response_valid=True, status="partial" if truncated else "completed")
        except ModelError as exc:
            if not a.model.last_request_presented:
                a.trace.append(dict(event="semantic_delivery_unconfirmed", planned_row_ranges=batch["row_ranges"],
                                    planned_column_ids=columns))
                batch.update(row_ranges=[], column_ids=[], truncated_cells=[])
            if isinstance(exc, (BudgetExhausted, OutputTruncated)):
                raise
            a.recover_or_stop(exc, "detect")
            if isinstance(exc, ResponseRejected):
                a.trace.append(dict(event="block_rejected", batch_id=batch["batch_id"], reason=str(exc)))
            return None
        finally:
            if a.model.calls > calls:
                a.batches.append(batch)
                a.tools.model_batch_ledger.append(deepcopy(batch))
        self.record_findings(response)
        before = a.manager.version
        previous = len(self.active)
        for rule in response.rules:
            self.apply_check(rule)
        changed = a.manager.version != before
        a.trace.append(dict(event="block_result", batch_id=batch["batch_id"], row_ranges=batch["row_ranges"],
                            column_ids=columns, turn=turn, new_checks=len(self.active)-previous,
                            active_checks=len(self.active), version_before=before, version_after=a.manager.version,
                            changed=changed))
        return changed

    def finish_block(self, rows, columns, turn=0):
        a = self.agent
        for step in range(turn, 1 + self.policy.max_additional_investigation_rounds):
            try:
                if not self.review(rows, columns, step):
                    return
            except OutputTruncated as error:
                if len(rows) == len(columns) == 1:
                    a.recover_or_stop(error, "detect")
                    return
                split_rows = len(rows) > 1
                half = (len(rows) if split_rows else len(columns)) // 2
                a.trace.append(dict(event="split_block", reason="output_limit",
                                    axis="rows" if split_rows else "columns", at=half))
                parts = ([(rows[:half], columns), (rows[half:], columns)] if split_rows else
                         [(rows, columns[:half]), (rows, columns[half:])])
                for subset, fields in parts:
                    if not a.unavailable:
                        self.finish_block(subset, fields, step)
                return
        a.partial = True
        a.diagnostic("investigation_limit", "investigate", "Block changed on the last permitted review.")

    def run(self):
        a = self.agent
        # Resolved user transformations take precedence over inferred formats.
        a.manager.commit_all(a.checkpoint)
        for rows, columns in self.blocks():
            if a.unavailable:
                break
            self.finish_block(rows, columns)
