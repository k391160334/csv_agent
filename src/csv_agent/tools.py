from __future__ import annotations

import json
from collections import Counter, defaultdict
from typing import Literal

from pydantic import Field

from .contracts import CellRef, StrictModel
from .profiling import format_class, profile
from .rules import evaluate_rule, parse_number, row_ranges, selected_rows, validate_rule


class InspectArgs(StrictModel):
    handle: Literal["input"] = "input"


class ProfileArgs(StrictModel):
    column_ids: list[str]
    filters: list[dict] = Field(default_factory=list)


class QueryArgs(ProfileArgs):
    page: int = Field(default=0, ge=0)
    page_size: int = Field(default=20, ge=1, le=100)


class ContextArgs(StrictModel):
    cells: list[CellRef] = Field(min_length=1, max_length=100)
    related_column_ids: list[str] = Field(default_factory=list)


class AggregateArgs(StrictModel):
    key_column_ids: list[str] = Field(min_length=1)
    value_column_ids: list[str] = Field(min_length=1)
    filters: list[dict] = Field(default_factory=list)
    limit: int = Field(default=30, ge=1, le=100)


class RulesArgs(StrictModel):
    rule_ids: list[str] = Field(min_length=1, max_length=100)


TOOL_ARGUMENTS = {"inspect_csv": InspectArgs, "profile_columns": ProfileArgs,
                  "query_records": QueryArgs, "get_cell_context": ContextArgs,
                  "aggregate_groups": AggregateArgs, "run_rules": RulesArgs}


class Tools:
    def __init__(self, snapshot, store, trace=None):
        self.snapshot, self.store = snapshot, store
        self.rules = {}
        self.rule_runs = []
        self.rule_run_ledger = []
        self.model_batch_ledger = []
        self.calls = 0
        self.trace = trace if trace is not None else []
        self.cache = {}
        self.repairs = None
        self.checkpoint = lambda: None

    def validate_arguments(self, name, arguments):
        if name in {"preview_patch", "validate_patch"}:
            if set(arguments) != {"proposal"} or self.repairs is None:
                raise ValueError("patch tool requires a structured proposal")
            from .contracts import RepairProposal
            proposal = RepairProposal.model_validate(arguments["proposal"])
            self.repairs.validate_references(proposal)
            return {"proposal": proposal}
        if name not in TOOL_ARGUMENTS:
            raise ValueError("tool is not registered")
        if name == "inspect_csv" and arguments.get("handle", "input") != "input":
            raise ValueError("only the registered input handle is available")
        args = TOOL_ARGUMENTS[name].model_validate(arguments)
        data = args.model_dump()
        for key in ("column_ids", "related_column_ids", "key_column_ids", "value_column_ids"):
            if key in data:
                if len(set(data[key])) != len(data[key]):
                    raise ValueError("duplicate tool columns")
                for col in data[key]:
                    self.snapshot.column_index(col)
        if "filters" in data:
            from .rules import validate_filters
            validate_filters(data["filters"], self.snapshot)
        if isinstance(args, ContextArgs):
            for cell in args.cells:
                self.snapshot.indices(cell)
        if isinstance(args, RulesArgs) and any(i not in self.rules for i in args.rule_ids):
            raise ValueError("unknown rule reference")
        return args

    def invoke(self, name, arguments):
        self.checkpoint()
        args = self.validate_arguments(name, arguments)
        self.calls += 1
        result = getattr(self, name)(**args) if isinstance(args, dict) else getattr(self, name)(args)
        self.checkpoint()
        self.trace.append({"event": "tool", "name": name, "arguments": arguments, "result": result})
        return result

    def inspect_csv(self, args):
        return {"handle": "input", "snapshot_version": 0, "columns": self.snapshot.columns,
                "data_row_count": len(self.snapshot.rows), "parsing_status": "valid"}

    def register_rule(self, rule):
        validate_rule(rule, self.snapshot)
        self.store.validate_refs(rule.evidence_ids)
        self.rules[rule.rule_id] = rule

    def aggregate(self, operation, query):
        key = json.dumps([operation, query], ensure_ascii=False, sort_keys=True)
        if key in self.cache:
            return self.cache[key]
        result = self.compute_aggregate(operation, query, self.checkpoint)
        evidence = self.store.add("aggregate", {"operation": operation, "query": query, "result": result}, "aggregate_original")
        answer = {"result": result, "evidence_ids": [evidence]}
        self.cache[key] = answer
        return answer

    def compute_aggregate(self, operation, query, checkpoint=None):
        indices = selected_rows(self.snapshot, query.get("filters", []), checkpoint=checkpoint)
        common = {"population_count": len(indices), "filters": query.get("filters", []),
                  "missing_handling": "include_literals_unchanged", "row_ranges": row_ranges(indices)}
        if operation in {"value_counts", "format_counts", "number_stats"}:
            col = self.snapshot.column_index(query["column_id"])
            values = [self.snapshot.rows[i][col] for i in indices]
            if operation == "number_stats":
                numbers = []
                for i, value in enumerate(values):
                    if checkpoint and i % 128 == 0:
                        checkpoint()
                    try:
                        numbers.append(parse_number(value, query.get("number_format")))
                    except ValueError:
                        pass
                return {**common, "parsed_count": len(numbers), "unparseable_count": len(values) - len(numbers),
                        "min": str(min(numbers)) if numbers else None, "max": str(max(numbers)) if numbers else None}
            counts = Counter(format_class(v) for v in values) if operation == "format_counts" else Counter(values)
            limit = query.get("limit", 30)
            return {**common, "counts": [{"value": v, "count": n} for v, n in counts.most_common(limit)],
                    "truncated": len(counts) > limit, "distinct_count": len(counts)}
        if operation == "group_value_counts":
            groups = defaultdict(list)
            for index in indices:
                if checkpoint and index % 128 == 0:
                    checkpoint()
                key = tuple(self.snapshot.rows[index][self.snapshot.column_index(c)] for c in query["key_column_ids"])
                groups[key].append(index)
            result = []
            for key, records in list(groups.items())[:query["limit"]]:
                distributions = {}
                for col_id in query["value_column_ids"]:
                    col = self.snapshot.column_index(col_id)
                    counts = Counter(self.snapshot.rows[i][col] for i in records)
                    distributions[col_id] = {"counts": [{"value": v, "count": n} for v, n in counts.items()],
                                             "support_count": max(counts.values(), default=0),
                                             "counterexample_count": len(records) - max(counts.values(), default=0)}
                result.append({"key": list(key), "population_count": len(records), "row_ranges": row_ranges(records), "distributions": distributions})
            return {**common, "groups": result, "group_count": len(groups), "truncated": len(groups) > query["limit"]}
        raise ValueError("unknown aggregate operation")

    def profile_columns(self, args):
        indices = selected_rows(self.snapshot, args.filters, checkpoint=self.checkpoint)
        summaries, evidence_ids = profile(self.snapshot, args.column_ids, indices, self.checkpoint), []
        for col in args.column_ids:
            for op in ("format_counts", "number_stats", "value_counts"):
                evidence_ids += self.aggregate(op, {"column_id": col, "filters": args.filters, "limit": 12})["evidence_ids"]
        return {"columns": summaries, "row_ranges": row_ranges(indices), "evidence_ids": evidence_ids}

    def query_records(self, args):
        indices = selected_rows(self.snapshot, args.filters, checkpoint=self.checkpoint)
        page = indices[args.page * args.page_size:(args.page + 1) * args.page_size]
        records = []
        for row in page:
            cells = []
            for col_id in args.column_ids:
                cell = self.snapshot.ref(row, self.snapshot.column_index(col_id))
                cells.append({"cell": cell.model_dump(), "value": self.snapshot.value(cell), "evidence_id": self.store.cell(cell)})
            records.append({"row_id": f"r{row:06d}", "cells": cells})
        return {"records": records, "row_ranges": row_ranges(page), "column_ids": args.column_ids,
                "matched_record_count": len(indices), "next_page": args.page + 1 if (args.page + 1) * args.page_size < len(indices) else None}

    def get_cell_context(self, args):
        columns = args.related_column_ids or self.snapshot.column_ids
        records = []
        for row in sorted({self.snapshot.indices(c)[0] for c in args.cells}):
            values = []
            for col_id in columns:
                cell = self.snapshot.ref(row, self.snapshot.column_index(col_id))
                values.append({"cell": cell.model_dump(), "value": self.snapshot.value(cell), "evidence_id": self.store.cell(cell)})
            records.append({"row_id": f"r{row:06d}", "cells": values})
        return {"records": records, "snapshot_version": 0}

    def aggregate_groups(self, args):
        return self.aggregate("group_value_counts", args.model_dump())

    def run_rules(self, args):
        findings = []
        for identifier in args.rule_ids:
            rule = self.rules[identifier]
            result, indices, columns = evaluate_rule(rule, self.snapshot, checkpoint=self.checkpoint)
            self.rule_runs.append({"rule_id": identifier, "row_ranges": row_ranges(indices), "column_ids": columns,
                                   "status": "completed", "checked_cell_count": len(indices) * len(columns)})
            self.rule_run_ledger.append(json.loads(json.dumps(self.rule_runs[-1])))
            self.store.add("rule_result", {"rule_id": identifier, "rule_spec": rule.model_dump(), "subject_cells": [],
                                            "result": {"checked_row_count": len(indices), "finding_count": len(result)}}, "run_rules")
            for finding in result:
                evidence = self.store.add("rule_result", {"rule_id": identifier, "rule_spec": rule.model_dump(),
                                                           "subject_cells": finding["cells"], "result": finding}, "run_rules")
                findings.append({**finding, "rule_id": identifier, "template": rule.template,
                                 "evidence_ids": [evidence, *rule.evidence_ids]})
        return {"findings": findings}

    def preview_patch(self, proposal):
        return {"changes": [c.model_dump() for c in proposal.changes], "validation": self.repairs.inspect(proposal)}

    def validate_patch(self, proposal):
        return self.repairs.inspect(proposal)

    def manifest(self):
        result = {name: model.model_json_schema() for name, model in TOOL_ARGUMENTS.items()}
        result["preview_patch"] = result["validate_patch"] = {"proposal": "RepairProposal; validates only; never commits"}
        return result
