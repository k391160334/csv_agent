"""Independent replay of filed observations, change history and coverage."""

from collections import Counter, defaultdict
from decimal import Decimal
import re
from common import check as ensure


def index(items, key):
    result = {x[key]: x for x in items}
    ensure(len(result) == len(items), f"duplicate {key}")
    return result


def point(c):
    i, j = int(c["row_id"][1:]), int(c["column_id"][1:])
    ensure(c == {"row_id": f"r{i:06d}", "column_id": f"c{j:04d}"}, "noncanonical coordinate")
    return i, j


def col(name):
    j = int(name[1:])
    ensure(name == f"c{j:04d}" and j >= 0, "noncanonical column")
    return j


def number(v):
    if len(v) <= 4096 and re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", v):
        return Decimal(v)
    return None


def format_class(v):
    if v == "":
        return "empty"
    if v.isspace():
        return "whitespace_only"
    return "finite_decimal" if number(v) is not None else "text"


def aggregate(x, p):
    q, op = p["query"], p["operation"]
    if q.get("filters") or q.get("number_format"):
        return None
    base = dict(
        population_count=len(x),
        filters=[],
        missing_handling="include_literals_unchanged",
        row_ranges=[[0, len(x)]] if x else [],
    )
    limit = q.get("limit", 30)
    if op == "group_value_counts":
        groups = defaultdict(list)
        for i, row in enumerate(x):
            groups[tuple(row[col(j)] for j in q["key_column_ids"])].append(i)
        records = []
        for key, indices in list(groups.items())[:limit]:
            ranges = []
            for i in indices:
                if ranges and ranges[-1][1] == i:
                    ranges[-1][1] += 1
                else:
                    ranges.append([i, i + 1])
            distributions = {}
            for j in q["value_column_ids"]:
                counts = Counter(x[i][col(j)] for i in indices)
                support = max(counts.values())
                distributions[j] = dict(
                    counts=[dict(value=k, count=v) for k, v in counts.items()],
                    support_count=support,
                    counterexample_count=len(indices) - support,
                )
            records.append(
                dict(
                    key=list(key),
                    population_count=len(indices),
                    row_ranges=ranges,
                    distributions=distributions,
                )
            )
        return dict(base, groups=records, group_count=len(groups), truncated=len(groups) > limit)
    values = [row[col(q["column_id"])] for row in x]
    if op == "number_stats":
        parsed = [n for v in values if (n := number(v)) is not None]
        return dict(
            base,
            parsed_count=len(parsed),
            unparseable_count=len(x) - len(parsed),
            min=str(min(parsed)) if parsed else None,
            max=str(max(parsed)) if parsed else None,
        )
    if op in ("format_counts", "value_counts"):
        counts = Counter(map(format_class, values) if op == "format_counts" else values)
        return dict(
            base,
            counts=[dict(value=k, count=v) for k, v in counts.most_common(limit)],
            truncated=len(counts) > limit,
            distinct_count=len(counts),
        )
    return None


def rule_hits(x, spec):
    if spec.get("filters"):
        return None
    mode, params = spec["template"], spec["parameters"]
    hits = set()
    for name in spec["column_ids"]:
        j = col(name)
        values = [row[j] for row in x]
        if mode == "rare_value_candidate":
            counts = Counter(values)
            hits.update(
                (i, j)
                for i, v in enumerate(values)
                if len(x) >= params["min_total_count"]
                and counts[v] / len(x) <= params["max_frequency_ratio"]
            )
        elif mode == "representation_consistency" and params["normalizer"] in (
            "trim_outer_whitespace",
            "casefold",
        ):
            norm = str.strip if params["normalizer"] == "trim_outer_whitespace" else str.casefold
            kinds = Counter(norm(v) for v in set(values))
            for i, v in enumerate(values):
                if v != norm(v) if params["require_normalized"] else kinds[norm(v)] > 1:
                    hits.add((i, j))
        elif mode == "required_value":
            hits.update((i, j) for i, v in enumerate(values) if v in params["missing_literals"])
        elif mode == "parseable_number" and params == {}:
            hits.update((i, j) for i, v in enumerate(values) if number(v) is None)
        elif mode == "representation_consistency" and params == dict(
            normalizer="canonical_decimal", require_normalized=True
        ):
            for i, v in enumerate(values):
                value = number(v)
                if value is None:
                    continue
                canonical = format(value, "f")
                if "." in canonical:
                    canonical = canonical.rstrip("0").rstrip(".")
                if v != ("0" if value == 0 else canonical):
                    hits.add((i, j))
        else:
            return None
    return hits


def audit_evidence(report, x, U, evidence):
    request = report["request"]["text"]

    def verify_span(p):
        ensure(
            0 <= p["start"] < p["end"] <= len(request) and request[p["start"] : p["end"]] == p["quote"],
            "request span",
        )

    spec = report["request"]["spec"] or {}
    items = [
        item
        for key in ("directives", "constraints", "hypotheses", "unresolved_items")
        for item in spec.get(key, [])
    ]
    index(items, "item_id")
    for item in items:
        verify_span(item["span"])
        ensure(
            all(col(c) < len(report["input_table"]["columns"]) for c in item["target_column_ids"]),
            "request column",
        )
    results = defaultdict(Counter)
    unchecked = []
    cache = {}
    for eid, record in evidence.items():
        p, kind = record["payload"], record["kind"]
        ensure(
            record["snapshot_version"] == 0
            and record["producer"]["kind"] == ("model" if kind == "model_prior" else "tool"),
            "evidence origin",
        )
        checked = True
        if kind == "user_span":
            verify_span(p)
        elif kind == "original_cell":
            i, j = point(p["cell"])
            ensure((i, j) in U and p["value"] == x[i][j], "original cell")
        elif kind == "model_prior":
            ensure(
                p["verified"] is False and p["model_id"] == report["run"]["model"]["model_id"],
                "model prior",
            )
            checked = False
        elif kind == "aggregate":
            expected = aggregate(x, p)
            checked = expected is not None
            ensure(not checked or expected == p["result"], "aggregate mismatch")
        elif kind == "rule_result":
            rid = p["rule_id"]
            s = p["rule_spec"]
            ensure(
                rid == s["rule_id"] and set(s.get("evidence_ids", [])) <= evidence.keys(), "rule links"
            )
            if rid not in cache:
                cache[rid] = (s, rule_hits(x, s))
            old, hits = cache[rid]
            ensure(s == old, "changed rule spec")
            positions = [point(c) for c in p["subject_cells"]]
            ensure(set(positions) <= U, "rule cell")
            checked = hits is not None
            if checked and positions:
                ensure(len(positions) == 1 and positions[0] in hits, "rule hit mismatch")
                result = p["result"]
                if "cells" in result:
                    ensure(
                        result["cells"] == p["subject_cells"]
                        and result["localized"] == p["subject_cells"],
                        "rule location",
                    )
                elif s["template"] == "representation_consistency":
                    i, j = positions[0]
                    op = s["parameters"]["normalizer"]
                    value = x[i][j].strip() if op == "trim_outer_whitespace" else x[i][j].casefold()
                    ensure(
                        result == dict(violated=True, operator=op, normalized_candidate=value),
                        "rule value",
                    )
                else:
                    checked = False
            elif checked:
                ensure(
                    p["result"] == dict(checked_row_count=len(x), finding_count=len(hits)),
                    "rule count mismatch",
                )
        else:
            checked = False
        results[kind]["passed" if checked else "not_checked"] += 1
        if not checked:
            unchecked.append(eid)
    return dict(
        by_kind=results,
        not_checked_ids=unchecked,
        reference_integrity="passed",
        semantic_support="not_checked",
    )


def coverage(report, U):
    cov = report["coverage"]

    def expand(record):
        result = set()
        last = 0
        for a, b in record["row_ranges"]:
            ensure(last <= a < b <= report["input_table"]["data_row_count"], "coverage range")
            last = b
            result.update((i, col(c)) for i in range(a, b) for c in record["column_ids"])
        ensure(result <= U, "out of scope coverage")
        return result

    rules, present, review = set(), set(), set()
    index(cov["model_batches"], "batch_id")
    for r in cov["rule_runs"]:
        cells = expand(r)
        ensure(len(cells) == r["checked_cell_count"], "rule count")
        rules.update(cells)
    for b in cov["model_batches"]:
        cells = expand(b)
        cut = set(map(point, b["truncated_cells"]))
        ensure(cut <= cells and (not b["response_valid"] or b["status"] != "failed"), "bad batch")
        present.update(cells)
        if b["response_valid"]:
            review.update(cells - cut)
    ensure(
        cov["totals"]
        == dict(
            total_cells=len(U),
            rule_checked_unique_cells=len(rules),
            model_presented_unique_cells=len(present),
            model_reviewed_unique_cells=len(review),
            model_unreviewed_unique_cells=len(U - review),
        ),
        "coverage union",
    )
    return rules, present, review
