from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
from importlib.resources import files
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker

from .contracts import CellRef, unique, utc_now
from .csv_io import parse_bytes, write_csv
from .rules import evaluate_rule


class IntegrityError(ValueError):
    pass


def require(condition, message):
    if not condition:
        raise IntegrityError(message)


def schema_validate(report):
    schema = json.loads(files("csv_agent").joinpath("resources/issues.schema.json").read_text(encoding="utf-8"))
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(report)


def rectangle_cells(entry, snapshot):
    result, previous = set(), -1
    for start, end in entry["row_ranges"]:
        require(0 <= start < end <= len(snapshot.rows) and start >= previous, "invalid/overlapping coverage ranges")
        previous = end
        for col in entry["column_ids"]:
            ci = snapshot.column_index(col)
            result.update(snapshot.ref(row, ci) for row in range(start, end))
    return result


def build_coverage(snapshot, rule_runs, batches):
    checked, presented, reviewed = set(), set(), set()
    for run in rule_runs:
        checked |= rectangle_cells(run, snapshot)
    for batch in batches:
        cells = rectangle_cells(batch, snapshot)
        presented |= cells
        truncated = {CellRef.model_validate(c) for c in batch["truncated_cells"]}
        require(truncated <= cells, "truncated cells outside batch")
        if batch["response_valid"]:
            reviewed |= cells - truncated
    total = len(snapshot.rows) * len(snapshot.header)
    return {"rule_runs": rule_runs, "model_batches": batches, "totals": {
        "total_cells": total, "rule_checked_unique_cells": len(checked),
        "model_presented_unique_cells": len(presented), "model_reviewed_unique_cells": len(reviewed),
        "model_unreviewed_unique_cells": total - len(reviewed)}}


def finalize_issues(snapshot, manager):
    rows, patches, issues = manager.rows, manager.patches, manager.issues
    for issue in issues.values():
        linked = [p for p in patches if issue["issue_id"] in p["issue_ids"]]
        issue["linked_patch_ids"] = [p["patch_id"] for p in linked]
        targets = {CellRef.model_validate(c) for c in issue["localized_error_cells"]}
        targets.update(CellRef.model_validate(c["cell"]) for p in linked for c in p["changes"])
        issue["cell_outcomes"] = []
        changed = set()
        for cell in sorted(targets, key=lambda c: snapshot.indices(c)):
            row, col = snapshot.indices(cell)
            before, after = snapshot.rows[row][col], rows[row][col]
            attempts = [(p, c) for p in linked for c in p["changes"] if c["cell"] == cell.model_dump()]
            if before != after and any(p["status"] == "applied" for p, _ in attempts):
                changed.add(cell)
            issue["cell_outcomes"].append({"cell": cell.model_dump(), "original_value": before,
                "proposed_value": attempts[-1][1]["proposed_after"] if attempts else None,
                "final_value": after, "resolution": "applied" if before != after else (
                    "unresolved" if issue["detection_status"] == "confirmed" else "unchanged"),
                "patch_ids": unique(p["patch_id"] for p, _ in attempts)})
        if issue["detection_status"] == "dismissed":
            issue["repair_status"], issue["unresolved_reason"] = "not_applicable", None
        elif changed:
            issue["repair_status"] = "applied" if changed == targets else "partially_applied"
            issue["unresolved_reason"] = None if changed == targets else (issue["unresolved_reason"] or "insufficient_evidence")
        elif issue["detection_status"] == "confirmed":
            issue["repair_status"] = "unresolved"
            issue["unresolved_reason"] = issue["unresolved_reason"] or ("validation_failed" if linked else "insufficient_evidence")
        else:
            issue["repair_status"] = "not_attempted"
            issue["unresolved_reason"] = issue["unresolved_reason"] or "insufficient_evidence"
    changes = []
    for row in range(len(snapshot.rows)):
        for col in range(len(snapshot.header)):
            before, after = snapshot.rows[row][col], rows[row][col]
            if before == after:
                continue
            cell = snapshot.ref(row, col).model_dump()
            active = [p for p in patches if p["status"] == "applied" and any(c["cell"] == cell for c in p["changes"])]
            require(len(active) == 1, "net change is not backed by exactly one active patch")
            changes.append({"cell": cell, "original_value": before, "final_value": after,
                            "patch_ids": [p["patch_id"] for p in active],
                            "issue_ids": unique(i for p in active for i in p["issue_ids"])})
    return list(issues.values()), changes


def semantic_validate(report, snapshot, rows, tools, csv_path=None, deadline=None):
    def check_deadline():
        require(deadline is None or time.monotonic() < deadline, "finalization time budget exhausted")
    check_deadline()
    schema_validate(report)
    evidence = {e["evidence_id"]: e for e in report["evidence"]}
    issues = {i["issue_id"]: i for i in report["issues"]}
    patches = {p["patch_id"]: p for p in report["patches"]}
    for name, mapping in (("evidence", evidence), ("issues", issues), ("patches", patches)):
        require(len(mapping) == len(report[name]), "duplicate IDs: " + name)
    if snapshot is None:
        require(report["input_table"] is None and report["coverage"] is None and not evidence and not issues and not patches and not report["net_changes"], "unparsed input has fabricated table/results")
        return
    require(report["input_table"] == snapshot.metadata(), "input metadata differs from original")
    require(len(rows) == len(snapshot.rows) and all(len(row) == len(snapshot.header) for row in rows), "table structure changed")

    def cells(values):
        refs = [CellRef.model_validate(c) for c in values]
        require(len(refs) == len(set(refs)), "duplicate coordinates")
        for ref in refs:
            snapshot.indices(ref)
        return set(refs)

    def refs(values, registry):
        require(len(values) == len(set(values)) and all(v in registry for v in values), "unknown/duplicate reference")

    spec = report["request"]["spec"]
    if spec:
        item_ids = []
        for category in ("directives", "hypotheses", "constraints", "unresolved_items"):
            for item in spec[category]:
                item_ids.append(item["item_id"])
                span = item["span"]
                require(0 <= span["start"] < span["end"] <= len(report["request"]["text"]) and report["request"]["text"][span["start"]:span["end"]] == span["quote"], "invalid request quote")
                for col in item["target_column_ids"]:
                    snapshot.column_index(col)
        require(len(set(item_ids)) == len(item_ids), "duplicate request item IDs")
    rule_cache = {}
    for item in evidence.values():
        check_deadline()
        require(item["snapshot_version"] == 0, "original evidence must reference snapshot zero")
        kind, payload = item["kind"], item["payload"]
        require(item["producer"]["kind"] == ("model" if kind == "model_prior" else "tool"), "evidence producer mismatch")
        if kind == "original_cell":
            require(snapshot.value(CellRef.model_validate(payload["cell"])) == payload["value"], "forged original observation")
        elif kind == "user_span":
            require(report["request"]["text"][payload["start"]:payload["end"]] == payload["quote"] and payload["end"] > payload["start"], "forged request evidence")
        elif kind == "aggregate":
            require(tools.compute_aggregate(payload["operation"], payload["query"], check_deadline) == payload["result"], "aggregate is not reproducible")
        elif kind == "rule_result":
            identifier = payload["rule_id"]
            require(identifier in tools.rules and tools.rules[identifier].model_dump() == payload["rule_spec"], "rule specification changed")
            if identifier not in rule_cache:
                raw, rows_checked, cols_checked = evaluate_rule(tools.rules[identifier], snapshot, checkpoint=check_deadline)
                rule_cache[identifier] = ({json.dumps(f, sort_keys=True) for f in raw}, rows_checked, cols_checked)
            findings, indices, columns = rule_cache[identifier]
            if payload["subject_cells"]:
                require(json.dumps(payload["result"], sort_keys=True) in findings and payload["subject_cells"] == payload["result"]["cells"], "forged rule result")
            else:
                require(payload["result"] == {"checked_row_count": len(indices), "finding_count": len(findings)}, "forged rule-run summary")
        elif kind == "model_prior":
            require(payload["verified"] is False and payload["model_id"] == report["run"]["model"]["model_id"], "model knowledge is not original evidence")
    for issue in issues.values():
        related, localized = cells(issue["related_cells"]), cells(issue["localized_error_cells"])
        require(localized <= related, "localized cells not in related cells")
        refs(issue["detection_evidence_ids"], evidence)
        refs(issue["repair_evidence_ids"], evidence)
        refs(issue["linked_patch_ids"], patches)
        linked = [p for p in patches.values() if issue["issue_id"] in p["issue_ids"]]
        require(set(issue["linked_patch_ids"]) == {p["patch_id"] for p in linked}, "issue/patch links disagree")
        targets = localized | {CellRef.model_validate(c["cell"]) for p in linked for c in p["changes"]}
        require(cells([c["cell"] for c in issue["cell_outcomes"]]) == targets, "missing/extra cell outcomes")
        changed = set()
        for outcome in issue["cell_outcomes"]:
            cell = CellRef.model_validate(outcome["cell"])
            row, col = snapshot.indices(cell)
            before, after = snapshot.rows[row][col], rows[row][col]
            require(outcome["original_value"] == before and outcome["final_value"] == after, "outcome values differ from tables")
            expected_resolution = "applied" if before != after else ("unresolved" if issue["detection_status"] == "confirmed" else "unchanged")
            require(outcome["resolution"] == expected_resolution, "outcome resolution differs from actual change")
            refs(outcome["patch_ids"], patches)
            relevant = [p for p in linked if any(c["cell"] == outcome["cell"] for c in p["changes"])]
            require(set(outcome["patch_ids"]) == {p["patch_id"] for p in relevant}, "outcome patch links disagree")
            proposed = [c["proposed_after"] for p in relevant for c in p["changes"] if c["cell"] == outcome["cell"]]
            require(outcome["proposed_value"] == (proposed[-1] if proposed else None), "outcome proposal differs from history")
            if before != after and any(p["status"] == "applied" for p in relevant):
                changed.add(cell)
        if issue["detection_status"] == "dismissed":
            require(not localized and not changed and not any(p["status"] == "applied" for p in linked), "dismissed issue still changes values")
        elif changed:
            require(issue["detection_status"] == "confirmed" and issue["repair_status"] == ("applied" if changed == targets else "partially_applied"), "incorrect repair status")
        else:
            require(issue["repair_status"] not in {"applied", "partially_applied"}, "repair status claims nonexistent change")
    replay = [list(row) for row in snapshot.rows]
    version = 0
    statuses = {}
    active = {}
    events = sorted(((event["timestamp"], p["patch_id"], event) for p in patches.values() for event in p["events"]), key=lambda x: x[0])
    for _, identifier, event in events:
        check_deadline()
        patch, name = patches[identifier], event["event"]
        refs(patch["issue_ids"], issues)
        refs(patch["evidence_ids"], evidence)
        targets = cells([c["cell"] for c in patch["changes"]])
        previous = statuses.get(identifier)
        allowed = {None: {"proposed"}, "proposed": {"validated", "rejected"}, "validated": {"applied", "rejected"}, "applied": {"reverted"}}
        require(name in allowed.get(previous, set()), "illegal patch transition")
        if name == "validated":
            require(patch["expected_dataset_version"] == version, "validated stale patch")
            require(all(v["passed"] is True for v in patch["validation_results"][:7]) and len(patch["validation_results"]) >= 7, "missing mandatory validation checks")
        if name == "applied":
            require(patch["expected_dataset_version"] == version and not set(active) & targets, "stale or overlapping applied patch")
            for change in patch["changes"]:
                ref = CellRef.model_validate(change["cell"])
                row, col = snapshot.indices(ref)
                require(replay[row][col] == change["expected_before"] and change["expected_before"] != change["proposed_after"], "patch before/no-op mismatch")
                require(any(issues[i]["detection_status"] == "confirmed" and change["cell"] in issues[i]["localized_error_cells"] for i in patch["issue_ids"]) or patch["status"] == "reverted", "applied patch has no confirmed localized issue")
                replay[row][col] = change["proposed_after"]
                active[ref] = identifier
            version += 1
        elif name == "reverted":
            for change in patch["changes"]:
                ref = CellRef.model_validate(change["cell"])
                row, col = snapshot.indices(ref)
                require(active.get(ref) == identifier and replay[row][col] == change["proposed_after"], "rollback mismatch")
                replay[row][col] = change["expected_before"]
                del active[ref]
            version += 1
        require(event["dataset_version"] == version, "event version mismatch")
        statuses[identifier] = name
    require(all(statuses.get(i) == p["status"] for i, p in patches.items()), "patch status differs from event history")
    require(replay == [list(row) for row in rows], "replayed patches differ from working table")
    changes = report["net_changes"]
    actual = {snapshot.ref(r, c) for r in range(len(rows)) for c in range(len(snapshot.header)) if snapshot.rows[r][c] != rows[r][c]}
    require(cells([c["cell"] for c in changes]) == actual, "net changes differ from table diff")
    for change in changes:
        cell = CellRef.model_validate(change["cell"])
        row, col = snapshot.indices(cell)
        require(change["original_value"] == snapshot.rows[row][col] and change["final_value"] == rows[row][col], "net-change values mismatch")
        require(change["patch_ids"] == [active.get(cell)], "net change has no active patch")
        require(set(change["issue_ids"]) == set(patches[active[cell]]["issue_ids"]), "net-change issue links mismatch")
    coverage = report["coverage"]
    require(coverage["model_batches"] == tools.model_batch_ledger and coverage["rule_runs"] == tools.rule_run_ledger, "coverage differs from the independent execution ledger")
    require(coverage == build_coverage(snapshot, coverage["rule_runs"], coverage["model_batches"]), "coverage totals do not match union of executed ranges")
    require(len({b["batch_id"] for b in coverage["model_batches"]}) == len(coverage["model_batches"]), "duplicate batch IDs")
    for run in coverage["rule_runs"]:
        require(run["rule_id"] in tools.rules, "coverage references unknown rule")
        require(run["checked_cell_count"] == len(rectangle_cells(run, snapshot)), "rule checked-cell count mismatch")
    policy = report["run"]["model"]["settings"]["policy"]
    require(policy["rule_detection"] or not coverage["rule_runs"], "unexpected rule detection")
    require(policy["independent_llm_detection"] or not coverage["model_batches"], "unexpected model review")
    if report["run"]["status"] == "completed":
        complete = not policy["independent_llm_detection"] or coverage["totals"]["model_unreviewed_unique_cells"] == 0
        require(complete and spec is not None, "completed run has unfinished model review")
    summary = report["execution_summary"]
    request_count = sum(e.get("event") == "model_request" for e in tools.trace)
    require(summary["llm_calls"] == request_count, "model call count differs from actual attempts")
    usages = [e for e in tools.trace if e.get("event") == "model_usage"]
    known = request_count > 0 and len(usages) == request_count and all(e["input_tokens"] is not None and e["output_tokens"] is not None for e in usages)
    require(summary["input_tokens"] == (sum(e["input_tokens"] for e in usages) if known else None), "input token count differs from observed usage")
    require(summary["output_tokens"] == (sum(e["output_tokens"] for e in usages) if known else None), "output token count differs from observed usage")
    require(summary["applied_cell_changes"] == len(changes), "change summary mismatch")
    active_issues = [i for i in issues.values() if i["detection_status"] != "dismissed"]
    require(summary["issue_count"] == len(active_issues), "issue summary mismatch")
    require(summary["suspected_issue_count"] == sum(i["detection_status"] == "suspected" for i in active_issues), "suspected summary mismatch")
    require(summary["unresolved_issue_count"] == sum(i["detection_status"] == "confirmed" and i["repair_status"] in {"unresolved", "partially_applied"} for i in active_issues), "unresolved summary mismatch")
    if csv_path:
        data = csv_path.read_bytes()
        require(hashlib.sha256(data).hexdigest() == report["output"]["csv_digest"], "output CSV digest mismatch")
        reread = parse_bytes(data, csv_path.name, snapshot.config.model_copy(update={"max_input_bytes": max(len(data), snapshot.config.max_input_bytes)}))
        require(reread.header == snapshot.header and reread.rows == tuple(tuple(row) for row in rows), "serialized/reparsed CSV differs")
    check_deadline()


def publish_noreplace(source, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        # Darwin renamex_np(..., RENAME_EXCL) is atomic even for an empty destination.
        rename = getattr(libc, "renamex_np", None)
        args = (os.fsencode(source), os.fsencode(destination), 0x00000004)
    else:
        rename = getattr(libc, "renameat2", None)
        args = (-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    if rename is None:
        raise IntegrityError("atomic no-replace directory publication unavailable")
    result = rename(*args)
    if result != 0:
        error = ctypes.get_errno()
        if error == errno.EEXIST:
            raise FileExistsError("output directory already exists")
        raise OSError(error, "atomic output publication failed")


def export(report, snapshot, rows, tools, output_dir, trace, deadline):
    export_started = time.monotonic()
    output_dir = Path(output_dir)
    require(not output_dir.exists(), "output directory must be new")
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=".csv-agent-", dir=output_dir.parent))
    try:
        csv_path = None
        if report["run"]["status"] != "failed":
            csv_path = temporary / "repaired.csv"
            tools.calls += 1
            write_csv(csv_path, snapshot, rows)
            report["output"] = {"csv_filename": csv_path.name, "csv_digest": hashlib.sha256(csv_path.read_bytes()).hexdigest()}
        report["execution_summary"]["tool_calls"] = tools.calls if tools else 0
        semantic_validate(report, snapshot, rows, tools, csv_path, deadline)
        report["execution_summary"]["elapsed_seconds"] += time.monotonic() - export_started
        report["run"]["finished_at"] = utc_now()
        (temporary / "issues.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        schema_validate(json.loads((temporary / "issues.json").read_text(encoding="utf-8")))
        if trace is not None:
            with (temporary / "trace.jsonl").open("x", encoding="utf-8") as handle:
                for event in trace:
                    handle.write(json.dumps(event, ensure_ascii=False, allow_nan=False) + "\n")
        require(time.monotonic() < deadline, "finalization time budget exhausted before publication")
        publish_noreplace(temporary, output_dir)
    finally:
        if temporary.exists():
            shutil.rmtree(temporary)
    return report
