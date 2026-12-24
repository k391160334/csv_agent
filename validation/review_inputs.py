"""Reconstruct review subjects from saved, audited replies. No model or agent imports."""

import csv
import json
from collections import defaultdict

from common import PLAN, check, digest, read
from evidence import col, point, rule_hits


def load_samples():
    samples = {}
    for item in read(PLAN)["sampling"]["datasets"]:
        name = item["dataset_id"]
        path = PLAN.parent / "inputs" / (name + ".csv")
        check(digest(path) == item["hashes"]["dirty"], "sample digest mismatch")
        with path.open(encoding="utf-8-sig", newline="") as f:
            header, *rows = csv.reader(f, strict=True)
        check(len(rows) == len(item["rows_zero_based"]), "sample size")
        samples[name] = {}
        for i, (row, source) in enumerate(zip(rows, item["rows_zero_based"]), 1):
            check(len(row) == len(header), "sample width")
            for j, value in enumerate(row, 1):
                samples[name][i, j] = dict(
                    dataset=name,
                    sample_row=i,
                    column=j,
                    source_row=source + 1,
                    header=header[j - 1],
                    original=value,
                )
    return samples


def accepted_batches(run, log):
    expected = {a["call"] for a in run["calls"] if a["role"] == "batch" and a["valid"]}
    seen = set()
    with log.open(encoding="utf-8") as stream:
        for line, text in enumerate(stream, 1):
            event = json.loads(text)
            call = event.get("call")
            if event["event"] == "response" and call in expected:
                check(call not in seen, "duplicate batch response")
                seen.add(call)
                yield call, line, json.loads(event["content"])
    check(seen == expected, "missing accepted batch response")


def rule_test(rule):
    if rule["template"] == "representation_consistency":
        norm = json.loads(rule["parameters"])["normalizer"]
        return "case_variants" if norm == "casefold" else norm
    return {"required_value": "nonempty", "parseable_number": "decimal"}[rule["template"]]


def collect(audit, directory, samples):
    """Keep direct model findings distinct from registered rules and agent proposals."""
    result = dict(patterns=[], cells=[], rules=[], hits=[], proposals=[])
    jobs = {j["run_key"]: j for j in read(PLAN)["schedule"]}
    seen = set()
    for run in audit:
        s = run["summary"]
        key, dataset, scenario = s["run_key"], s["dataset"], s["scenario"]
        check(key in jobs and key not in seen, "unknown or repeated run")
        seen.add(key)
        check(
            (dataset, scenario) == (jobs[key]["dataset_id"], jobs[key]["scenario_id"]),
            "run mismatch",
        )
        root = directory / "runs" / key
        hashes = run["evidence"]["hashes"]
        for name in ("stderr.log", "agent/input.csv", "agent/output/issues.json"):
            check(digest(root / name) == hashes[name], f"{key}: changed {name}")
        sample = samples[dataset]
        with (root / "agent/input.csv").open(encoding="utf-8-sig", newline="") as f:
            header, *rows = csv.reader(f, strict=True)
        check(len(rows) * len(header) == len(sample), "sample shape")
        for (i, j), loc in sample.items():
            check(
                (header[j - 1], rows[i - 1][j - 1]) == (loc["header"], loc["original"]),
                "sample mismatch",
            )

        direct = defaultdict(list)
        tests = defaultdict(list)
        ctx = dict(run_key=key, scenario=scenario)
        for call, line, reply in accepted_batches(run, root / "stderr.log"):
            for n, item in enumerate(reply["findings"], 1):
                column = col(item["column_id"]) + 1
                group = f"{key}/{call}.{n}"
                indices = []
                for rid in item["row_ids"]:
                    i, j = point(dict(row_id=rid, column_id=item["column_id"]))
                    check((i + 1, j + 1) in sample and i + 1 not in indices, "invalid finding")
                    indices.append(i + 1)
                    direct[i + 1, j + 1].append(group)
                result["patterns"].append(
                    dict(
                        **ctx,
                        dataset=dataset,
                        pattern=group,
                        log_line=line,
                        column=column,
                        header=header[column - 1],
                        rows=indices,
                        status=item["status"],
                        explanation=item["reason"],
                        model_claim=item.get("model_claim"),
                    )
                )
            for item in reply["rules"]:
                tests[item["column_id"], item["test"]].append(call)
        by_position = {(c["sample_row"], c["column"]): c for c in run["cells"]}
        check(len(by_position) == len(run["cells"]), "duplicate audit cell")
        check(direct.keys() <= by_position.keys(), "raw model target missing in audit")
        for pos, groups in sorted(direct.items()):
            c = by_position[pos]
            check(all(c[k] == v for k, v in {**sample[pos], **ctx}.items()), "audit cell mismatch")
            result["cells"].append(dict(**ctx, **sample[pos], final=c["final"], patterns=groups))

        for rule in run["checks"]:
            if rule["origin"] != "model_hypothesis":
                continue
            name = rule["columns"]
            test = rule_test(rule)
            calls = tests.pop((name, test), [])
            check(calls, "registered rule missing in responses")
            spec = dict(
                column_ids=[name],
                template=rule["template"],
                parameters=json.loads(rule["parameters"]),
            )
            hits = rule_hits(rows, spec)
            check(hits is not None and len(hits) == rule["findings"], "different rule hits")
            tag = dict(**ctx, rule_id=rule["rule_id"], test=test)
            j = col(name)
            result["rules"].append(
                dict(
                    **tag,
                    dataset=dataset,
                    header=header[j],
                    column=j + 1,
                    calls=calls,
                    count=len(hits),
                )
            )
            for i, j in sorted(hits):
                result["hits"].append(dict(**tag, **sample[i + 1, j + 1]))
        check(not tests, f"unmatched rule proposals {tests}")

        # A recorded outcome may come from deterministic code. Do not label it a Qwen answer.
        report = read(root / "agent/output/issues.json")
        for issue in report["issues"]:
            for outcome in issue["cell_outcomes"]:
                value = outcome["proposed_value"]
                if value is not None:
                    i, j = point(outcome["cell"])
                    result["proposals"].append(
                        dict(
                            **ctx,
                            **sample[i + 1, j + 1],
                            issue=issue["issue_id"],
                            proposed_value=value,
                            final=outcome["final_value"],
                        )
                    )
    check(seen == jobs.keys(), "incomplete set of runs")
    return result
