"""Validation utilities. The evaluator only reads serialized files."""

import csv
import hashlib
import io
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PROJECT = ROOT.parent
PLAN = ROOT / "plan.json"
SCHEMA = PROJECT / "src/csv_agent/resources/issues.schema.json"


def check(ok, message):
    if not ok:
        raise ValueError(message)


def sha(b):
    return hashlib.sha256(b).hexdigest()


def read(path):
    return json.loads(path.read_text("utf8"))


def save(path, obj):
    path.parent.mkdir(exist_ok=True, parents=True)
    with path.open("x", encoding="utf8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)


def digest(path):
    return sha(path.read_bytes())


def records(path):
    # Use the CSV parser for logical record boundaries but retain the exact source bytes.
    lines = io.StringIO(path.read_bytes().decode("utf8"), newline="").readlines()
    rows = csv.reader(lines, strict=True)
    start = 0
    for _ in rows:
        yield "".join(lines[start : rows.line_num]).encode("utf8")
        start = rows.line_num
