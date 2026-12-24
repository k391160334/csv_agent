"""Reproduce the 12 fixed runs on Apple Silicon without changing agent code."""

import argparse
import csv
import importlib.metadata
import json
import platform
import random
import subprocess
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

from common import PLAN, PROJECT, ROOT, check, digest, read, records, save, sha
import local_model as model
from runtime import WORKER, agent_info, inspect_server, invoke, stage


def now():
    return datetime.now(timezone.utc).isoformat()


def validate_plan(plan, sources=None):
    samples = plan["sampling"]
    ids = set()
    for item in samples["datasets"]:
        k = item["dataset_id"]
        ids.add(k)
        chosen = item["rows_zero_based"]
        excluded = set(item["excluded_rows_zero_based"])
        pool = [i for i in range(item["source_rows"]) if i not in excluded]
        derived = int(sha(f"{samples['seed']}:{k}".encode())[:16], 16)
        check(len(pool) == item["pool"] and derived == item["derived_seed"], "seed or pool")
        check(chosen == sorted(random.Random(derived).sample(pool, 100)), "sample positions")
        check(len(set(chosen)) == 100 and not set(chosen) & excluded, "overlap")
        f = ROOT / item["files"]["dirty"]
        check(digest(f) == item["hashes"]["dirty"], "input checksum")
        with f.open(encoding="utf-8-sig", newline="") as stream:
            header, *body = csv.reader(stream, strict=True)
        check(len(body) == 100 and all(len(r) == len(header) == item["columns"] for r in body), "shape")
        check(header[item["focus_column_index"]] == item["focus_column_name"], "focus")
        if sources is not None:
            src = sources / k / "dirty.csv"
            check(digest(src) == item["source_sha256"], "source checksum")
            head, *raw = records(src)
            check(len(raw) == item["source_rows"], "source rows")
            check(head + b"".join(raw[i] for i in chosen) == f.read_bytes(), "sample bytes")
            with src.open(encoding="utf-8-sig", newline="") as stream:
                _, *rows = csv.reader(stream, strict=True)
            check(not set(map(tuple, body)) & {tuple(rows[i]) for i in excluded}, "identical rows")
        print(k, len(body), "rows,", len(header), "columns, 0 overlapping positions")
    jobs = plan["schedule"]
    expected = Counter((k, s) for k in ids for s in ["S1", "S2", "S3", "S4"])
    check(Counter((r["dataset_id"], r["scenario_id"]) for r in jobs) == expected, "scenario coverage")
    check(len(jobs) == len(set(r["run_key"] for r in jobs)) == 12, "run count")
    for r in jobs:
        check(r["condition_id"] == "FULL" and r["repeat_id"] == "r01", "mode")
        check(
            int(r["llm_seed_requested"]) == plan["config"]["model"]["generation_parameters"]["seed"],
            "seed",
        )
        check(sha(r["user_request"].encode()) == r["request_sha256"], "request hash")
    for k in ids:
        q = {r["scenario_id"]: r["user_request"] for r in jobs if r["dataset_id"] == k}
        check(q["S1"] == "" and q["S2"] == q["S4"] + " " + q["S3"], "scenario definitions")
    check(agent_info() == plan["agent"], "installed agent must match source and plan")
    print("Verified all inputs, 12 scenarios and the installed agent.")


def freeze(plan):
    from csv_agent.prompts import ROLES

    cfg = plan["config"]
    cfg["model"]["tokenizer_path"] = str((PROJECT / cfg["model"]["tokenizer_path"]).resolve())
    server = inspect_server()
    check(server["build_info"] == plan["server_build"], "server build")
    prompts = {k: v + "\n" + cfg["model"]["system_policy"] for k, v in ROLES.items()}
    check({k: sha(v.encode()) for k, v in prompts.items()} == plan["system_sha256"], "prompt drift")
    meta = dict(
        frozen_utc=now(),
        agent=agent_info(),
        git_commit=plan["agent_commit"],
        config=cfg,
        server=server,
        model=model.NAME,
        repo=model.REPO,
        weights=model.GGUF,
        revision=model.REV,
        tokenizer=model.BASE,
        command=model.COMMAND,
        python=sys.version,
        platform=platform.platform(),
        machine=subprocess.check_output(
            ["sysctl", "machdep.cpu.brand_string", "hw.logicalcpu", "hw.memsize"], text=True
        ),
        packages=sorted(f"{d.name}=={d.version}" for d in importlib.metadata.distributions()),
        harness={
            str(p.relative_to(PROJECT)): digest(p)
            for p in [
                Path(__file__).resolve(),
                WORKER,
                ROOT / "runtime.py",
                ROOT / "common.py",
                ROOT / "local_model.py",
                PLAN,
            ]
        },
        config_sha256=sha(json.dumps(cfg, ensure_ascii=False, indent=2).encode()),
        system_sha256=plan["system_sha256"],
    )
    dest.mkdir(parents=True)
    jobs = plan["schedule"]
    save(dest / "requests.json", {r["request_id"]: r["user_request"] for r in jobs})
    save(dest / "schedule.json", [{k: v for k, v in r.items() if k != "user_request"} for r in jobs])
    save(dest / "environment.json", meta)
    save(dest / "system_prompts.json", prompts)
    save(dest / "samples.json", plan["sampling"])
    for item in plan["sampling"]["datasets"]:
        f = Path(item["files"]["dirty"])
        (dest / f).parent.mkdir(exist_ok=True)
        with (dest / f).open("xb") as output:
            output.write((ROOT / f).read_bytes())
    save(
        dest / "freeze.json",
        {str(p.relative_to(dest)): digest(p) for p in dest.rglob("*") if p.is_file()},
    )


def run():
    meta = read(dest / "environment.json")
    samples = {x["dataset_id"]: x for x in read(dest / "samples.json")["datasets"]}
    req = read(dest / "requests.json")
    for n, j in enumerate(read(dest / "schedule.json"), 1):
        key = j["run_key"]
        d = j["dataset_id"]
        item = samples[d]
        work = dest / "runs" / key / "agent"
        if (work.parent / "exit.json").exists():
            continue
        check(not work.parent.exists(), "preserve incomplete attempt")
        check(
            all(digest(dest / p) == h for p, h in read(dest / "freeze.json").items()),
            "experiment drift",
        )
        check(all(digest(PROJECT / p) == h for p, h in meta["harness"].items()), "launcher drift")
        check(
            agent_info() == meta["agent"] and inspect_server() == meta["server"], "code or server drift"
        )
        stage(work, meta["config"], (dest / item["files"]["dirty"]).read_bytes(), req[j["request_id"]])
        check(
            digest(work / "input.csv") == item["hashes"]["dirty"]
            and digest(work / "request.txt") == j["request_sha256"]
            and digest(work / "config.json") == meta["config_sha256"],
            "stage",
        )
        print(now(), n, key, d, j["scenario_id"], "started", flush=True)
        start = now()
        code = invoke(work)
        save(work.parent / "time.json", dict(start=start, finish=now()))
        print(
            now(),
            n,
            key,
            d,
            j["scenario_id"],
            code,
            (work.parent / "stdout.log").read_text().strip(),
            flush=True,
        )
        if code not in (0, 10):
            print("Exit", code, "saved without retry", flush=True)
    check(agent_info() == meta["agent"], "final code drift")
    print(now(), "finished", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["check", "start", "resume"])
    parser.add_argument("--sources", type=Path, help="Optional local parent of <dataset>/dirty.csv")
    parser.add_argument("--output", type=Path, default=ROOT / "outputs" / "run")
    args = parser.parse_args()
    dest = args.output.resolve()
    plan = read(PLAN)
    validate_plan(plan, args.sources)
    if args.action == "start":
        freeze(plan)
    if args.action != "check":
        run()
