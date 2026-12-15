"""Static + dry checks for deploy/oracle (no network, no root, stdlib only).

Nothing here talks to systemd, sudo or a server; scripts that are executed are only run
with --help / no args / a refused argument, or (backup.sh only) against throwaway data in
tmp_path.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import urllib.parse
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


@pytest.mark.parametrize("lock", LOCKS)
def test_locks_have_no_local_path_leaks(lock):
    """`# via` provenance comments must not leak a local path or scratch directory."""
    text = (REPO / lock).read_text()
    assert "/home/" not in text, f"{lock} leaks a /home/ path"
    assert "scratch" not in text, f"{lock} leaks a scratch path"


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


def test_no_return_traps_anywhere():
    """A RETURN trap is global in bash: it fires again for the caller (with locals gone, which
    aborts under `set -u`). Use a subshell with its own EXIT trap instead."""
    for script in SCRIPTS:
        for n, line in enumerate(script.read_text().splitlines(), 1):
            assert not re.search(r"trap .* RETURN", line), f"{script.name}:{n}: {line.strip()}"


def live(text: str) -> str:
    return re.sub(r"(?m)^\s*#.*$", "", text)


def test_bootstrap_never_sources_versions_env():
    text = live((ORACLE / "bootstrap.sh").read_text())
    for line in text.splitlines():
        assert not re.match(r"\s*(source|\.)\s+.*versions\.env", line), line
    assert "NODE_ARCH_SHA256_ARM64" in text and r"^[A-Z0-9_]+=[A-Za-z0-9._-]+$" in text
    assert "^[0-9a-f]{64}$" in text


def test_bootstrap_apt_list_and_lock_timeout():
    text = (ORACLE / "bootstrap.sh").read_text()
    pkgs = re.search(r"APT_PACKAGES=\(([^)]*)\)", text, re.S).group(1).split()
    assert "python3-pip" not in pkgs
    assert {"openssh-client", "python3.12", "python3.12-venv", "git", "sqlite3", "python3"} <= set(pkgs)
    apt_lines = [ln for ln in live(text).splitlines() if "apt-get" in ln]
    assert apt_lines and all("DPkg::Lock::Timeout=300" in ln for ln in apt_lines)


def test_bootstrap_directory_layout_and_trust_model():
    text = (ORACLE / "bootstrap.sh").read_text()
    dirs = {m.group(1): m.group(2).split() for m in
            re.finditer(r"^\s*ensure_dir (/\S+)\s+(.*)$", live(text), re.M)}
    assert dirs["/srv/sportlens"] == ["root", "root", "0755"]
    assert dirs["/srv/sportlens/app"] == ["sportlens-deploy", "sportlens-app", "0755"]
    assert dirs["/srv/sportlens/app/releases"][0] == "sportlens-deploy"
    assert dirs["/srv/sportlens/app/src"][0] == "sportlens-deploy"
    assert dirs["/srv/sportlens/data"] == ["sportlens-api", "sportlens-api", "0750"]
    # backups: group sportlens-deploy + setgid so the operator can read them; NOT sportlens-app.
    assert dirs["/srv/sportlens/backup"] == ["sportlens-api", "sportlens-deploy", "2750"]
    for path, (owner, _g, _m) in dirs.items():
        if path in ("/srv/sportlens/data", "/srv/sportlens/backup"):
            assert owner != "sportlens-deploy"
    assert 'chmod "$mode" "$path"' in text  # setgid is applied explicitly after install -d


def _copy_pkg(tmp_path: Path) -> Path:
    """A copy of the package with go-w stripped, like the runbook's `chmod -R go-w` after scp."""
    pkg = tmp_path / "pkg"
    shutil.copytree(ORACLE, pkg, ignore=shutil.ignore_patterns("__pycache__"))
    subprocess.run(["chmod", "-R", "go-w", str(pkg)], check=True)
    return pkg


@pytest.mark.parametrize("script,args", [("bootstrap.sh", ["--check"]),
                                         ("proxy-enable.sh", ["--web-host", "w.example.org", "--api-host", "a.example.org"])])
def test_root_scripts_refuse_untrusted_package_dir(tmp_path, script, args):
    """From a world/group-writable copy the script must refuse before doing anything else, and the
    message must name the package directory itself (tmp's parent /tmp is 1777, so a generic
    'writable' match would pass vacuously)."""
    pkg = _copy_pkg(tmp_path)
    real = str(pkg.resolve())
    for mode, label in ((0o777, "world"), (0o775, "group")):
        pkg.chmod(mode)
        res = run([pkg / script, *args], tmp_path)
        assert res.returncode != 0, label
        assert f"{real} is group- or world-writable" in res.stderr, (label, res.stderr)
        assert "refuses to run" in res.stderr
        assert "approved" not in res.stderr   # refused before the approval gate


@pytest.mark.parametrize("script,args", [("bootstrap.sh", ["--check"]),
                                         ("proxy-enable.sh", ["--web-host", "w.example.org", "--api-host", "a.example.org"])])
def test_root_scripts_refuse_writable_file_inside_package(tmp_path, script, args):
    pkg = _copy_pkg(tmp_path)
    victim = (pkg / "caddy" / "Caddyfile.template") if script == "proxy-enable.sh" else (pkg / "systemd" / sorted(
        p.name for p in (pkg / "systemd").iterdir())[0])
    victim.chmod(0o666)
    res = run([pkg / script, *args], tmp_path)
    assert res.returncode != 0
    assert str(victim.resolve()) in res.stderr, res.stderr
    assert "refuses to run" in res.stderr


def test_proxy_enable_trust_check_is_inline_and_first():
    text = live((ORACLE / "proxy-enable.sh").read_text())
    assert "check_trusted_path() {" in text and "pwd -P" in text and "SUDO_UID" in text
    assert "sportlens-deploy" in text and "-perm /022" in text
    for line in text.splitlines():
        assert not re.match(r"\s*(source|\.)\s", line), line   # no helper file is loaded
    call = text.index("\ncheck_trusted_path\n")
    assert text.index("-h|--help") < call < text.index('[[ -f "$APPROVAL" ]]')
    assert call < text.index("caddy validate --config")
    assert '! -L "$TEMPLATE"' in text


def _parse_versions_snippet() -> str:
    text = (ORACLE / "bootstrap.sh").read_text()
    req = re.search(r"(?ms)^require_regular\(\) \{.*?^\}\n", text).group(0)
    start = text.index('NODE_VERSION="" NODE_ARCH_SHA256_ARM64=""')
    end = text.index("\nparse_versions\n", start) + 1
    return ('die() { echo "FAIL $1" >&2; exit 1; }\n' + req + text[start:end]
            + 'parse_versions\necho "OK $NODE_VERSION $NODE_ARCH_SHA256_ARM64"\n')


def _run_parse(tmp_path: Path, content: bytes):
    d = tmp_path / "pv"
    d.mkdir(exist_ok=True)
    (d / "versions.env").write_bytes(content)
    return subprocess.run(["bash", "-c", _parse_versions_snippet()], cwd=d, capture_output=True, text=True,
                          env={"PATH": os.environ["PATH"], "SCRIPT_DIR": str(d)}, timeout=30, check=False), d


GOOD_SHA = "a" * 64


def test_parse_versions_accepts_valid_file(tmp_path):
    res, _ = _run_parse(tmp_path, f"# comment\n\nNODE_VERSION=22.24.0\nNODE_ARCH_SHA256_ARM64={GOOD_SHA}\n".encode())
    assert res.returncode == 0, res.stderr
    assert f"OK 22.24.0 {GOOD_SHA}" in res.stdout
    # the real file shipped in the package is accepted too
    real = (ORACLE / "versions.env").read_bytes()
    res, _ = _run_parse(tmp_path, real)
    assert res.returncode == 0, res.stderr


@pytest.mark.parametrize("label,content", [
    ("unknown key", f"NODE_VERSION=22.24.0\nEVIL=1\nNODE_ARCH_SHA256_ARM64={GOOD_SHA}\n"),
    ("crlf", f"NODE_VERSION=22.24.0\r\nNODE_ARCH_SHA256_ARM64={GOOD_SHA}\r\n"),
    ("short sha", "NODE_VERSION=22.24.0\nNODE_ARCH_SHA256_ARM64=" + "a" * 63 + "\n"),
    ("uppercase sha", "NODE_VERSION=22.24.0\nNODE_ARCH_SHA256_ARM64=" + "A" * 64 + "\n"),
    ("bad version", f"NODE_VERSION=22.24\nNODE_ARCH_SHA256_ARM64={GOOD_SHA}\n"),
    ("missing key", "NODE_VERSION=22.24.0\n"),
    ("command substitution", f"NODE_VERSION=$(touch PWNED)\nNODE_ARCH_SHA256_ARM64={GOOD_SHA}\n"),
    ("backtick", f"NODE_VERSION=22.24.0\nNODE_ARCH_SHA256_ARM64=`touch PWNED`\n"),
    ("export prefix", f"export NODE_VERSION=22.24.0\nNODE_ARCH_SHA256_ARM64={GOOD_SHA}\n"),
])
def test_parse_versions_rejects_and_never_executes(tmp_path, label, content):
    res, d = _run_parse(tmp_path, content.encode())
    assert res.returncode != 0, label
    assert "OK " not in res.stdout, label
    assert not (d / "PWNED").exists(), f"{label}: payload was executed"


def test_bootstrap_rejects_bad_versions_env_and_symlinks(tmp_path):
    """Both are only reachable from a trusted dir; assert the guards exist in the source."""
    text = live((ORACLE / "bootstrap.sh").read_text())
    assert "require_regular" in text and "-L " in text
    assert text.index("check_trusted_path\n") < text.index("parse_versions\n")
    assert text.index("check_trusted_path\n") < text.index("step_platform\n")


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
    assert "ReadOnlyPaths=/srv/sportlens/app\n" in text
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


@pytest.mark.parametrize("name", ALL_SERVICES)
def test_units_use_the_root_owned_layout(name):
    text = live(unit(name))
    assert not re.search(r"/srv/sportlens/(current|previous|releases|src)\b", text), name
    assert "ReadOnlyPaths=/srv/sportlens\n" not in text
    for rw in re.findall(r"^ReadWritePaths=(.*)$", text, re.M):
        for path in rw.split():
            assert path in ("/srv/sportlens/data", "/srv/sportlens/backup"), (name, path)


def test_condition_path_exists_only_where_a_skip_is_harmless():
    for n in ("sportlens-demo-api.service", "sportlens-demo-web.service", "sportlens-demo-health.service"):
        assert re.search(r"^ConditionPathExists=/srv/sportlens/app/current/", unit(n), re.M), n
    for n in ("sportlens-demo-seed.service", "sportlens-demo-backup.service"):
        assert "ConditionPathExists" not in live(unit(n)), f"{n}: a silent skip would hide failures"


def test_procsubset_is_dropped_only_from_the_web_unit():
    assert "ProcSubset" not in live(unit("sportlens-demo-web.service"))
    assert "ProcSubset=pid" in unit("sportlens-demo-api.service")


def test_backup_unit_umask_lets_the_operator_group_read():
    text = unit("sportlens-demo-backup.service")
    assert re.search(r"^UMask=0027$", text, re.M)
    assert "ReadWritePaths=/srv/sportlens/backup /srv/sportlens/data" in text
    assert "umask 027" in (ORACLE / "backup.sh").read_text()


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


def sudoers_commands() -> set[str]:
    out = set()
    for ln in sudoers_rules():
        if ln.startswith("Cmnd_Alias"):
            out |= {c.strip() for c in ln.split("=", 1)[1].split(",")}
    return out


def test_sudoers_defaults():
    defaults = [ln for ln in sudoers_rules() if ln.startswith("Defaults")]
    joined = "\n".join(defaults)
    assert "Defaults:sportlens-deploy !setenv" in defaults
    assert "Defaults:sportlens-deploy use_pty" in defaults
    assert "Defaults:sportlens-deploy env_reset" in defaults
    assert "requiretty" not in joined


def test_deploy_script_only_uses_allowed_sudo_forms():
    """Every `sc <verb> <unit> [--no-pager]` and journalctl call form in deploy.sh must have an
    exactly matching line in the sudoers file (expected strings are built from deploy.sh)."""
    deploy = (ORACLE / "deploy.sh").read_text()
    code = live(deploy)
    consts = dict(re.findall(r'^([A-Z_]+_UNIT)="([^"]+)"$', code, re.M))
    assert {"API_UNIT", "WEB_UNIT", "SEED_UNIT", "BACKUP_UNIT"} <= set(consts)
    loops = {m.group(1): m.group(2).split() for m in re.finditer(r"for (\w+) in ([^;]+); do", code)}

    def resolve(tok: str) -> list[str]:
        tok = tok.strip('"')
        if tok.startswith("$"):
            name = tok.lstrip("${").rstrip("}")
            if name in consts:
                return [consts[name]]
            if name in loops:
                return [x for t in loops[name] for x in resolve(t)]
            raise AssertionError(f"unresolved variable in a sudo call form: {tok}")
        return [tok]

    allowed = sudoers_commands()
    expected: set[str] = set()
    calls = re.findall(r'\bsc (restart|start|stop|status) ("?\$?\{?\w[\w.-]*\}?"?)( --no-pager)?', code)
    assert {c[0] for c in calls} == {"restart", "start", "stop", "status"}
    for verb, unit_tok, nopager in calls:
        for u in resolve(unit_tok):
            if verb == "status":
                assert nopager, f"sc status {u} must pass --no-pager"
                expected.add(f"/usr/bin/systemctl status {u} --no-pager")
            else:
                assert not nopager
                expected.add(f"/usr/bin/systemctl {verb} {u}")
    jcalls = re.findall(r'"\$\{JOURNALCTL_CMD\[@\]\}" -u "\$(\w+)" --no-pager -n 100', code)
    assert jcalls
    for tok in jcalls:
        expected.add(f"/usr/bin/journalctl -u {consts[tok]} --no-pager -n 100")
    assert "/usr/bin/systemctl start sportlens-demo-backup.service" in expected  # pre-activate backup
    missing = expected - allowed
    assert not missing, f"deploy.sh uses forms with no exact sudoers line: {sorted(missing)}"
    # The sudo prefix itself must be the exact-path, non-interactive form.
    assert 'SYSTEMCTL="${SPORTLENS_SYSTEMCTL:-sudo -n /usr/bin/systemctl}"' in deploy
    assert 'JOURNALCTL="${SPORTLENS_JOURNALCTL:-sudo -n /usr/bin/journalctl}"' in deploy


# ---------------------------------------------------------------- (e) Caddy
def test_caddyfile_template():
    text = (ORACLE / "caddy" / "Caddyfile.template").read_text()
    assert all(w in text for w in ("ready", "docs", "redoc", "openapi"))
    assert "respond @blocked 404" in text
    live_text = live(text)
    assert "admin unix//run/caddy/admin.sock" in live_text and "admin off" not in live_text
    m = re.search(r"^\s*@blocked path_regexp blocked (\S+)$", live_text, re.M)
    assert m, "blocked matcher must be `path_regexp <name> <pattern>`"
    pattern = re.compile(m.group(1))
    for bad in ("/ready", "/ready/", "/docs", "/docs/", "/Docs/", "/redoc", "/openapi.json", "//ready",
                "/demo/x/operator", "/demo/x/operator/photos", "//demo/x/operator/photos",
                "/DEMO/x/operator/photos", urllib.parse.unquote("/demo/x/%6Fperator/photos")):
        assert pattern.search(bad), f"{bad} must be blocked"
    for good in ("/health", "/demo/tenants", "/demo/x/events", "/demo/x/photos/1/preview",
                 "/demo/x/operatorial", "/readyz", "/documents"):
        assert not pattern.search(good), f"{good} must stay reachable"
    assert "{$WEB_HOST}" in text and "{$API_HOST}" in text
    assert "127.0.0.1:3110" in text and "127.0.0.1:8110" in text
    assert re.search(r"max_size 4KB", text)
    assert "nosniff" in text and "X-Frame-Options DENY" in text
    live_lines = [ln for ln in text.splitlines() if not ln.strip().startswith("#")]
    assert not any("Strict-Transport-Security" in ln for ln in live_lines), "HSTS must stay commented out"
    assert not re.search(r"\b[a-z0-9-]+\.(com|org|net|io|co\.za|cloud|dev|app)\b", text), "real hostname in template"


def test_proxy_enable_is_gated():
    text = (ORACLE / "proxy-enable.sh").read_text()
    assert "/etc/sportlens/PUBLIC_RELEASE_APPROVED" in text
    assert text.index('[[ -f "$APPROVAL" ]]') < text.index("caddy validate --config")
    assert "proxy-enable" not in re.sub(r"(?m)^\s*#.*$", "", (ORACLE / "bootstrap.sh").read_text())


# ---------------------------------------------------------------- deploy.sh build policy
def test_deploy_build_policy():
    text = live((ORACLE / "deploy.sh").read_text())
    assert 'BASE="${SPORTLENS_BASE:-/srv/sportlens/app}"' in text
    assert "npm ci --ignore-scripts" in text
    assert "npm prune --omit=dev --ignore-scripts" in text
    assert not re.search(r"npm ci(?! --ignore-scripts)", text)
    for var in ("npm_config_userconfig", "npm_config_globalconfig", "npm_config_registry",
                "PIP_INDEX_URL", "PIP_CONFIG_FILE=/dev/null"):
        assert var in text, var
    assert 'NPM_REGISTRY="https://registry.npmjs.org/"' in text
    assert "package-lock.json has a resolved URL outside" in text
    assert 'sc start "$BACKUP_UNIT"' in text and "pre-activate backup failed" in text
    # the pre-activate backup happens BEFORE the current link is switched
    assert text.index("pre-activate backup failed") < text.index('switch_link "$BASE/current" "$rel"')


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


def test_proxy_enable_refuses_from_untrusted_dir_or_without_approval(tmp_path):
    """The trust check runs first. Wherever the checkout lives, the script must refuse to proceed
    (either 'refuses to run' for an untrusted path, or 'not approved' when the path is trusted)."""
    if Path("/etc/sportlens/PUBLIC_RELEASE_APPROVED").exists():
        pytest.skip("approval file exists on this machine")
    res = run([ORACLE / "proxy-enable.sh", "--web-host", "w.example.org", "--api-host", "a.example.org"], tmp_path)
    assert res.returncode != 0
    assert "refuses to run" in res.stderr or "not approved" in res.stderr


# ---------------------------------------------------------------- backup.sh behaviour
needs_sqlite = pytest.mark.skipif(shutil.which("sqlite3") is None, reason="sqlite3 CLI not installed")


@needs_sqlite
def test_backup_with_nothing_seeded_exits_zero(tmp_path):
    data, bk = tmp_path / "data", tmp_path / "backup"
    data.mkdir(); bk.mkdir()
    res = run([ORACLE / "backup.sh"], tmp_path, DEMO_DATA_DIR=str(data), SPORTLENS_BACKUP_DIR=str(bk))
    assert res.returncode == 0 and "nothing to back up yet" in res.stdout
    assert list(bk.iterdir()) == []


@needs_sqlite
def test_backup_still_fails_on_missing_unreadable_or_broken_data(tmp_path):
    bk = tmp_path / "backup"; bk.mkdir()
    res = run([ORACLE / "backup.sh"], tmp_path, DEMO_DATA_DIR=str(tmp_path / "nope"), SPORTLENS_BACKUP_DIR=str(bk))
    assert res.returncode != 0
    data = tmp_path / "data"; (data / "pro-sportlens").mkdir(parents=True)   # tenant dir, no demo.db
    res = run([ORACLE / "backup.sh"], tmp_path, DEMO_DATA_DIR=str(data), SPORTLENS_BACKUP_DIR=str(bk))
    assert res.returncode != 0 and "demo.db" in res.stderr


@needs_sqlite
def test_backup_modes_are_group_readable(tmp_path):
    data, bk = tmp_path / "data", tmp_path / "backup"
    (data / "t1" / "media").mkdir(parents=True); bk.mkdir()
    (data / "t1" / "media" / "a.jpg").write_bytes(b"x")
    con = sqlite3.connect(data / "t1" / "demo.db"); con.execute("create table x(a)"); con.commit(); con.close()
    old = os.umask(0o077)   # the harsh unit-less default must not leak into the backup
    try:
        res = run([ORACLE / "backup.sh"], tmp_path, DEMO_DATA_DIR=str(data), SPORTLENS_BACKUP_DIR=str(bk))
    finally:
        os.umask(old)
    assert res.returncode == 0, res.stderr
    (stamp,) = [d for d in bk.iterdir() if re.fullmatch(r"\d{8}T\d{6}Z", d.name)]
    assert stat.S_IMODE(stamp.stat().st_mode) == 0o750
    for p in stamp.rglob("*"):
        want = 0o750 if p.is_dir() else 0o640
        assert stat.S_IMODE(p.stat().st_mode) == want, p
    sums = (stamp / "SHA256SUMS").read_text()
    assert "t1/demo.db" in sums and "t1/media.tar" in sums


def test_backup_work_is_global_so_exit_trap_can_clean_up():
    text = live((ORACLE / "backup.sh").read_text())
    assert not re.search(r"\blocal\b[^\n]*\bwork\b", text), "work must not be local (EXIT trap cannot see it)"
    assert re.search(r"(?m)^work=\"\"", text)


def test_backup_failure_leaves_no_incomplete_dir(tmp_path):
    stub = tmp_path / "stubbin"; stub.mkdir()
    (stub / "sqlite3").write_text("#!/bin/sh\nexit 1\n"); (stub / "sqlite3").chmod(0o755)
    data, bk = tmp_path / "data", tmp_path / "backup"
    (data / "t1" / "media").mkdir(parents=True); bk.mkdir()
    (data / "t1" / "demo.db").write_bytes(b"not really a db")
    res = run([ORACLE / "backup.sh"], tmp_path, PATH=f"{stub}:{os.environ['PATH']}",
              DEMO_DATA_DIR=str(data), SPORTLENS_BACKUP_DIR=str(bk))
    assert res.returncode != 0
    assert list(bk.iterdir()) == [], [p.name for p in bk.iterdir()]


# ---------------------------------------------------------------- docs
DOCS = REPO / "docs" / "oracle-demo"


def test_doc_banners_and_runbook_content():
    manifest = (DOCS / "ORACLE_DEPLOYMENT_MANIFEST.md").read_text()
    assert manifest.startswith("> Naming superseded 2026-12-15")
    assert "DEPLOYMENT_RUNBOOK.md appendix" in manifest.split("\n", 3)[0]
    assert "HISTORICAL (2026-12-14, Python 3.11)" in (DOCS / "ARM64_DEPENDENCY_REVIEW.md").read_text()
    gate = (DOCS / "DEPENDENCY_SECURITY_GATE.md").read_text()
    assert "## Update 2026-12-15" in gate and "LOCKFILE_AUDIT.md" in gate
    runbook = (DOCS / "DEPLOYMENT_RUNBOOK.md").read_text()
    assert "<DEPLOY_PREP_SHA>" not in runbook
    assert "BACKEND_SHA=$(git -C /home/trusty/projects/photo-platform rev-parse feature/oracle-deployment-prep)" in runbook
    assert "FRONTEND_SHA=0fb14e4b6c2c196e8781e53dc74fab3001c6f099" in runbook
    for needle in ("Trust model", "Trustory-za/photo-platform-frontend", "Allow write access", "ARM64 execution is **unproven",
                   "//demo/x/operator/photos", "/demo/x/%6Fperator/photos", "/DEMO/x/operator/photos"):
        assert needle in runbook, needle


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
