import argparse
import json
import time
import uuid
from pathlib import Path

from .config import load_config
from .controller import Controller
from .contracts import utc_now
from .exporter import export


def configuration_failure(output_dir, request, error_type):
    """Write a failed contract when argument parsing supplied a safe new output directory."""
    now = utc_now()
    report = {"schema_version": "1.0.0", "run": {"run_id": "run_" + uuid.uuid4().hex, "status": "failed",
        "started_at": now, "finished_at": now, "stop_reason": "configuration_error",
        "model": {"model_id": None, "adapter": None, "settings": {}}},
        "input_table": None, "request": {"text": request or "", "spec": None},
        "output": {"csv_filename": None, "csv_digest": None}, "issues": [], "evidence": [], "patches": [], "net_changes": [], "coverage": None,
        "execution_summary": {"llm_calls": 0, "tool_calls": 0, "input_tokens": None, "output_tokens": None,
            "elapsed_seconds": 0.0, "issue_count": 0, "applied_cell_changes": 0, "unresolved_issue_count": 0, "suspected_issue_count": 0},
        "diagnostics": [{"code": "configuration_error", "phase": "request", "severity": "error", "message": "Configuration/request error: " + error_type}]}
    if not output_dir.exists():
        try:
            export(report, None, None, None, output_dir, None, time.monotonic() + 60)
        except Exception:
            pass


def main(argv=None):
    parser = argparse.ArgumentParser(description="Diagnose and conservatively repair a CSV using an open-weight model endpoint.")
    parser.add_argument("--input", required=True, type=Path)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--request")
    group.add_argument("--request-file", type=Path)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
        request = args.request_file.read_text(encoding="utf-8") if args.request_file else args.request
    except Exception as error:
        configuration_failure(args.output_dir, args.request, type(error).__name__)
        parser.exit(2, "Configuration/request error: " + type(error).__name__ + "\n")
    try:
        report, code = Controller(config).execute(args.input, request, args.output_dir)
    except FileExistsError:
        parser.exit(2, "Output directory already exists; use a new directory.\n")
    except Exception as error:
        parser.exit(5, "Execution/storage error: " + type(error).__name__ + "\n")
    print(json.dumps({"status": report["run"]["status"], "output_dir": str(args.output_dir),
                      "issues": report["execution_summary"]["issue_count"],
                      "changed_cells": report["execution_summary"]["applied_cell_changes"]}, ensure_ascii=False))
    return code
