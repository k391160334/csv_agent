"""Validate a reviewer's binary judgments without invoking a model or editing any CSV."""

import argparse
from collections import Counter
from pathlib import Path

from common import check, read, save
from review_inputs import collect, load_samples

VERSION = "binary-review/1"


def template(subjects):
    return dict(
        version=VERSION,
        **{
            name: [dict(item, verdict=None, reason="") for item in items]
            for name, items in subjects.items()
        },
        text_proposals=[],
        additional=[],
    )


def decision(row):
    check(row.get("verdict") in ("승인", "거부"), "expected 승인 or 거부")
    check(isinstance(row.get("reason"), str) and row["reason"].strip(), "missing reason")


def review(subjects, decisions, samples):
    expected = template(subjects)
    check(
        set(decisions) == set(expected) and decisions["version"] == VERSION, "wrong review schema"
    )
    for section, originals in subjects.items():
        entries = decisions[section]
        check(
            isinstance(entries, list) and len(entries) == len(originals),
            f"{section}: count mismatch",
        )
        for i, (item, row) in enumerate(zip(originals, entries), 1):
            check(
                set(row) == set(item) | {"verdict", "reason"}, f"{section}/{i}: unexpected fields"
            )
            decision(row)
            check(
                all(row[k] == v and type(row[k]) is type(v) for k, v in item.items()),
                f"{section}/{i}: changed evidence, order or position",
            )
    patterns = {p["pattern"]: p for p in subjects["patterns"]}
    seen = set()
    for row in decisions["text_proposals"]:
        check(
            set(row) == {"pattern", "sample_row", "quote", "value", "verdict", "reason"},
            "unexpected textual proposal fields",
        )
        decision(row)
        p = patterns.get(row["pattern"])
        check(
            p and type(row["sample_row"]) is int and row["sample_row"] in p["rows"],
            "unknown textual proposal target",
        )
        quote, value = row["quote"], row["value"]
        check(
            isinstance(quote, str) and quote.strip() and quote in p["explanation"],
            "proposal must quote the actual model explanation",
        )
        check(isinstance(value, str) and value.strip() and value in quote, "unquoted suggestion")
        key = (p["pattern"], row["sample_row"], value)
        check(key not in seen, "duplicate textual proposal")
        seen.add(key)

    # Never count a rule-only hit or an alternative diagnosis as a wholly unseen cell.
    additions = []
    seen = set()
    for row in decisions["additional"]:
        check(
            set(row) == {"dataset", "sample_row", "column", "original", "kind", "reason"},
            "unexpected additional finding fields",
        )
        d, i, j = row["dataset"], row["sample_row"], row["column"]
        check(
            type(i) is int and type(j) is int and (i, j) in samples.get(d, {}), "invalid position"
        )
        loc = samples[d][i, j]
        check(
            (d, i, j) not in seen and loc["original"] == row["original"],
            "duplicate or stale finding",
        )
        seen.add((d, i, j))
        check(
            all(isinstance(row[k], str) and row[k].strip() for k in ("reason", "kind")),
            "missing additional finding explanation",
        )

        def matches(c):
            return (c["dataset"], c["sample_row"], c["column"]) == (d, i, j)

        direct = sorted(c["scenario"] for c in subjects["cells"] if matches(c))
        rules = sorted(
            f"{c['scenario']}/{c['rule_id']}/{c['test']}" for c in subjects["hits"] if matches(c)
        )
        additions.append(
            dict(
                loc,
                **row,
                direct=direct,
                rules=rules,
                coverage="direct" if direct else "rule_only" if rules else "neither",
            )
        )
    return dict(decisions, additional=additions)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path)
    parser.add_argument(
        "--runs", required=True, type=Path, help="Run directory containing runs/exp…"
    )
    parser.add_argument(
        "--decisions", type=Path, help="Completed template. Omit to create a blank one."
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    samples = load_samples()
    subjects = collect(read(args.audit), args.runs, samples)
    if not args.decisions:
        save(args.output, template(subjects))
        return
    result = review(subjects, read(args.decisions), samples)
    for section in (*subjects, "text_proposals", "additional"):
        field = "coverage" if section == "additional" else "verdict"
        print(section, len(result[section]), dict(Counter(r[field] for r in result[section])))
    save(args.output, result)


if __name__ == "__main__":
    main()
