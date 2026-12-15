#!/usr/bin/env python3
"""aarch64_wheel_audit.py -- prove every hash-pinned package has an aarch64-usable artefact.

Stdlib only. For each ``name==version`` in the given lock file(s) it runs
``python -I -m pip download --no-deps --only-binary=:all: --require-hashes`` with the
manylinux/aarch64 platform tags for CPython 3.12 into a fresh temp dir and classifies the
result:

  pure (py3-none-any) | aarch64 binary wheel (<file>) | NO aarch64 wheel (sdist only)

If no wheel exists, sdist availability is confirmed WITHOUT executing anything: the sdist
URL is read from the PyPI JSON API (stdlib urllib) and the bytes are only hashed. (A
``pip download --no-binary`` would run the project's build backend to read metadata, i.e.
execute downloaded code; this tool never does that.)

Every downloaded file's sha256 must be among the lock hashes. Exit status is non-zero if
any package has neither a usable wheel nor a hash-matching sdist.

Usage: aarch64_wheel_audit.py --lock requirements.lock [--lock ...] --out TABLE.md
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

PLATFORMS = [
    "manylinux2014_aarch64",
    "manylinux_2_17_aarch64",
    "manylinux_2_28_aarch64",
    "manylinux_2_34_aarch64",
    "manylinux_2_39_aarch64",
    "linux_aarch64",
]
# Target environment for marker evaluation (Ubuntu 24.04 aarch64, CPython 3.12).
ENV = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "os_name": "posix",
    "platform_machine": "aarch64",
    "platform_release": "",
    "platform_version": "",
    "python_version": "3.12",
    "python_full_version": "3.12.3",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "implementation_version": "3.12.3",
    "extra": "",
}
VERSION_VARS = {"python_version", "python_full_version", "implementation_version"}
REQ_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(\[[^\]]*\])?==([^\s;\\]+)\s*(?:;\s*(.*?))?\s*\\?$")
HASH_RE = re.compile(r"--hash=sha256:([0-9a-f]{64})")


def _vtuple(text: str) -> tuple[int, ...]:
    return tuple(int(p) for p in re.findall(r"\d+", text))


def marker_applies(marker: str | None) -> bool:
    """True if the PEP 508 marker holds on linux/aarch64/cp312. Unparseable => True (be conservative)."""
    if not marker:
        return True
    try:
        tree = ast.parse(marker.strip(), mode="eval")
    except SyntaxError:
        return True

    def ev(node):
        if isinstance(node, ast.Expression):
            return ev(node.body)
        if isinstance(node, ast.BoolOp):
            vals = [ev(v) for v in node.values]
            return all(vals) if isinstance(node.op, ast.And) else any(vals)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return not ev(node.operand)
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return ENV[node.id]
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            left_node, right_node = node.left, node.comparators[0]
            left, right, op = ev(left_node), ev(right_node), node.ops[0]
            is_ver = any(isinstance(n, ast.Name) and n.id in VERSION_VARS for n in (left_node, right_node))
            if is_ver and isinstance(op, (ast.Lt, ast.LtE, ast.Gt, ast.GtE, ast.Eq, ast.NotEq)):
                left, right = _vtuple(str(left)), _vtuple(str(right))
            table = {ast.Eq: lambda a, b: a == b, ast.NotEq: lambda a, b: a != b,
                     ast.Lt: lambda a, b: a < b, ast.LtE: lambda a, b: a <= b,
                     ast.Gt: lambda a, b: a > b, ast.GtE: lambda a, b: a >= b,
                     ast.In: lambda a, b: a in b, ast.NotIn: lambda a, b: a not in b}
            return table[type(op)](left, right)
        raise ValueError("unsupported marker syntax")

    try:
        return bool(ev(tree))
    except (ValueError, KeyError, TypeError):
        return True


def parse_lock(path: Path) -> list[dict]:
    """Return [{name, version, hashes}] for entries applicable to linux/aarch64/cp312."""
    entries: list[dict] = []
    cur: dict | None = None
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = REQ_RE.match(line)
        if m and not line.startswith("--"):
            cur = {"name": m.group(1), "version": m.group(3), "marker": m.group(4), "hashes": []}
            cur["hashes"] += HASH_RE.findall(line)
            entries.append(cur)
        elif cur is not None:
            cur["hashes"] += HASH_RE.findall(line)
    return [e for e in entries if marker_applies(e["marker"])]


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def pip_download(entry: dict) -> tuple[bool, list[Path], str, tempfile.TemporaryDirectory]:
    tmp = tempfile.TemporaryDirectory(prefix="aarch64-audit-")
    req = Path(tmp.name) / "req.txt"
    req.write_text(
        f"{entry['name']}=={entry['version']} " + " ".join(f"--hash=sha256:{h}" for h in entry["hashes"]) + "\n",
        encoding="utf-8",
    )
    out_dir = Path(tmp.name) / "dl"
    out_dir.mkdir()
    cmd = [sys.executable, "-I", "-m", "pip", "download", "--isolated", "--disable-pip-version-check",
           "--no-input", "--no-deps", "--only-binary=:all:", "--require-hashes",
           "--python-version", "3.12", "--implementation", "cp",
           "--abi", "cp312", "--abi", "abi3", "--abi", "none"]
    for plat in PLATFORMS:
        cmd += ["--platform", plat]
    cmd += ["-d", str(out_dir), "-r", str(req)]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, check=False)
    files = sorted(p for p in out_dir.iterdir() if p.is_file())
    return proc.returncode == 0 and bool(files), files, proc.stderr.strip().splitlines()[-1] if proc.stderr.strip() else "", tmp


def sdist_check(entry: dict) -> tuple[str, str]:
    """(status, detail): fetch the sdist bytes from PyPI and hash them. Nothing is executed."""
    url = f"https://pypi.org/pypi/{entry['name']}/{entry['version']}/json"
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:  # noqa: S310 - fixed https host
            meta = json.load(resp)
        sdists = [u for u in meta.get("urls", []) if u.get("packagetype") == "sdist"]
        if not sdists:
            return "none", "no sdist on PyPI"
        for u in sdists:
            with urllib.request.urlopen(u["url"], timeout=120) as resp:  # noqa: S310
                digest = hashlib.sha256(resp.read()).hexdigest()
            if digest in entry["hashes"]:
                return "ok", u["filename"]
        return "hash-mismatch", sdists[0]["filename"]
    except Exception as exc:  # noqa: BLE001 - network problems are reported, not fatal to the run
        return "error", type(exc).__name__


def audit(entry: dict) -> dict:
    row = {"name": entry["name"], "version": entry["version"], "result": "", "file": "", "hash": "", "ok": False}
    ok, files, err, tmp = pip_download(entry)
    try:
        if ok:
            f = files[0]
            digest = sha256_file(f)
            row["file"] = f.name
            row["hash"] = "match" if digest in entry["hashes"] else "MISMATCH"
            if f.suffix != ".whl":
                row["result"] = f"unexpected artefact ({f.name})"
            elif f.name.endswith("-none-any.whl"):
                row["result"] = "pure (py3-none-any)"
                row["ok"] = row["hash"] == "match"
            else:
                row["result"] = f"aarch64 binary wheel ({f.name})"
                row["ok"] = row["hash"] == "match" and "aarch64" in f.name
        else:
            status, detail = sdist_check(entry)
            row["result"] = "NO aarch64 wheel (sdist only)"
            row["file"] = detail if status == "ok" else f"{status}: {detail}"
            row["hash"] = "match" if status == "ok" else status
            row["ok"] = status == "ok"
            if err:
                row["file"] += f" [pip: {err[:80]}]"
    finally:
        tmp.cleanup()
    return row


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--lock", action="append", required=True, type=Path, help="hash-pinned lock (repeatable)")
    ap.add_argument("--out", required=True, type=Path, help="Markdown table to write")
    args = ap.parse_args(argv)

    merged: dict[tuple[str, str], dict] = {}
    for lock in args.lock:
        for e in parse_lock(lock):
            key = (norm(e["name"]), e["version"])
            if key in merged:
                merged[key]["hashes"] = sorted(set(merged[key]["hashes"]) | set(e["hashes"]))
            else:
                e["hashes"] = sorted(set(e["hashes"]))
                merged[key] = e
    rows = []
    for key in sorted(merged):
        e = merged[key]
        if not e["hashes"]:
            rows.append({"name": e["name"], "version": e["version"], "result": "NO HASHES IN LOCK", "file": "", "hash": "", "ok": False})
        else:
            print(f"auditing {e['name']}=={e['version']} ...", file=sys.stderr)
            rows.append(audit(e))

    lines = ["| Package | Version | Result | Artefact | sha256 vs lock |", "|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['name']} | {r['version']} | {r['result']} | {r['file']} | {r['hash']} |")
    bad = [r for r in rows if not r["ok"]]
    lines += ["", f"Locks: {', '.join(p.name for p in args.lock)}. Target: cp312, aarch64 (manylinux2014 .. 2_39, linux_aarch64).",
              f"Result: {len(rows) - len(bad)}/{len(rows)} packages OK" + ("" if not bad else f"; PROBLEMS: {', '.join(r['name'] for r in bad)}")]
    args.out.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("\n".join(lines[-2:]))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
