"""Download pinned text weights or launch the local, offline Apple Silicon server."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import subprocess
import time

PROJECT = Path(__file__).resolve().parents[1]
HOME = PROJECT / ".local-qwen"
NAME = "Qwen/Qwen3.8-27B"
BASE = "37561816e66b5b9153b1b64c10968c18c1e6f4a0"
REPO = "unsloth/Qwen3.8-27B-GGUF"
REV = "4af51b3542f775b0a8e4b310bfb3f17e01c306c9"
QUANT = "UD-Q3_K_XL"
GGUF = f"Qwen3.8-27B-{QUANT}.gguf"
BUILD = "b13683"
SERVER = HOME / f"llama-{BUILD}/llama-server"
URL = "http://127.0.0.1:18081/v1"
ASSETS = {
    GGUF: (f"https://huggingface.co/{REPO}/resolve/{REV}/{GGUF}",
           "7b20f0679da6f5c6ec7971e241630f44fe1e123e5c99bfea90c433268b355723"),
    "tokenizer.json": (f"https://huggingface.co/{NAME}/resolve/{BASE}/tokenizer.json",
                       "0997f410c57a1f4e53b09e4be8f4a172d90edd9564368fb0847030937229b9f3"),
    "llama.tar.gz": (f"https://github.com/ggml-org/llama.cpp/releases/download/{BUILD}/llama-{BUILD}-bin-macos-arm64.tar.gz",
                     "6883f442716abeedd0aedb4cf896a27d2ac20d01a5c0b2acd3bfa02104e240c7")
}
COMMAND = [str(SERVER), "--model", str(HOME/GGUF), "--alias", NAME, "--host", "127.0.0.1",
           "--port", "18081", "--offline", "--no-ui", "--no-mmproj", "--parallel", "1",
           "--ctx-size", "8192", "--gpu-layers", "all", "--flash-attn", "on",
           "--no-cache-prompt", "--cache-ram", "0", "--reasoning", "off",
           "--chat-template-kwargs", '{"enable_thinking":false}', "--seed", "17"]

def digest(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()

def fetch_weights(url, target, expected):
    """Range requests bound the amount lost if a transfer is interrupted."""
    total, size = 13146393504, 128 * 1024**2
    parts = HOME / "parts"
    parts.mkdir(exist_ok=True)
    temp = HOME / (target.name + ".partial")
    with temp.open('ab') as out:
        out.truncate(total)
    def fetch(start):
        end = min(start + size, total) - 1
        path = parts / str(start)
        done = parts / f'{start}.done'
        if done.exists():
            with temp.open('rb') as f:
                f.seek(start)
                if hashlib.sha256(f.read(end-start+1)).hexdigest() == done.read_text():
                    return
        for attempt in range(6):
            r = subprocess.run(['curl','-fsSL','--connect-timeout','15','--max-time','105',
                                '--range',f'{start}-{end}', '--max-filesize',str(end-start+1),
                                '-o',str(path),'-w','%{http_code}',url],capture_output=True)
            if not r.returncode and r.stdout==b'206' and path.stat().st_size==end-start+1:
                break
            time.sleep(2**attempt)
        else:
            raise RuntimeError(f'Failed to download byte range {start}-{end}')
        with temp.open('r+b') as f, path.open('rb') as p:
            f.seek(start)
            while chunk := p.read(2**20):
                f.write(chunk)
        done.write_text(digest(path))
        path.unlink()
        print('range complete',start,end,flush=True)
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch, range(0,total,size)))
    if digest(temp) != expected:
        raise ValueError('GGUF digest mismatch')
    temp.replace(target)
    for marker in parts.glob('*.done'):
        marker.unlink()

def verify(download=False):
    HOME.mkdir(exist_ok=True)
    for file, (url, expected) in ASSETS.items():
        path = HOME / file
        if download and (not path.exists() or digest(path) != expected):
            if file == GGUF:
                fetch_weights(url, path, expected)
            else:
                subprocess.run(["curl", "-fSL", "--retry", "4", "-o", path, url], check=True)
        if digest(path) != expected:
            raise ValueError(f"SHA-256 mismatch: {file}")
        print(file, path.stat().st_size, expected, flush=True)
    if download and not SERVER.exists():
        subprocess.run(["tar", "-xzf", HOME / 'llama.tar.gz', "-C", HOME], check=True)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["download","verify","serve"])
    action = parser.parse_args().command
    verify(action == "download")
    if action == "serve":
        print("launch_unix", time.time(), flush=True)
        os.execv(SERVER, COMMAND)
