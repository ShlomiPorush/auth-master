from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
COMPOSE = REPO / "docker-compose.yml"
INHERITED = {
    "PATH", "PATHEXT", "HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA",
    "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMW6432", "SYSTEMROOT", "SYSTEMDRIVE",
    "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME",
    "DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY",
}
VERSION = "9.8.7"
DOMAIN = "auth.example.invalid"


def _docker_env() -> dict[str, str]:
    return {name: value for name, value in os.environ.items() if name.upper() in INHERITED}


@pytest.fixture(scope="module")
def resolved(tmp_path_factory: pytest.TempPathFactory) -> dict:
    try:
        ok = shutil.which("docker") is not None and subprocess.run(
            ["docker", "compose", "version"], env=_docker_env(), capture_output=True, text=True, timeout=60
        ).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    if not ok:
        if os.environ.get("CI"):
            pytest.fail("docker compose is not available; CI must run this test")
        pytest.skip("needs the Docker CLI with the compose plugin")
    project = tmp_path_factory.mktemp("compose")
    shutil.copy(COMPOSE, project / "docker-compose.yml")
    password = secrets.token_hex(32)
    session_secret = secrets.token_hex(32)
    (project / ".env").write_text(
        f"VERSION={VERSION}\nDOMAIN={DOMAIN}\nREDIS_PASSWORD={password}\nSESSION_SECRET={session_secret}\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        ["docker", "compose", "config", "--format", "json"],
        cwd=project, env=_docker_env(), capture_output=True, text=True, timeout=120,
    )
    if result.returncode != 0:
        stderr = result.stderr.replace(password, "<redacted>").replace(session_secret, "<redacted>")
        pytest.fail(f"docker compose config failed: {stderr}", pytrace=False)
    config = json.loads(result.stdout)
    config["test_values"] = {"REDIS_PASSWORD": password, "SESSION_SECRET": session_secret}
    return config


def labels(service: dict) -> dict[str, str]:
    raw = service.get("labels", {})
    return dict(raw) if isinstance(raw, dict) else dict(item.split("=", 1) for item in raw)


def test_the_project_is_named_after_its_key(resolved):
    assert resolved["name"] == "auth-master"


def test_the_service_runs_the_release_that_version_names(resolved):
    assert resolved["services"]["auth-service"]["image"] == f"ghcr.io/shlomiporush/auth-master:{VERSION}"


def test_the_service_can_run_twice_during_a_rollout(resolved):
    service = resolved["services"]["auth-service"]
    for key in ("ports", "container_name", "build", "pull_policy", "network_mode"):
        assert key not in service, key
    assert service.get("deploy", {}).get("replicas", 1) == 1


def test_the_image_health_check_and_drain_apply(resolved):
    service = resolved["services"]["auth-service"]
    assert "healthcheck" not in service
    assert service["stop_grace_period"] == "30s"


def test_traefik_routes_the_domain(resolved):
    service = resolved["services"]["auth-service"]
    assert labels(service) == {
        "traefik.enable": "true",
        "traefik.docker.network": "traefik",
        "traefik.http.services.auth-master.loadbalancer.server.port": "8080",
        "traefik.http.routers.auth-master.entrypoints": "https",
        "traefik.http.routers.auth-master.rule": f"Host(`{DOMAIN}`)",
        "traefik.http.routers.auth-master.tls": "true",
        "traefik.http.routers.auth-master.service": "auth-master",
        "traefik.http.routers.auth-master.middlewares": "default@file",
    }
    assert set(service["networks"]) == {"internal", "traefik"}
    assert resolved["networks"]["traefik"]["external"] is True


def test_the_service_reads_env_and_gets_the_bundled_redis_url(resolved):
    values = resolved["test_values"]
    environment = resolved["services"]["auth-service"]["environment"]
    assert environment["REDIS_DEFAULT_URL"] == f"redis://:{values['REDIS_PASSWORD']}@redis:6379"
    assert environment["SESSION_SECRET"] == values["SESSION_SECRET"]


def test_redis_needs_its_password_and_drops_root_through_its_entrypoint(resolved):
    redis = resolved["services"]["redis"]
    assert "healthcheck" in redis
    assert redis["environment"]["REDIS_PASSWORD"] == resolved["test_values"]["REDIS_PASSWORD"]
    script = redis["command"][-1]
    assert '[ -n "$$REDIS_PASSWORD" ] ||' in script
    assert 'exec docker-entrypoint.sh redis-server --requirepass "$$REDIS_PASSWORD"' in script


def test_interpolation_is_limited_to_bare_deployment_values_and_secrets():
    text = COMPOSE.read_text(encoding="utf-8")
    assert set(re.findall(r"(?<!\$)\$\{([^}]*)\}", text)) == {"VERSION", "DOMAIN", "REDIS_PASSWORD"}
    assert re.findall(r"(?<!\$)\$[A-Za-z_]", text) == []
