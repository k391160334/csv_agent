"""Cross-check model events, evidence and row coverage without running the agent."""

import csv
import json
from common import read, check


def attempts(run):
    records = {}
    path = run / "stderr.log"
    for line in path.open(encoding="utf8"):
        e = json.loads(line)
        if e.get("event") in ("messages", "response", "validation_error", "transport_error"):
            key = e["call"]
            records.setdefault(key, {})[e["event"]] = e
    num = 0
    usage = None
    for line in (run / "agent/output/trace.jsonl").open(encoding="utf8"):
        event = json.loads(line)
        if event["event"] == "model_request":
            num += 1
            request = event
            usage = None
        if event["event"] == "model_usage":
            usage = event
        if event["event"] != "model_response":
            continue
        item = records.get(num, {})
        if records:
            check(
                "messages" in item and ("response" in item or "transport_error" in item),
                "missing raw attempt",
            )
            check(event["valid"] == ("validation_error" not in item), "error detail missing")
            if usage:
                check(
                    all(item["response"][k] == usage[k] for k in ["input_tokens", "output_tokens"]),
                    "usage mismatch",
                )
        error = item.get("validation_error", {})
        location = (error.get("locations") or [{}])[-1]
        yield dict(
            run_key=run.name,
            call=num,
            role=request["role"],
            attempt=request["attempt"],
            valid=event["valid"],
            elapsed_seconds=event["elapsed_seconds"],
            input_tokens=(usage or {}).get("input_tokens"),
            output_tokens=(usage or {}).get("output_tokens"),
            error_type=event.get("error_type"),
            message=error.get("message"),
            file=location.get("file"),
            line=location.get("line"),
            function=location.get("function"),
            details=bool(item),
            log="stderr.log" if item else "agent/output/trace.jsonl",
        )
    if records:
        check(len(records) == num, "unexpected number of attempts")


def trace_check(work, mode):
    paths = []
    calls = []
    usage = []
    with (work / "output/trace.jsonl").open(encoding="utf8") as f:
        for line in f:
            e = json.loads(line)
            if e["event"] == "detection_paths":
                paths.append(e)
            if e["event"] == "model_request":
                calls.append(e["role"])
            if e["event"] == "model_usage":
                usage.append(e)
            if not mode["rule_detection"]:
                check(
                    e.get("name") != "run_rules" and e.get("action") != "propose_rule",
                    "disabled rule invoked",
                )
            if not mode["independent_llm_detection"]:
                check(
                    e.get("role") != "detect" and e.get("action") != "propose_issue",
                    "disabled LLM detection invoked",
                )
    check(
        len(paths) == 1
        and all(paths[0][k] == mode[k] for k in ["rule_detection", "independent_llm_detection"]),
        "detection mode",
    )
    report = read(work / "output/issues.json")
    summary = report["execution_summary"]
    check(summary["llm_calls"] == len(calls), "call count")
    check(mode["rule_detection"] or not report["coverage"]["rule_runs"], "unexpected rule coverage")
    check(
        mode["independent_llm_detection"] or not report["coverage"]["model_batches"],
        "unexpected model coverage",
    )
    for key in ["input_tokens", "output_tokens"]:
        known = len(usage) == len(calls) > 0 and all(e[key] is not None for e in usage)
        check(summary[key] == (sum(u[key] for u in usage) if known else None), "token count")
    return dict(event_verified=True, roles=calls, usage_observations=len(usage))


def audit(run):
    work = run / "agent"
    report = read(work / "output/issues.json")
    config = read(work / "config.json")
    with (work / "input.csv").open(encoding="utf-8-sig", newline="") as source:
        header, *original = csv.reader(source, strict=True)
    logs = [json.loads(line) for line in (run / "stderr.log").open()]
    calls = {}
    for line_number, e in enumerate(logs, 1):
        if "call" not in e:
            continue
        d = calls.setdefault(e["call"], {})
        if e["event"] == "messages":
            d.update(line=line_number, request=e)
        if e["event"] in ("transport_error", "response", "validation_error"):
            d[e["event"]] = e
        if e["event"] == "trace":
            event = e["detail"]
            d[event["event"]] = event
    expected = {(i, j) for i in range(len(original)) for j in range(len(header))}
    hypotheses = {
        e["payload"]["rule_id"]
        for e in report["evidence"]
        if e["kind"] == "rule_result" and e["payload"]["rule_spec"]["origin"] == "model_hypothesis"
    }
    whole = [r for r in report["coverage"]["rule_runs"] if r["rule_id"] in hypotheses]
    check(
        {r["rule_id"] for r in whole} == hypotheses and len(whole) == len(hypotheses),
        "missing or repeated column check",
    )
    check(
        all(
            r["row_ranges"] == [[0, len(original)]]
            and len(r["column_ids"]) == 1
            and r["checked_cell_count"] == len(original)
            for r in whole
        ),
        "incomplete column check",
    )
    shown = set()
    completed = set()
    log = []
    ledger = iter(report["coverage"]["model_batches"])
    for n, data in calls.items():
        message = data.get("request")
        if not message or message["response_type"] != "BatchReview":
            continue
        payload = json.loads(message["messages"][1]["content"])
        block = payload["records"]
        columns = payload["columns"]
        jj = [int(c[1:]) for c, h in columns]
        ii = [int(r[0][1:]) for r in block]
        check(columns == [[f"c{j:04d}", header[j]] for j in jj], "column mapping")
        check(
            len(set(jj)) == len(jj) and ii == list(range(ii[0], ii[-1] + 1)),
            "nonunique or unordered block",
        )
        check(len(ii) <= config["policy"]["progressive_batch_rows"], "batch size exceeded")
        for i, row in zip(ii, block):
            values = [original[i][j] for j in jj]
            if payload["truncated"]:
                check(
                    len(values) == 1 and len(row) == 2 and values[0].startswith(row[1]),
                    "invalid preview",
                )
            else:
                check(row == [f"r{i:06d}", *values], "block differs from original")
        cells = {(i, j) for i in ii for j in jj}
        shown |= cells
        reply = data["model_response"]
        decision = data.get("block_result", {})
        retry = n + 1 in calls and calls[n + 1].get("model_request", {}).get("attempt", 0) > 0
        if not retry:
            batch = next(ledger)
            actual = {
                (i, int(c[1:]))
                for lo, hi in batch["row_ranges"]
                for i in range(lo, hi)
                for c in batch["column_ids"]
            }
            check(not actual or actual == cells, "coverage mismatch")
            check(reply["valid"] == batch["response_valid"], "review status mismatch")
        if reply["valid"]:
            check(
                actual == cells and decision["batch_id"] == batch["batch_id"],
                "no valid coverage record",
            )
            if not payload["truncated"]:
                completed |= cells
        log.append(
            dict(
                run=run.name,
                call=n,
                first_row_1based=ii[0] + 1,
                last_row_1based=ii[-1] + 1,
                columns=len(jj),
                cells=len(cells),
                truncated=payload["truncated"],
                accepted=reply["valid"],
                elapsed_seconds=round(reply["elapsed_seconds"], 3),
                input_tokens=data.get("response", {}).get("input_tokens"),
                output_tokens=data.get("response", {}).get("output_tokens"),
                new_checks=decision.get("new_checks"),
                active_checks=decision.get("active_checks"),
                version_after=decision.get("version_after"),
                message_line=data["line"],
                reason=data.get("validation_error", {}).get("message", ""),
            )
        )
    check(next(ledger, None) is None, "extra batch in ledger")
    check(sum(line["new_checks"] or 0 for line in log) == len(whole), "unaccounted column test")
    check(
        len(completed) == report["coverage"]["totals"]["model_reviewed_unique_cells"],
        "coverage total mismatch",
    )
    check(report["run"]["status"] != "completed" or completed == expected, "false completion")
    print(
        run.name, "sent", len(shown), "reviewed", len(completed), "of", len(expected), "calls", len(log)
    )
    return log
