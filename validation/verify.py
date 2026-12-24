"""Audit completed run artifacts against original inputs and the recorded request only."""

from pathlib import Path
import argparse
import csv
import json
import math
from collections import Counter

from jsonschema import Draft202012Validator, FormatChecker
from checks import attempts, audit, trace_check
from common import PLAN, ROOT, SCHEMA, check, digest, read, save, sha
from evidence import audit_evidence, coverage, index, point


def table(path):
    with path.open(encoding="utf-8-sig", newline="") as f:
        header, *rows = csv.reader(f, strict=True)
    check(all(len(r) == len(header) for r in rows), "invalid CSV shape")
    return header, rows


def check_run(run, item, base, env, job):
    work = run / "agent"
    out = work / "output"
    stored = read(out / "issues.json")
    Draft202012Validator(read(SCHEMA), format_checker=FormatChecker()).validate(stored)
    source = base / item["files"]["dirty"]
    check(
        sha(source.read_bytes()) == stored["input_table"]["input_digest"] == item["hashes"]["dirty"],
        "input changed",
    )
    check(source.read_bytes() == (work / "input.csv").read_bytes(), "stage copy differs")
    check(read(work / "config.json") == env["config"], "config mismatch")
    check(sha((out / "repaired.csv").read_bytes()) == stored["output"]["csv_digest"], "changed CSV")
    check(
        digest(work / "request.txt") == job["request_sha256"]
        and (work / "request.txt").read_bytes() == job["user_request"].encode()
        and stored["request"]["text"] == job["user_request"],
        "request",
    )
    h, x = table(source)
    out_h, z = table(out / "repaired.csv")
    check(out_h == h and len(z) == len(x), "changed shape or header")
    universe = {(i, j) for i in range(len(x)) for j in range(len(h))}
    diffs = {(i, j): (x[i][j], z[i][j]) for i, j in universe if x[i][j] != z[i][j]}
    net = {point(c["cell"]): (c["original_value"], c["final_value"]) for c in stored["net_changes"]}
    check(diffs == net and len(net) == len(stored["net_changes"]), "incorrect change log")
    active = {}
    for patch in stored["patches"]:
        if patch["status"] != "applied":
            continue
        check(all(t["passed"] for t in patch["validation_results"]), "failed patch check")
        for c in patch["changes"]:
            pos = point(c["cell"])
            check(pos not in active, "duplicate active patch")
            active[pos] = (c["expected_before"], c["proposed_after"])
    check(active == net, "patches differ from final CSV")
    evidence = index(stored["evidence"], "evidence_id")
    proof = audit_evidence(stored, x, universe, evidence)
    rules, present, review = coverage(stored, universe)
    check(read(run / "stdout.log")["parent_read_denied"], "isolation")
    check(
        read(run / "exit.json")["exit_code"] == (0 if stored["run"]["status"] == "completed" else 10),
        "exit",
    )
    trace = trace_check(work, env["config"]["policy"])
    history = list(attempts(run))
    check(len(history) == len(trace["roles"]) and all(h["details"] for h in history), "incomplete log")
    logs = [json.loads(line) for line in (run / "stderr.log").open(encoding="utf8")]
    sent = [e for e in logs if e["event"] == "messages"]
    received = [e for e in logs if e["event"] in ("response", "transport_error")]
    check(
        [e["call"] for e in sent] == [e["call"] for e in received] == list(range(1, len(history) + 1)),
        "call sequence",
    )
    for request, attempt in zip(sent, history, strict=True):
        system, user = request["messages"]
        check(
            sha(system["content"].encode()) == env["system_sha256"][attempt["role"]], "prompt mismatch"
        )
        payload = json.loads(user["content"])
        check(
            payload["user_request"] == job["user_request"]
            and not {"dataset_id", "reference", "scenario_id", "analysis_target_column"}
            & payload.keys(),
            "unexpected data",
        )
    blocks = audit(run) if env["config"]["policy"].get("progressive_batch_rows") else []
    issues = stored["issues"]
    findings = []
    for issue in issues:
        check(
            set(issue["detection_evidence_ids"] + issue["repair_evidence_ids"]) <= evidence.keys(),
            "issue evidence",
        )
        if issue["error_type"] != "semantic_review" and issue["detection_status"] != "confirmed":
            continue
        for cell in issue["localized_error_cells"]:
            i, j = point(cell)
            check((i, j) in universe, "inaccessible cell")
            findings.append(
                dict(
                    dataset=item["dataset_id"],
                    issue=issue["issue_id"],
                    row=i + 1,
                    column=j + 1,
                    header=h[j],
                    status=issue["detection_status"],
                    original=x[i][j],
                    after=z[i][j],
                    decision_reason=issue["decision_reason"],
                    repair_status=issue["repair_status"],
                    unresolved_reason=issue["unresolved_reason"],
                )
            )
    checks = []
    for ev in evidence.values():
        if ev["kind"] != "rule_result" or ev["payload"]["subject_cells"]:
            continue
        data = ev["payload"]
        spec = data["rule_spec"]
        info = data["result"]
        checks.append(
            dict(
                dataset=item["dataset_id"],
                rule_id=spec["rule_id"],
                origin=spec["origin"],
                columns=" ".join(spec["column_ids"]),
                template=spec["template"],
                parameters=json.dumps(spec["parameters"]),
                rows=info["checked_row_count"],
                findings=info["finding_count"],
            )
        )
    stats = dict(
        dataset=item["dataset_id"],
        status=stored["run"]["status"],
        rows=len(x),
        columns=len(h),
        cells=len(universe),
        rule_checked=len(rules),
        presented=len(present),
        reviewed=len(review),
        missing=len(universe - review),
        batch_calls=len(blocks),
        inferred_checks=sum(c["origin"] == "model_hypothesis" for c in checks),
        confirmed=len(
            {
                point(c)
                for i in issues
                if i["detection_status"] == "confirmed"
                for c in i["localized_error_cells"]
            }
        ),
        suspected_issues=stored["execution_summary"]["suspected_issue_count"],
        semantic_findings=len(findings),
        patches=len(stored["patches"]),
        changes=len(diffs),
        calls=len(sent),
        accepted=sum(a["valid"] for a in history),
        elapsed_seconds=round(read(run / "stdout.log")["elapsed_seconds"], 3),
    )
    hashes = {
        str(p.relative_to(run)): sha(p.read_bytes())
        for p in [
            work / "input.csv",
            work / "request.txt",
            work / "config.json",
            run / "stderr.log",
            run / "stdout.log",
            out / "issues.json",
            out / "repaired.csv",
            out / "trace.jsonl",
        ]
    }
    return stats, history, blocks, findings, checks, dict(evidence=proof, hashes=hashes)


def check_plan(base, plan, partial):
    env = read(base / "environment.json")
    check(
        env["agent"] == plan["agent"] and env["system_sha256"] == plan["system_sha256"],
        "unrecognized version",
    )
    check(env["server"]["build_info"] == plan["server_build"], "wrong server")
    cfg = read(base / "environment.json")["config"]
    cfg["model"]["tokenizer_path"] = plan["config"]["model"]["tokenizer_path"]
    check(cfg == plan["config"], "unexpected configuration")
    for filename, h in read(base / "freeze.json").items():
        check(digest(base / filename) == h, "frozen inputs were modified")
    inputs = {x["dataset_id"]: x for x in plan["sampling"]["datasets"]}
    jobs = plan["schedule"]
    actual = read(base / "schedule.json")
    check(len(actual) == len(jobs) == 12 and len(set(r["run_key"] for r in actual)) == 12, "run count")
    check(
        Counter((r["dataset_id"], r["scenario_id"]) for r in actual)
        == Counter((k, s) for k in inputs for s in ["S1", "S2", "S3", "S4"]),
        "missing scenario",
    )
    for job, row in zip(jobs, actual, strict=True):
        check(all(job[k] == v for k, v in row.items() if k != "run_status"), "schedule changes")
    if not partial:
        check(
            {x.name for x in (base / "runs").iterdir() if x.is_dir()} == {j["run_key"] for j in jobs},
            "run list",
        )
    return env, inputs, jobs


def analyze(base, partial=False):
    plan = read(PLAN)
    env, inputs, jobs = check_plan(base, plan, partial)
    result = []
    for j in jobs:
        key = j["run_key"]
        dataset = j["dataset_id"]
        scenario = j["scenario_id"]
        item = inputs[dataset]
        run = base / "runs" / key
        if partial and not (run / "exit.json").is_file():
            continue
        check((run / "exit.json").is_file(), "not finished: " + key)
        stats, history, blocks, findings, checks, proof = check_run(run, item, base, env, j)
        work = run / "agent"
        report = read(work / "output/issues.json")
        h, x = table(work / "input.csv")
        _, z = table(work / "output/repaired.csv")
        focus = item["focus_column_index"]
        check(h[focus] == item["focus_column_name"], "focus")
        check(len(x) == 100 and len(h) == item["columns"], "input shape")
        check(digest(work / "config.json") == env["config_sha256"], "config digest")
        check(read(run / "stdout.log")["calls"] == stats["calls"], "call accounting")
        check(len(history) <= env["config"]["budget"]["max_llm_calls"], "budget")
        points = {}
        for f in findings:
            row, col = f["row"] - 1, f["column"] - 1
            cell = points.setdefault(
                (row, col),
                dict(
                    run_key=key,
                    dataset=dataset,
                    scenario=scenario,
                    sample_row=row + 1,
                    source_row=item["rows_zero_based"][row] + 1,
                    column=col + 1,
                    header=h[col],
                    focus=focus == col,
                    original=x[row][col],
                    final=z[row][col],
                    status="suspected",
                    reasons=[],
                    ids=[],
                ),
            )
            if f["status"] == "confirmed":
                cell["status"] = "confirmed"
            cell["reasons"].append(f["decision_reason"])
            cell["ids"].append(f["issue"])
        check(all(point(v["cell"]) in points for v in report["net_changes"]), "missing reviewed change")
        cells = [points[p] for p in sorted(points)]

        def count(status=None, focus_only=False):
            return sum(
                (not focus_only or c["focus"]) and (not status or c["status"] == status) for c in cells
            )

        check(count("confirmed") == stats["confirmed"], "confirmed cell count")
        stats.update(
            run_key=key,
            scenario=scenario,
            focus=h[focus],
            focus_findings=count(focus_only=True),
            focus_confirmed=count("confirmed", True),
            focus_changes=sum(r[focus] != s[focus] for r, s in zip(x, z)),
            direct_cells=len(cells),
            request_ok=report["request"]["spec"] is not None,
            input_tokens=report["execution_summary"]["input_tokens"],
            output_tokens=report["execution_summary"]["output_tokens"],
            elapsed_seconds=read(run / "stdout.log")["elapsed_seconds"],
            exit_code=read(run / "exit.json")["exit_code"],
        )
        check(math.isfinite(stats["elapsed_seconds"]) and stats["elapsed_seconds"] >= 0, "duration")
        issue_hist = Counter(i["unresolved_reason"] or i["repair_status"] for i in report["issues"])
        rejected = []
        for line in (run / "stderr.log").read_text().splitlines():
            raw = json.loads(line)
            if raw["event"] == "response" and raw["call"] == 1 and not stats["request_ok"]:
                try:
                    spec = json.loads(raw["content"])
                except ValueError:
                    continue
                for kind in ("directives", "hypotheses", "constraints", "unresolved_items"):
                    for entry in spec.get(kind, []):
                        span = entry.get("span", {})
                        start, end, quote = [span.get(k) for k in ("start", "end", "quote")]
                        text = j["user_request"]
                        if isinstance(start, int) and isinstance(end, int) and isinstance(quote, str):
                            if not (0 <= start < end <= len(text) and text[start:end] == quote):
                                loc = text.find(quote)
                                rejected.append(
                                    dict(
                                        kind=kind,
                                        start=start,
                                        end=end,
                                        quote=quote,
                                        actual=[loc, loc + len(quote)] if loc >= 0 else None,
                                    )
                                )
        result.append(
            dict(
                summary=stats,
                calls=history,
                blocks=blocks,
                cells=cells,
                checks=checks,
                evidence=proof,
                request=report["request"],
                invalid_spans=rejected,
                diagnostics=report["diagnostics"],
                issue_histogram=dict(issue_hist),
                time=read(run / "time.json"),
            )
        )
        print(
            key, dataset, scenario, stats["status"], "direct", len(cells), "changes", stats["changes"]
        )
    return result


def write_csv(path, rows):
    if not rows:
        return
    with path.open("x", encoding="utf-8-sig", newline="") as out:
        w = csv.DictWriter(out, fieldnames=list(rows[0]))
        w.writeheader()
        for row in rows:
            w.writerow(
                {
                    k: json.dumps(v, ensure_ascii=False) if isinstance(v, (list, dict)) else v
                    for k, v in row.items()
                }
            )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("run_directory", type=Path)
    p.add_argument("--partial", action="store_true", help="Only inspect runs with an exit record")
    p.add_argument("--save", type=Path, help="New directory for summary and per-cell review")
    args = p.parse_args()
    data = analyze(args.run_directory.resolve(), args.partial)
    if args.save:
        args.save.mkdir(parents=True)
        save(args.save / "audit.json", data)
        write_csv(args.save / "summary.csv", [r["summary"] for r in data])
        for file in ["cells", "calls", "checks", "blocks"]:
            write_csv(
                args.save / (file + ".csv"),
                [dict(row, run_key=r["summary"]["run_key"]) for r in data for row in r[file]],
            )
