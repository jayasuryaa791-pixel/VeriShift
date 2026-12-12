"""Deployment drift checks: docker-compose.yml, the image lock, the web image and the nginx config agree.

Static checks only (no Docker, no network). They fail when:
- a runner service in docker-compose.yml builds with other build arguments, another tag or another context than
  `sandbox/scripts/build_images.py` derives from `sandbox/images.lock.json` (the digest-pinned build), or a lock
  entry has no Compose service;
- the web image stops being built from the lockfile with digest-pinned bases, or its Node version no longer
  satisfies frontend/package.json "engines";
- the web service loses the properties layout B relies on (proxy profile, host networking, read-only mounts, no
  Docker socket), or the nginx config loses Basic Auth or the approved rate limits.

The sandbox files are only read here, never modified.
"""
from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "docker-compose.yml"
LOCK = ROOT / "sandbox" / "images.lock.json"
BUILD_IMAGES = ROOT / "sandbox" / "scripts" / "build_images.py"
WEB_DOCKERFILE = ROOT / "frontend" / "Dockerfile"
PACKAGE_JSON = ROOT / "frontend" / "package.json"
NGINX = ROOT / "deploy" / "nginx"
NGINX_CONF = NGINX / "conf"
NGINX_TEMPLATES = NGINX / "templates"

# Approved Stage 3 values (2026-12-12): requests per minute and burst, per client IP.
RATE_LIMITS = {"verishift_runs": (6, 2), "verishift_edit": (12, 4)}
DIGEST_REF = re.compile(r"^[a-z0-9./_-]+:[A-Za-z0-9._-]+@sha256:[0-9a-f]{64}$")


def _build_images():
    spec = importlib.util.spec_from_file_location("verishift_build_images", BUILD_IMAGES)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def compose() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def lock() -> dict:
    return json.loads(LOCK.read_text(encoding="utf-8"))


def _lock_entries(lock: dict) -> dict:
    return {k: v for k, v in lock.items() if isinstance(v, dict)}


def _build_args(cmd: list[str]) -> dict[str, str]:
    args = {}
    for flag, value in zip(cmd, cmd[1:]):
        if flag == "--build-arg":
            key, _, val = value.partition("=")
            args[key] = val
    return args


def _context(service: dict) -> Path:
    build = service["build"]
    ctx = build if isinstance(build, str) else build["context"]
    return (ROOT / ctx).resolve()


# --- runner images vs sandbox/images.lock.json --------------------------------------------------------------


def test_every_lock_entry_has_exactly_one_compose_service(compose, lock):
    for key, entry in _lock_entries(lock).items():
        matches = [name for name, svc in compose["services"].items() if svc.get("image") == entry["tag"]]
        assert len(matches) == 1, f"lock entry {key!r} ({entry['tag']}) has Compose services {matches}"


def test_compose_runner_builds_match_build_images_script(compose, lock):
    script = _build_images()
    for key, entry in _lock_entries(lock).items():
        assert entry.get("digest"), f"lock entry {key!r} has no digest; the build would not be reproducible"
        cmd = script.build_cmd(key, entry)
        (svc,) = [s for s in compose["services"].values() if s.get("image") == entry["tag"]]
        assert isinstance(svc["build"], dict), f"{entry['tag']}: Compose build has no args (floating base)"
        compose_args = {k: str(v) for k, v in (svc["build"].get("args") or {}).items()}
        assert compose_args == _build_args(cmd), f"{entry['tag']}: Compose build args differ from build_images.py"
        assert compose_args["BASE"] == script.base_ref(entry)
        assert "@sha256:" in compose_args["BASE"]
        assert cmd[cmd.index("-t") + 1] == svc["image"]
        assert _context(svc) == Path(cmd[-1]).resolve(), f"{entry['tag']}: build context differs"


def test_no_unlocked_sandbox_image_in_compose(compose, lock):
    sandbox = (ROOT / "sandbox").resolve()
    tags = {e["tag"] for e in _lock_entries(lock).values()}
    for name, svc in compose["services"].items():
        if "build" in svc and sandbox in _context(svc).parents:
            assert svc.get("image") in tags, f"service {name!r} builds a sandbox image not in images.lock.json"


# --- web image ----------------------------------------------------------------------------------------------


def test_web_dockerfile_bases_are_digest_pinned():
    froms = re.findall(r"^FROM\s+(\S+)", WEB_DOCKERFILE.read_text(encoding="utf-8"), flags=re.M)
    assert len(froms) >= 2, "expected a multi-stage build (Node build, nginx serve)"
    for ref in froms:
        assert DIGEST_REF.match(ref), f"base image is not pinned by digest: {ref}"
    assert froms[0].startswith("node:") and froms[-1].startswith("nginx:")


def test_web_dockerfile_builds_from_lockfile():
    text = WEB_DOCKERFILE.read_text(encoding="utf-8")
    assert re.search(r"^COPY\s+package\.json\s+package-lock\.json\s", text, flags=re.M)
    assert re.search(r"^RUN\s+npm ci\b", text, flags=re.M)
    assert not re.search(r"\bnpm (install|i)\b", text), "use `npm ci`, which refuses to change the lockfile"
    assert (ROOT / "frontend" / "package-lock.json").is_file()


def test_web_node_version_satisfies_engines():
    engines = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))["engines"]["node"]
    minimum = int(re.fullmatch(r">=\s*(\d+)(\.\d+)*", engines.strip()).group(1))
    node_ref = re.search(r"^FROM\s+node:(\d+)", WEB_DOCKERFILE.read_text(encoding="utf-8"), flags=re.M)
    assert int(node_ref.group(1)) >= minimum


# --- web service --------------------------------------------------------------------------------------------


def test_web_service_layout(compose):
    web = compose["services"]["web"]
    assert "proxy" in web.get("profiles", []), "web must stay behind a profile so plain `compose up` is unchanged"
    assert _context(web) == (ROOT / "frontend").resolve()
    assert web.get("network_mode") == "host", "nginx must reach the backend on the host's 127.0.0.1:8000"
    assert "ports" not in web, "ports are meaningless with host networking"
    assert web.get("read_only") is True
    assert "ALL" in web.get("cap_drop", [])
    assert "privileged" not in web


def test_web_mounts_are_read_only_and_exist(compose):
    for vol in compose["services"]["web"]["volumes"]:
        assert isinstance(vol, dict), "use the long volume syntax (short syntax creates missing host paths)"
        assert vol["type"] == "bind" and vol.get("read_only") is True, vol
        source = vol["source"]
        if source.startswith("./"):
            assert (ROOT / source).exists(), f"mount source missing from the repository: {source}"
        else:
            assert vol.get("bind", {}).get("create_host_path") is False, f"{source} must not be auto-created"


def test_docker_socket_never_mounted(compose):
    text = COMPOSE.read_text(encoding="utf-8")
    assert "docker.sock" not in text
    for name, svc in compose["services"].items():
        assert "2375" not in json.dumps(svc) and "2376" not in json.dumps(svc), f"{name}: Docker TCP port"


def test_web_template_modes_exist(compose):
    env = compose["services"]["web"]["environment"]
    template_dir = env["NGINX_ENVSUBST_TEMPLATE_DIR"]
    assert template_dir == "/etc/nginx/templates/${VERISHIFT_TLS_MODE:-tls}"
    assert env["NGINX_ENVSUBST_FILTER"] == "^VERISHIFT_"
    modes = sorted(p.name for p in NGINX_TEMPLATES.iterdir() if p.is_dir())
    assert modes == ["acme-bootstrap", "tls"]
    for mode in modes:
        assert (NGINX_TEMPLATES / mode / "verishift.conf.template").is_file()


# --- nginx configuration ------------------------------------------------------------------------------------


def _templates() -> dict[str, str]:
    return {p.parent.name: p.read_text(encoding="utf-8") for p in NGINX_TEMPLATES.glob("*/*.template")}


def test_template_variables_are_provided_by_compose(compose):
    provided = {k for k in compose["services"]["web"]["environment"] if k.startswith("VERISHIFT_")}
    for mode, text in _templates().items():
        used = set(re.findall(r"\$\{(\w+)\}", text))
        assert used <= provided, f"{mode} template uses variables Compose does not set: {used - provided}"


def test_plain_conf_files_have_no_envsubst_variables():
    # Files under deploy/nginx/conf are mounted as they are; a ${VAR} there would reach nginx unexpanded.
    for path in NGINX_CONF.glob("*.conf"):
        assert "${" not in path.read_text(encoding="utf-8"), path.name


def test_template_includes_exist():
    for mode, text in _templates().items():
        for inc in re.findall(r"include\s+/etc/nginx/verishift/(\S+);", text):
            assert (NGINX_CONF / inc).is_file(), f"{mode} template includes missing file {inc}"


def test_rate_limit_values():
    http = (NGINX_CONF / "http.conf").read_text(encoding="utf-8")
    tls = _templates()["tls"]
    for zone, (per_minute, burst) in RATE_LIMITS.items():
        assert re.search(rf"limit_req_zone\s+\S+\s+zone={zone}:\S+\s+rate={per_minute}r/m;", http), zone
        assert re.search(rf"limit_req\s+zone={zone}\s+burst={burst}\s+nodelay;", tls), zone
    assert '"~^POST /api/runs$"' in http
    assert '"~^POST /api/runs/[^/]+/verify$"' in http and '"~^PUT /api/runs/[^/]+/code$"' in http
    assert "limit_req_status 429;" in http


def test_https_server_requires_basic_auth_and_proxies_to_backend():
    tls = _templates()["tls"]
    assert "auth_basic off" not in tls
    assert re.search(r'^\s*auth_basic\s+"[^"]+";', tls, flags=re.M)
    assert "auth_basic_user_file /etc/nginx/auth/htpasswd;" in tls
    assert "server ${VERISHIFT_BACKEND_UPSTREAM};" in tls
    assert re.search(r"location\s+\^~\s+/\.well-known/acme-challenge/", (NGINX_CONF / "port80.conf").read_text())
    proxy = (NGINX_CONF / "proxy.conf").read_text(encoding="utf-8")
    assert 'proxy_set_header Authorization "";' in proxy
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in proxy


def test_no_allow_deny_next_to_return():
    # `return` runs before the access phase, so allow/deny in the same location would silently never apply.
    for path in [*NGINX_CONF.glob("*.conf"), *NGINX_TEMPLATES.glob("*/*.template")]:
        for block in re.findall(r"location[^{]*\{[^}]*\}", path.read_text(encoding="utf-8")):
            if re.search(r"^\s*return\s", block, flags=re.M):
                assert not re.search(r"^\s*(allow|deny)\s", block, flags=re.M), f"{path.name}: {block[:60]}"


def test_bootstrap_mode_serves_no_application():
    boot = _templates()["acme-bootstrap"]
    assert "listen 443" not in boot and "proxy_pass" not in boot and "proxy.conf" not in boot
