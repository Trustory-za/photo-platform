"""Static + dry checks for deploy/oracle (no network, no root, stdlib only).

Nothing here talks to systemd, sudo or a server; scripts that are executed are only run
with --help / no args / a refused argument, inside tmp_path.
"""

from __future__ import annotations

import importlib.util
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
ORACLE = REPO / "deploy" / "oracle"
UNITS = ORACLE / "systemd"
SCRIPTS = sorted(list(ORACLE.glob("*.sh")) + [ORACLE / "tests" / "e2e_sandbox.sh"])

PIN_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]*)(?:\[[^\]]*\])?==([^\s;\\]+)")


def norm(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def lock_pins(path: Path) -> dict[str, tuple[str, int]]:
    """name -> (version, number of --hash=sha256 entries)."""
    pins: dict[str, list] = {}
    cur = None
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = PIN_RE.match(line)
        if m:
            cur = norm(m.group(1))
            pins[cur] = [m.group(2), 0]
        if cur:
            pins[cur][1] += len(re.findall(r"--hash=sha256:[0-9a-f]{64}", line))
    return {k: (v[0], v[1]) for k, v in pins.items()}


def txt_pins(path: Path) -> dict[str, str]:
    out = {}
    for raw in path.read_text().splitlines():
        m = PIN_RE.match(raw.strip())
        if m:
            out[norm(m.group(1))] = m.group(2)
    return out


# ---------------------------------------------------------------- (a) locks
LOCKS = ["requirements.lock", "requirements-dev.lock", "requirements-build.lock"]


@pytest.mark.parametrize("lock", LOCKS)
def test_every_lock_pin_has_hashes(lock):
    pins = lock_pins(REPO / lock)
    assert pins, f"{lock} has no pins"
    for name, (_ver, hashes) in pins.items():
        assert hashes >= 1, f"{lock}: {name} has no --hash=sha256"


@pytest.mark.parametrize("lock", LOCKS)
def test_locks_have_no_index_or_direct_urls(lock):
    text = (REPO / lock).read_text()
    for bad in ("--index-url", "--extra-index-url", "git+", "http://", "https://", " @ "):
        for line in text.splitlines():
            if line.strip().startswith("#"):
                continue  # comments (e.g. 'via' provenance) are not requirements
            assert bad not in line, f"{lock}: forbidden '{bad}' in: {line}"


@pytest.mark.parametrize("txt,lock", [("requirements.txt", "requirements.lock"),
                                      ("requirements-dev.txt", "requirements-dev.lock")])
def test_txt_pins_are_in_matching_lock(txt, lock):
    locked = lock_pins(REPO / lock)
    for name, ver in txt_pins(REPO / txt).items():
        assert name in locked, f"{name} from {txt} missing in {lock}"
        assert locked[name][0] == ver, f"{name}: {txt} says {ver}, {lock} says {locked[name][0]}"


# ---------------------------------------------------------------- (b) shell scripts
SECRET_PATTERNS = [
    re.compile(r"BEGIN .* PRIVATE KEY"),
    re.compile(r"ghp_[A-Za-z0-9]{10,}"),
    re.compile(r"ntn_[A-Za-z0-9]{10,}"),
    re.compile(r"sk_live"),
    re.compile(r"x-access-token"),
    re.compile(r"""(?i)\b\w*(KEY|TOKEN|SECRET)\w*\s*=\s*['"]?[0-9a-fA-F]{32,}"""),
]


def test_scripts_exist():
    names = {p.name for p in SCRIPTS}
    assert {"bootstrap.sh", "deploy.sh", "healthcheck.sh", "backup.sh",
            "proxy-enable.sh", "e2e_sandbox.sh"} <= names


@pytest.mark.parametrize("script", SCRIPTS, ids=lambda p: p.name)
def test_script_hygiene(script):
    text = script.read_text()
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert script.stat().st_mode & stat.S_IXUSR, f"{script.name} is not executable"
    res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
    assert res.returncode == 0, res.stderr
    for pat in SECRET_PATTERNS:
        assert not pat.search(text), f"{script.name} matches secret pattern {pat.pattern}"
    assert "stripe" not in text.lower()


# ---------------------------------------------------------------- (c) systemd units
def unit(name: str) -> str:
    return (UNITS / name).read_text()


LONG_RUNNING = ["sportlens-demo-api.service", "sportlens-demo-web.service"]
ALL_SERVICES = sorted(p.name for p in UNITS.glob("*.service"))


def test_expected_units_exist():
    assert set(ALL_SERVICES) == {
        "sportlens-demo-api.service", "sportlens-demo-web.service", "sportlens-demo-seed.service",
        "sportlens-demo-backup.service", "sportlens-demo-health.service"}
    assert (UNITS / "sportlens-demo-backup.timer").exists()
    assert (UNITS / "sportlens-demo-health.timer").exists()


@pytest.mark.parametrize("name", ALL_SERVICES)
def test_unit_hardening(name):
    text = unit(name)
    for directive in ("NoNewPrivileges=yes", "ProtectSystem=strict", "PrivateTmp=yes",
                      "PrivateDevices=yes", "CapabilityBoundingSet=\n", "LockPersonality=yes",
                      "RestrictSUIDSGID=yes", "ProtectKernelTunables=yes",
                      "ProtectKernelModules=yes", "ProtectControlGroups=yes"):
        assert directive in text, f"{name}: missing {directive.strip()}"
    assert not re.search(r"^User=root\b", text, re.M)
    assert "0.0.0.0" not in text


@pytest.mark.parametrize("name,user,port,envfile", [
    ("sportlens-demo-api.service", "sportlens-api", "8110", "/etc/sportlens/api.env"),
    ("sportlens-demo-web.service", "sportlens-web", "3110", "/etc/sportlens/web.env"),
])
def test_long_running_units(name, user, port, envfile):
    text = unit(name)
    exec_start = re.search(r"^ExecStart=(.*)$", text, re.M).group(1)
    assert f"User={user}" in text
    assert re.search(r"(--host|-H) 127\.0\.0\.1\b", exec_start)
    assert re.search(rf"(--port|-p) {port}\b", exec_start)
    assert f"EnvironmentFile={envfile}" in text
    assert "ReadOnlyPaths=/srv/sportlens" in text
    assert "Restart=on-failure" in text


def test_api_unit_specifics():
    text = unit("sportlens-demo-api.service")
    assert "DEMO_DATA_DIR=/srv/sportlens/data" in text
    assert "PYTHONDONTWRITEBYTECODE=1" in text
    assert "ReadWritePaths=/srv/sportlens/data" in text
    assert "--workers 1" in text
    assert "DEMO_OPERATOR_KEY" not in re.sub(r"(?m)^\s*#.*$", "", text)


def test_web_unit_is_read_only():
    text = unit("sportlens-demo-web.service")
    assert "ReadWritePaths" not in re.sub(r"(?m)^#.*$", "", text)
    assert "DEMO_ALLOW_LOCAL" not in re.sub(r"(?m)^#.*$", "", text)


def test_no_secrets_in_units():
    for p in UNITS.iterdir():
        t = p.read_text()
        assert not re.search(r"(?i)(KEY|TOKEN|SECRET|PASSWORD)\w*=\S{8,}", t), p.name


def test_timers_target_existing_services():
    for t in UNITS.glob("*.timer"):
        target = re.search(r"^Unit=(\S+)", t.read_text(), re.M).group(1)
        assert (UNITS / target).exists()


# ---------------------------------------------------------------- (d) sudoers
SUDOERS = ORACLE / "sudoers" / "sportlens-deploy"


def sudoers_rules() -> list[str]:
    """Logical (continuation-joined, comment-stripped) lines."""
    joined = re.sub(r"\\\n\s*", " ", SUDOERS.read_text())
    return [ln.strip() for ln in joined.splitlines() if ln.strip() and not ln.strip().startswith("#")]


def test_sudoers_has_no_wildcards_or_dangerous_commands():
    cmds = []
    for ln in sudoers_rules():
        if ln.startswith("Cmnd_Alias"):
            cmds += [c.strip() for c in ln.split("=", 1)[1].split(",")]
        elif ln.startswith("Defaults"):
            continue
        else:  # user spec: user HOST=(runas) NOPASSWD: ALIAS, ALIAS
            tail = ln.split(":", 1)[1]
            assert "ALL" not in [c.strip() for c in tail.split(",")], "ALL command granted"
    assert cmds
    for c in cmds:
        assert "*" not in c and c != "ALL"
        assert re.match(r"^/usr/bin/(systemctl|journalctl) ", c), c
    text = SUDOERS.read_text()
    assert "*" not in "\n".join(sudoers_rules())
    for bad in ("bash", "/bin/sh", "env ", "tee", "chmod", "chown", "/cp ", "/mv ", "apt", "vi ", "nano", "su "):
        assert bad not in "\n".join(sudoers_rules()), bad
    assert "NO shell" in text


def test_sudoers_units_exist_and_forms_are_exact():
    names = set(re.findall(r"(sportlens-demo-[a-z]+\.(?:service|timer))", "\n".join(sudoers_rules())))
    assert names
    for n in names:
        assert (UNITS / n).exists(), n
    for ln in sudoers_rules():
        if ln.startswith("Cmnd_Alias"):
            for c in ln.split("=", 1)[1].split(","):
                c = c.strip()
                assert re.fullmatch(
                    r"/usr/bin/systemctl (restart|start|stop) sportlens-demo-[a-z]+\.service"
                    r"|/usr/bin/systemctl status sportlens-demo-[a-z]+\.(service|timer) --no-pager"
                    r"|/usr/bin/journalctl -u sportlens-demo-[a-z]+\.service --no-pager -n 100", c), c


def test_deploy_script_only_uses_allowed_sudo_forms():
    """Every systemctl/journalctl verb deploy.sh issues has an exact sudoers line."""
    rules = "\n".join(sudoers_rules())
    deploy = (ORACLE / "deploy.sh").read_text()
    for verb in re.findall(r'\bsc (restart|start|stop|status) ', deploy):
        assert f"/usr/bin/systemctl {verb} " in rules
    assert '-u "$SEED_UNIT" --no-pager -n 100' in deploy
    assert "-u sportlens-demo-seed.service --no-pager -n 100" in rules


# ---------------------------------------------------------------- (e) Caddy
def test_caddyfile_template():
    text = (ORACLE / "caddy" / "Caddyfile.template").read_text()
    assert "/ready" in text and "/docs" in text and "/redoc" in text and "/openapi.json" in text
    assert "/demo/*/operator/*" in text
    assert "respond @blocked 404" in text
    assert "{$WEB_HOST}" in text and "{$API_HOST}" in text
    assert "127.0.0.1:3110" in text and "127.0.0.1:8110" in text
    assert re.search(r"max_size 4KB", text)
    assert "nosniff" in text and "X-Frame-Options DENY" in text
    live = [ln for ln in text.splitlines() if not ln.strip().startswith("#")]
    assert not any("Strict-Transport-Security" in ln for ln in live), "HSTS must stay commented out"
    assert not re.search(r"\b[a-z0-9-]+\.(com|org|net|io|co\.za|cloud|dev|app)\b", text), "real hostname in template"


def test_proxy_enable_is_gated():
    text = (ORACLE / "proxy-enable.sh").read_text()
    assert "/etc/sportlens/PUBLIC_RELEASE_APPROVED" in text
    assert text.index('[[ -f "$APPROVAL" ]]') < text.index("caddy validate --config")
    assert "proxy-enable" not in re.sub(r"(?m)^\s*#.*$", "", (ORACLE / "bootstrap.sh").read_text())


# ---------------------------------------------------------------- (f) env examples
def test_env_examples_have_no_secret_values():
    api = (ORACLE / "etc" / "api.env.example").read_text()
    web = (ORACLE / "etc" / "web.env.example").read_text()
    live_api = [ln for ln in api.splitlines() if ln.strip() and not ln.startswith("#")]
    assert live_api == ["DEMO_CORS_ORIGINS=https://CHANGE-ME-web-host"]
    assert "# DEMO_OPERATOR_KEY=" in api and "openssl rand -hex 32" in api
    assert "DEMO_DATA_DIR" not in "\n".join(live_api)
    assert "*" not in "\n".join(live_api)
    live_web = [ln for ln in web.splitlines() if ln.strip() and not ln.startswith("#")]
    assert "DEMO_API_URL=http://127.0.0.1:8110" in live_web
    assert not any(ln.startswith("DEMO_ALLOW_LOCAL") for ln in live_web)
    for text in (api, web):
        for pat in SECRET_PATTERNS:
            assert not pat.search(text)
        assert not re.search(r"[0-9a-f]{32,}", text)


# ---------------------------------------------------------------- (g) versions.env
def test_versions_env_pins_node_sha():
    kv = dict(ln.split("=", 1) for ln in (ORACLE / "versions.env").read_text().splitlines()
              if ln.strip() and not ln.startswith("#"))
    assert re.fullmatch(r"\d+\.\d+\.\d+", kv["NODE_VERSION"])
    assert re.fullmatch(r"[0-9a-f]{64}", kv["NODE_ARCH_SHA256_ARM64"])
    assert set(kv) == {"NODE_VERSION", "NODE_ARCH_SHA256_ARM64"}


# ---------------------------------------------------------------- (h) safe execution
def snapshot(root: Path) -> set[str]:
    return {str(p.relative_to(root)) for p in root.rglob("*") if "__pycache__" not in p.parts}


def run(args, tmp_path, **env_extra):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "SPORTLENS_BASE": str(tmp_path / "base"),
           "SPORTLENS_SYSTEMCTL": "/bin/false", "SPORTLENS_ETC": str(tmp_path / "etc")}
    env.update(env_extra)
    return subprocess.run([str(a) for a in args], cwd=tmp_path, env=env, capture_output=True,
                          text=True, timeout=60, check=False)


def test_help_and_refusals_write_nothing_outside_tmp(tmp_path):
    before = snapshot(ORACLE)
    for script in ("deploy.sh", "healthcheck.sh", "backup.sh", "bootstrap.sh", "proxy-enable.sh"):
        res = run([ORACLE / script, "--help"], tmp_path)
        assert res.returncode == 0 and "Usage" in res.stdout, script
    assert run([ORACLE / "bootstrap.sh"], tmp_path).returncode == 1
    assert run([ORACLE / "bootstrap.sh", "--bogus"], tmp_path).returncode == 1
    res = run([ORACLE / "deploy.sh"], tmp_path)
    assert res.returncode == 1
    for sha_arg in ("main", "dev", "abc1234", "A" * 40, "g" * 40):
        res = run([ORACLE / "deploy.sh", "fetch", "backend", sha_arg, "--bundle", "/nonexistent"], tmp_path)
        assert res.returncode != 0, sha_arg
        assert "40-hex" in res.stderr
    # A valid-looking SHA with a missing bundle must also fail, and must not create the base.
    res = run([ORACLE / "deploy.sh", "fetch", "backend", "a" * 40, "--bundle", "/nonexistent"], tmp_path)
    assert res.returncode != 0
    assert not (tmp_path / "base").exists()
    assert snapshot(ORACLE) == before


def test_build_requires_exactly_one_mode(tmp_path):
    res = run([ORACLE / "deploy.sh", "build", "a" * 40, "b" * 40], tmp_path)
    assert res.returncode != 0
    res = run([ORACLE / "deploy.sh", "build", "a" * 40, "b" * 40, "--api-url", "http://x.example.org"], tmp_path)
    assert res.returncode != 0 and "https" in res.stderr


def test_remote_url_validation(tmp_path):
    for url in ("file:///etc", "ext::sh -c id", "https://user:pw@host/x", "git://host/x"):
        res = run([ORACLE / "deploy.sh", "fetch", "backend", "a" * 40, "--remote", url], tmp_path)
        assert res.returncode != 0 and "remote URL" in res.stderr, url


def test_proxy_enable_refuses_without_approval(tmp_path):
    if Path("/etc/sportlens/PUBLIC_RELEASE_APPROVED").exists():
        pytest.skip("approval file exists on this machine")
    res = run([ORACLE / "proxy-enable.sh", "--web-host", "w.example.org", "--api-host", "a.example.org"], tmp_path)
    assert res.returncode != 0 and "not approved" in res.stderr


# ---------------------------------------------------------------- wheel audit helpers
def load_audit():
    spec = importlib.util.spec_from_file_location("aarch64_wheel_audit", ORACLE / "tools" / "aarch64_wheel_audit.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_audit_markers_and_lock_parsing(tmp_path):
    audit = load_audit()
    assert audit.marker_applies(None)
    assert not audit.marker_applies("sys_platform == 'win32'")
    assert audit.marker_applies("python_full_version < '3.15'")
    assert audit.marker_applies("python_version >= '3.9' and sys_platform == 'linux'")
    assert not audit.marker_applies("python_version < '3.9'")
    lock = tmp_path / "x.lock"
    lock.write_text(
        "foo==1.0 \\\n    --hash=sha256:" + "a" * 64 + " \\\n    --hash=sha256:" + "b" * 64 + "\n    # via bar\n"
        "colorama==0.4.6 ; sys_platform == 'win32' \\\n    --hash=sha256:" + "c" * 64 + "\n")
    got = audit.parse_lock(lock)
    assert [e["name"] for e in got] == ["foo"]
    assert got[0]["hashes"] == ["a" * 64, "b" * 64]


def test_audit_parses_real_locks():
    audit = load_audit()
    for lock in LOCKS:
        entries = audit.parse_lock(REPO / lock)
        assert entries and all(e["hashes"] for e in entries)
