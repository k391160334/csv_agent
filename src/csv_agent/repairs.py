from __future__ import annotations

from copy import deepcopy
import json

from .contracts import CellRef, RepairProposal, unique, utc_now
from .rules import NumberFormat, canonical_number, check_pattern, evaluate_rule, has_leading_zero, matches, parse_number


class PatchManager:
    def __init__(self, snapshot, store, tools, request_spec, issues, max_candidates=3, supported_formats=False):
        self.snapshot, self.store, self.tools = snapshot, store, tools
        self.request_spec, self.issues = request_spec, issues
        self.rows = [list(row) for row in snapshot.rows]
        self.version = 0
        self.patches = []
        self.max_candidates = max_candidates
        self.post_apply_hook = None
        self._proposal_cache = {}
        self.active_cells = {}
        self.supported_formats = supported_formats
        self._format_cache = {}

    def supported_values(self, column_id, operation):
        """A source spelling must have an exact unchanged counterpart in this column."""
        key = column_id, operation
        if key in self._format_cache:
            return self._format_cache[key]
        changes = {}
        self._format_cache[key] = changes
        if (not self.supported_formats or self.request_spec is None or "repair" not in self.request_spec.intent
                or self.store.request or self.request_spec.directives or self.request_spec.unresolved_items
                or self.request_spec.constraints or self.request_spec.hypotheses):
            return changes
        col = self.snapshot.column_index(column_id)
        examples = {row[col]: self.snapshot.ref(i, col) for i, row in enumerate(self.snapshot.rows)}
        if operation == "normalize_number":
            # Permit only dropping fractional padding, never units, signs, IDs or rounding.
            try:
                if any(has_leading_zero(v) or not parse_number(v).is_finite() for v in examples if v):
                    return changes
            except ValueError:
                return changes
        for before in examples:
            if operation == "trim_outer_whitespace":
                after = before.strip(" \t")
                if after != before.strip():
                    continue
            elif operation == "normalize_number" and "." in before and before.endswith("0"):
                after = canonical_number(before)
                if "." not in after or before.rstrip("0") != after or parse_number(before) != parse_number(after):
                    continue
            else:
                continue
            if after and after != before and after in examples:
                changes[before] = (after, examples[after])
        return changes

    def supported_expected(self, proposal):
        params = proposal.parameters
        if set(params) != {"format_rule_id", "support_cell"} or len(proposal.changes) != 1:
            raise ValueError("format repair requires exactly one target and a verified counterpart")
        rule = self.tools.rules.get(params["format_rule_id"])
        change = proposal.changes[0]
        cell = change.cell
        mode = {"trim_outer_whitespace": "trim_outer_whitespace", "normalize_number": "canonical_decimal"}.get(proposal.operation_type)
        if (not mode or not rule or rule.origin != "model_hypothesis" or rule.template != "representation_consistency"
                or rule.column_ids != [cell.column_id] or rule.filters
                or rule.parameters != {"normalizer":mode, "require_normalized":True}):
            raise ValueError("unsupported format rule")
        match = self.supported_values(cell.column_id, proposal.operation_type).get(self.snapshot.value(cell))
        if not match or match[1].model_dump() != params["support_cell"]:
            raise ValueError("no matching original spelling")
        if not {self.store.cell(cell), self.store.cell(match[1])} <= set(proposal.evidence_ids):
            raise ValueError("format repair needs original and counterpart evidence")
        if not any(e["kind"] == "rule_result" and e["payload"]["rule_id"] == rule.rule_id
                   and e["payload"]["subject_cells"] == [cell.model_dump()]
                   for e in (self.store.items[k] for k in proposal.evidence_ids)):
            raise ValueError("format repair needs a matching rule observation")
        return {cell:match[0]}

    def value(self, cell):
        row, col = self.snapshot.indices(cell)
        return self.rows[row][col]

    def validate_references(self, proposal):
        self.store.validate_refs(proposal.evidence_ids)
        if len(set(proposal.issue_ids)) != len(proposal.issue_ids) or any(i not in self.issues for i in proposal.issue_ids):
            raise ValueError("unknown or duplicate issue reference")
        cells = [c.cell for c in proposal.changes]
        if len(set(cells)) != len(cells):
            raise ValueError("duplicate patch target")
        for cell in cells:
            self.snapshot.indices(cell)

    def directive(self, identifier):
        if self.request_spec is None:
            raise ValueError("no verified request specification")
        for item in self.request_spec.directives:
            if item.item_id == identifier and item.binding_status == "resolved":
                return item
        raise ValueError("repair must reference a resolved directive")

    def expected_values(self, proposal):
        parameters = proposal.parameters
        if "format_rule_id" in parameters:
            return self.supported_expected(proposal)
        if "steps" in parameters:
            if set(parameters) != {"steps"} or not isinstance(parameters["steps"], list) or not 1 <= len(parameters["steps"]) <= 7:
                raise ValueError("invalid composite transformation steps")
            values = {c.cell: c.expected_before for c in proposal.changes}
            for step in parameters["steps"]:
                if set(step) != {"operation_type", "request_item_id"} or step["operation_type"] in {"copy_from_original", "split_fields"}:
                    raise ValueError("unsupported composite transformation")
                intermediate = proposal.model_copy(update={"operation_type": step["operation_type"], "parameters": {"request_item_id": step["request_item_id"]}})
                values = self._single_values(intermediate, values)
            if proposal.operation_type != parameters["steps"][-1]["operation_type"]:
                raise ValueError("composite operation_type must identify its final step")
            return values
        return self._single_values(proposal, {c.cell: c.expected_before for c in proposal.changes})

    def _single_values(self, proposal, before):
        params = proposal.parameters
        item = self.directive(params.get("request_item_id"))
        user_evidence = self.store.span(item.span)
        if user_evidence not in proposal.evidence_ids:
            raise ValueError("repair does not cite its exact directive")
        operation = proposal.operation_type
        fmt = item.parameters.target_format
        if operation != "explicit_mapping" and (fmt is None or fmt.operation != operation):
            raise ValueError("operation is not explicitly authorized by the directive")
        options = fmt.options if fmt else {}
        allowed = {"request_item_id"}
        if operation == "copy_from_original":
            allowed.add("source_cells")
        if operation == "split_fields":
            allowed.update({"source_cell", "targets"})
        if set(params) != allowed:
            raise ValueError("unexpected or missing operation parameters")
        for cell in before:
            row, _ = self.snapshot.indices(cell)
            if cell.column_id not in item.target_column_ids or not matches(self.snapshot.rows[row], item.parameters.row_filters, self.snapshot):
                raise ValueError("patch is outside the directive scope")
        result = {}
        if operation == "copy_from_original":
            if set(options) != {"key_column_ids"} or not options["key_column_ids"]:
                raise ValueError("copy requires explicit entity key columns")
            keys = [self.snapshot.column_index(c) for c in options["key_column_ids"]]
            links = params["source_cells"]
            if not isinstance(links, list) or len(links) != len(before):
                raise ValueError("one source reference is required per target")
            for link in links:
                if set(link) != {"cell", "source_cell"}:
                    raise ValueError("invalid copy source mapping")
                target, source = CellRef.model_validate(link["cell"]), CellRef.model_validate(link["source_cell"])
                row, col = self.snapshot.indices(target)
                src_row, src_col = self.snapshot.indices(source)
                key = tuple(self.snapshot.rows[row][k] for k in keys)
                if target not in before or target == source or col != src_col or any(v == "" for v in key):
                    raise ValueError("invalid copy relationship")
                if key != tuple(self.snapshot.rows[src_row][k] for k in keys):
                    raise ValueError("copy source has a different entity key")
                others = [self.snapshot.rows[r][col] for r in range(len(self.snapshot.rows))
                          if tuple(self.snapshot.rows[r][k] for k in keys) == key and self.snapshot.ref(r, col) not in before]
                if not others or set(others) != {self.snapshot.value(source)}:
                    raise ValueError("original reference group has conflicting or absent support")
                if self.store.cell(source) not in proposal.evidence_ids:
                    raise ValueError("original copy source evidence is missing")
                result[target] = self.snapshot.value(source)
            if set(result) != set(before):
                raise ValueError("copy mappings do not cover all targets")
            return result
        if operation == "split_fields":
            if set(options) not in ({"source_column_id", "target_column_ids", "delimiter"}, {"source_column_id", "target_column_ids", "pattern"}):
                raise ValueError("invalid explicit split specification")
            source = CellRef.model_validate(params["source_cell"])
            row, _ = self.snapshot.indices(source)
            if source.column_id != options["source_column_id"] or self.store.cell(source) not in proposal.evidence_ids:
                raise ValueError("split source does not match request/evidence")
            if "delimiter" in options:
                if not isinstance(options["delimiter"], str) or not options["delimiter"]:
                    raise ValueError("split delimiter must not be empty")
                parts = self.snapshot.value(source).split(options["delimiter"])
            else:
                match = check_pattern(options["pattern"]).fullmatch(self.snapshot.value(source), timeout=0.02)
                if match is None:
                    raise ValueError("split pattern did not match uniquely")
                parts = list(match.groups())
            if len(parts) != len(options["target_column_ids"]) or len(params["targets"]) != len(parts):
                raise ValueError("split must atomically map all components")
            for target in params["targets"]:
                if set(target) != {"cell", "index"} or type(target["index"]) is not int:
                    raise ValueError("invalid split target")
                cell = CellRef.model_validate(target["cell"])
                index = target["index"]
                if not 0 <= index < len(parts) or cell.row_id != source.row_id or cell not in before or cell.column_id != options["target_column_ids"][index]:
                    raise ValueError("split target is outside its exact mapping")
                if not isinstance(parts[index], str):
                    raise ValueError("optional unmatched split captures are ambiguous")
                result[cell] = parts[index]
            if set(result) != set(before):
                raise ValueError("split targets must be complete and unique")
            return result
        for cell, value in before.items():
            if operation == "explicit_mapping":
                mapping = [m.to_value for m in item.parameters.value_mapping if m.from_value == value]
                if len(set(mapping)) != 1:
                    raise ValueError("explicit whole-value mapping is absent or ambiguous")
                result[cell] = mapping[0]
            elif operation == "trim_outer_whitespace":
                if options:
                    raise ValueError("trim has no options")
                result[cell] = value.strip()
            elif operation == "normalize_case":
                if set(options) != {"mode"} or options["mode"] not in {"lower", "upper", "casefold"}:
                    raise ValueError("explicit case direction is required")
                result[cell] = getattr(value, options["mode"])()
            elif operation == "normalize_number":
                if set(options) - {"decimal_separator", "thousands_separator", "allow_scientific", "output_decimal_separator", "allow_leading_zero_change"}:
                    raise ValueError("unsupported number option")
                number_format = NumberFormat.model_validate({k: v for k, v in options.items() if k in NumberFormat.model_fields})
                if has_leading_zero(value) and options.get("allow_leading_zero_change") is not True:
                    raise ValueError("leading-zero identifiers are preserved by default")
                separator = options.get("output_decimal_separator", ".")
                if separator not in {".", ","}:
                    raise ValueError("invalid output decimal separator")
                after = canonical_number(value, number_format).replace(".", separator)
                if parse_number(value, number_format) != parse_number(after, {"decimal_separator": separator}):
                    raise ValueError("numeric meaning changed")
                result[cell] = after
            elif operation == "replace_literal":
                if set(options) != {"before_literal", "after_literal"} or not all(isinstance(v, str) for v in options.values()) or not options["before_literal"]:
                    raise ValueError("explicit nonempty before_literal/after_literal are required")
                result[cell] = value.replace(options["before_literal"], options["after_literal"])
            else:
                raise ValueError("unregistered repair operation")
        return result

    def inspect(self, proposal):
        checks = []

        def check(name, callback):
            try:
                callback()
                checks.append({"check_id": name, "passed": True, "reason": "verified"})
            except (ValueError, KeyError, TypeError, TimeoutError) as error:
                checks.append({"check_id": name, "passed": False, "reason": str(error)[:500]})

        def require(condition, reason):
            if not condition:
                raise ValueError(reason)

        check("references", lambda: self.validate_references(proposal))
        check("version_and_before", lambda: require(proposal.expected_dataset_version == self.version and
              all(self.value(c.cell) == c.expected_before for c in proposal.changes), "stale dataset version or before value"))
        check("confirmed_localized_targets", lambda: require(all(
            self.issues[i]["detection_status"] == "confirmed" and
            any(c.cell.model_dump() in self.issues[i]["localized_error_cells"] for c in proposal.changes)
            for i in proposal.issue_ids) and all(any(c.cell.model_dump() in self.issues[i]["localized_error_cells"] for i in proposal.issue_ids)
            for c in proposal.changes), "patch requires confirmed, specifically localized error targets"))
        check("repair_requested", lambda: require(self.request_spec is not None and "repair" in self.request_spec.intent, "request is detection-only"))

        def operation():
            expected = self.expected_values(proposal)
            require(all(expected[c.cell] == c.proposed_after for c in proposal.changes), "proposed value does not match verified transformation")
            require(all(c.expected_before != c.proposed_after for c in proposal.changes), "no-op patch targets are forbidden")
        check("operation_authority_and_meaning", operation)

        def preserved():
            for item in self.request_spec.constraints if self.request_spec else []:
                for change in proposal.changes:
                    row, _ = self.snapshot.indices(change.cell)
                    if item.target_column_ids and change.cell.column_id not in item.target_column_ids:
                        continue
                    if not matches(self.snapshot.rows[row], item.parameters.row_filters, self.snapshot):
                        continue
                    require(item.binding_status == "resolved", "unresolved preservation constraint covers this target")
                    for requirement in item.parameters.preserve:
                        before, after = self.snapshot.value(change.cell), change.proposed_after
                        if requirement == "structure":
                            continue
                        if requirement == "leading_zeros":
                            require(not has_leading_zero(before) or before == after, "leading-zero preservation constraint")
                        elif requirement == "whitespace":
                            require([(i, c) for i, c in enumerate(before) if c.isspace()] == [(i, c) for i, c in enumerate(after) if c.isspace()], "whitespace preservation constraint")
                        elif requirement == "case":
                            signature = lambda text: [(i, "upper" if c.isupper() else "lower") for i, c in enumerate(text) if c.isalpha()]
                            require(signature(before) == signature(after), "case preservation constraint")
                        else:
                            require(before == after, "all-values or unsupported preservation constraint")
        check("preservation", preserved)

        def conflicts():
            targets = {c.cell for c in proposal.changes}
            require(not targets & set(self.active_cells), "overlapping active patch")
        check("active_patch_conflicts", conflicts)
        # Length limits apply to proposed cells before output serialization as well.
        if any(len(c.proposed_after) > self.snapshot.config.max_field_characters for c in proposal.changes):
            checks.append({"check_id": "field_length", "passed": False, "reason": "proposed field exceeds max_field_characters"})
        return {"applicable": all(c["passed"] is True for c in checks), "checks": checks}

    def event(self, patch, name, reason):
        patch["status"] = name
        patch["events"].append({"event": name, "timestamp": utc_now(), "dataset_version": self.version, "reason": reason})
        self.tools.trace.append({"event": "patch", "patch_id": patch["patch_id"], "status": name, "dataset_version": self.version})

    def propose(self, proposal, enforce_limit=True):
        self.validate_references(proposal)
        serialized = proposal.model_dump()
        key = json.dumps({k: serialized[k] for k in ("expected_dataset_version", "operation_type", "parameters", "changes")}, sort_keys=True)
        existing = self._proposal_cache.get(key)
        if existing and existing["status"] == "proposed":
            existing["issue_ids"] = unique(existing["issue_ids"] + proposal.issue_ids)
            existing["evidence_ids"] = unique(existing["evidence_ids"] + proposal.evidence_ids)
            for identifier in proposal.issue_ids:
                issue = self.issues[identifier]
                issue["linked_patch_ids"] = unique(issue["linked_patch_ids"] + [existing["patch_id"]])
                issue["repair_evidence_ids"] = unique(issue["repair_evidence_ids"] + proposal.evidence_ids)
            return existing
        if enforce_limit:
            for change in proposal.changes:
                target = change.cell.model_dump()
                choices = {c["proposed_after"] for p in self.patches for c in p["changes"] if c["cell"] == target}
                if change.proposed_after not in choices and len(choices) >= self.max_candidates:
                    raise ValueError("per-cell candidate budget exhausted")
            for issue_id in proposal.issue_ids:
                attempts = sum(issue_id in p["issue_ids"] for p in self.patches)
                if attempts >= self.max_candidates:
                    raise ValueError("per-issue candidate budget exhausted")
        patch = {"patch_id": f"p{len(self.patches):06d}", **serialized, "status": "proposed", "validation_results": [], "events": []}
        self.patches.append(patch)
        self._proposal_cache[key] = patch
        self.event(patch, "proposed", "candidate recorded; not applied")
        for issue_id in proposal.issue_ids:
            issue = self.issues[issue_id]
            issue["linked_patch_ids"] = unique(issue["linked_patch_ids"] + [patch["patch_id"]])
            issue["repair_evidence_ids"] = unique(issue["repair_evidence_ids"] + proposal.evidence_ids)
        return patch

    def revert(self, patch_id, reason):
        patch = next(p for p in self.patches if p["patch_id"] == patch_id)
        if patch["status"] != "applied":
            raise ValueError("only an applied patch can be reverted")
        restored = deepcopy(self.rows)
        for change in patch["changes"]:
            row, col = self.snapshot.indices(CellRef.model_validate(change["cell"]))
            if self.rows[row][col] != change["proposed_after"]:
                raise ValueError("cannot revert a patch with inconsistent active values")
            restored[row][col] = change["expected_before"]
        self.rows = restored
        for change in patch["changes"]:
            self.active_cells.pop(CellRef.model_validate(change["cell"]), None)
        self.version += 1
        self.event(patch, "reverted", reason)

    def apply(self, patch):
        proposal = RepairProposal.model_validate({k: patch[k] for k in RepairProposal.model_fields})
        self.tools.calls += 1
        result = self.inspect(proposal)
        patch["validation_results"].extend(result["checks"])
        if not result["applicable"]:
            self.event(patch, "rejected", "required validation failed")
            return False
        self.event(patch, "validated", "all required checks passed")
        staged = deepcopy(self.rows)
        for change in proposal.changes:
            row, col = self.snapshot.indices(change.cell)
            if staged[row][col] != change.expected_before or self.version != proposal.expected_dataset_version:
                self.event(patch, "rejected", "before/version changed immediately before commit")
                return False
            staged[row][col] = change.proposed_after
        old_rows = self.rows
        self.rows = staged
        for change in proposal.changes:
            self.active_cells[change.cell] = patch["patch_id"]
        self.version += 1
        self.tools.calls += 1
        self.event(patch, "applied", "all changes committed atomically")
        try:
            for rule in self.tools.rules.values():
                if rule.origin != "user_instruction":
                    continue
                old = evaluate_rule(rule, self.snapshot, old_rows)[0]
                new = evaluate_rule(rule, self.snapshot, staged)[0]
                fingerprint = lambda x: str((x["scope"], x["cells"]))
                if {fingerprint(f) for f in new} - {fingerprint(f) for f in old}:
                    raise ValueError("new explicit rule violation after application")
            if self.post_apply_hook:
                self.post_apply_hook(self.rows)
            patch["validation_results"].append({"check_id": "post_apply_rules", "passed": True, "reason": "no new explicit violations"})
        except Exception:
            patch["validation_results"].append({"check_id": "post_apply_rules", "passed": False, "reason": "post-application check failed; all targets restored"})
            self.revert(patch["patch_id"], "post-application validation failed")
            return False
        return True

    def commit_all(self, checkpoint=None):
        pending = [p for p in self.patches if p["status"] == "proposed"]
        conflicts = set()
        by_cell = {}
        for first in pending:
            a = {CellRef.model_validate(c["cell"]): c["proposed_after"] for c in first["changes"]}
            previous = {p["patch_id"]: p for cell in a for p in by_cell.get(cell, [])}
            for second in previous.values():
                b = {CellRef.model_validate(c["cell"]): c["proposed_after"] for c in second["changes"]}
                if set(a) & set(b) and a != b:
                    conflicts.update((first["patch_id"], second["patch_id"]))
            for cell in a:
                by_cell.setdefault(cell, []).append(first)
        for patch in pending:
            if checkpoint:
                checkpoint()
            if patch["patch_id"] in conflicts:
                self.event(patch, "rejected", "conflicting candidates; no last-writer-wins")
                continue
            if patch["expected_dataset_version"] != self.version:
                # Preserve the stale proposal and issue a newly validated proposal, never silently edit history.
                self.event(patch, "rejected", "stale version; reissued only after original before-values remain unchanged")
                if any(self.value(CellRef.model_validate(c["cell"])) != c["expected_before"] for c in patch["changes"]):
                    continue
                data = {k: patch[k] for k in RepairProposal.model_fields}
                data["expected_dataset_version"] = self.version
                patch = self.propose(RepairProposal.model_validate(data), enforce_limit=False)
            self.apply(patch)
