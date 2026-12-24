"""Bind reviewer-authored verdicts to exact run, row and column positions."""

import argparse
from collections import Counter
from pathlib import Path

from common import read, check, save


def identity(row):
    return row["run_key"], row["sample_row"], row["column"]


def review(data, decisions):
    cells = [cell for run in data for cell in run["cells"]]
    keys = {identity(cell) for cell in cells}
    check(len(keys) == len(cells), "duplicate cell")
    assigned = {}
    for item in decisions:
        key = identity(item)
        check(key not in assigned and key in keys, f"duplicate or unknown cell {key}")
        check(item["verdict"] in ("인정", "유지", "보류", "기각"), "unknown verdict")
        check(isinstance(item["reason"], str) and item["reason"].strip(), "no explanation")
        check(
            (
                isinstance(item["alternative"], str)
                if item["verdict"] == "인정"
                else item["alternative"] is None
            ),
            "invalid alternative",
        )
        assigned[key] = item
    check(keys == assigned.keys(), f"incomplete review, {len(keys-assigned.keys())} missing")
    result = []
    for cell in cells:
        d = assigned[identity(cell)]
        check(
            d["original"] == cell["original"] and d["final"] == cell["final"],
            "review no longer matches input or agent output",
        )
        check(d["verdict"] != "인정" or d["alternative"] != cell["original"], "unchanged alternative")
        result.append(
            dict(cell, verdict=d["verdict"], alternative=d["alternative"], reason=d["reason"])
        )
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audit", type=Path)
    parser.add_argument(
        "--decisions", type=Path, help="Completed JSON verdicts. Omit to produce a blank template."
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    data = read(args.audit)
    if args.decisions:
        reviewed = review(data, read(args.decisions))
        for run in data:
            key = run["summary"]["run_key"]
            print(key, dict(Counter(row["verdict"] for row in reviewed if row["run_key"] == key)))
        save(args.output, reviewed)
    else:
        fields = ("run_key", "sample_row", "column", "original", "final")
        save(
            args.output,
            [
                dict({name: c[name] for name in fields}, verdict=None, alternative=None, reason="")
                for run in data
                for c in run["cells"]
            ],
        )
