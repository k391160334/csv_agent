"""Mac process isolation and source verification used by the scenario runner."""

import importlib.metadata
import json
import subprocess
import sys
from pathlib import Path
from urllib.request import urlopen

import local_model as model
from common import PROJECT, ROOT, SCHEMA, check, read, save, sha

WORKER = ROOT / "mac_worker.py"
PYTHON = Path(sys.executable)


def isolated_command(work):
    # No shell, no evaluator, no other runs, no outgoing connections except the local server.
    reads = [
        sys.prefix,
        sys.base_prefix,
        "/System",
        "/usr/lib",
        "/usr/share",
        "/private/var/db/timezone",
        "/private/etc",
        "/dev",
        "/Library/Apple",
    ]
    profile = """(version 1)
    (deny default)
    (allow sysctl-read mach-lookup file-map-executable)
    (allow file-read-metadata)
    (allow file-read* (literal %s) (literal %s) %s)
    (allow file-read* file-write* (subpath %s))
    (allow network-outbound (remote ip "localhost:18081"))
    """ % (
        json.dumps(str(WORKER)),
        json.dumps(str(model.HOME / "tokenizer.json")),
        " ".join("(subpath " + json.dumps(str(p)) + ")" for p in reads),
        json.dumps(str(work)),
    )
    return [str(PYTHON), "-I", "-B", str(WORKER), profile]


def invoke(work):
    env = dict(
        PATH="/usr/bin:/bin",
        LANG="en_US.UTF-8",
        HOME=str(work),
        TMPDIR=str(work),
        OMP_NUM_THREADS="1",
        OPENBLAS_NUM_THREADS="1",
        TOKENIZERS_PARALLELISM="false",
    )
    timeout = read(work / "config.json")["budget"]
    limit = timeout["max_elapsed_seconds"]
    watchdog = None if limit is None else limit + timeout["finalization_timeout_seconds"] + 60
    with (work.parent / "stdout.log").open("x") as out, (work.parent / "stderr.log").open("x") as err:
        try:
            code = subprocess.run(
                isolated_command(work), env=env, cwd=work, stdout=out, stderr=err, timeout=watchdog
            ).returncode
        except subprocess.TimeoutExpired:
            code = 124
    save(work.parent / "exit.json", {"exit_code": code})
    return code


def stage(work, cfg, raw, request):
    work.mkdir(parents=True)
    save(work / "config.json", cfg)
    (work / "input.csv").write_bytes(raw)
    (work / "request.txt").write_bytes(request.encode("utf-8"))


def inspect_server():
    with urlopen(model.URL + "/models", timeout=10) as response:
        models = json.load(response)
    check(model.NAME in [r["id"] for r in models["data"]], "model not found")
    with urlopen(model.URL[:-3] + "/props", timeout=10) as response:
        props = json.load(response)
    settings = props["default_generation_settings"]
    check(props["total_slots"] == 1 and settings["n_ctx"] == 8192, "unexpected slots or context")
    check(settings["params"]["seed"] == 17, "seed configuration not present")
    check(Path(props["model_path"]).resolve() == model.HOME / model.GGUF, "unexpected loaded model")
    return {
        k: props[k] for k in ["build_info", "total_slots", "model_path", "default_generation_settings"]
    }


def agent_info():
    # Inspect the installed distribution without importing the agent from the evaluator.
    dist = importlib.metadata.distribution("csv-repair-agent")
    source = PROJECT / "src/csv_agent"
    hashes = {}
    for path in sorted(source.rglob("*")):
        if path.suffix not in (".json", ".py"):
            continue
        rel = path.relative_to(source)
        data = path.read_bytes()
        check(
            data == dist.locate_file(Path("csv_agent") / rel).read_bytes(),
            f"wrong installed version: {rel}",
        )
        hashes[str(rel)] = sha(data)
    check(hashes["resources/issues.schema.json"] == sha(SCHEMA.read_bytes()), "schema drift")
    return dict(
        version=dist.version, files=hashes, revision=sha(json.dumps(hashes, sort_keys=True).encode())
    )
