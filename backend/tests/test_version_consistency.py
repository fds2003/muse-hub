"""Keep VERSION, app metadata, locks, deploy templates and release flow aligned."""

import json
import re
from pathlib import Path

from app.core.config import settings

ROOT = Path(__file__).resolve().parents[2]


def _version() -> str:
    return (ROOT / "VERSION").read_text(encoding="utf-8").strip()


def _version_tuple(value: str) -> tuple[int, ...]:
    return tuple(int(part) for part in value.split("."))


def _deploy_tags() -> tuple[str, str]:
    compose = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    compose_match = re.search(r"muse-hub:\$\{MUSE_HUB_TAG:-([0-9]+\.[0-9]+\.[0-9]+)\}", compose)
    env_match = re.search(r"^MUSE_HUB_TAG=([0-9]+\.[0-9]+\.[0-9]+)\s*$", env_example, re.MULTILINE)
    assert compose_match, "docker-compose default image tag missing"
    assert env_match, "deploy/.env.example MUSE_HUB_TAG missing"
    return compose_match.group(1), env_match.group(1)


def test_version_file_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", _version())


def test_backend_frontend_and_env_example_match_version_file():
    version = _version()
    assert settings.app_version == version
    package = json.loads((ROOT / "frontend" / "package.json").read_text(encoding="utf-8"))
    assert package["version"] == version
    env_example = (ROOT / "backend" / ".env.example").read_text(encoding="utf-8")
    assert f"APP_VERSION={version}" in env_example


def test_frontend_lockfile_root_versions_match_version_file():
    version = _version()
    lock = json.loads((ROOT / "frontend" / "package-lock.json").read_text(encoding="utf-8"))
    assert lock["version"] == version
    assert lock["packages"][""]["version"] == version


def test_changelog_has_current_version_entry():
    changelog = (ROOT / "CHANGELOG.md").read_text(encoding="utf-8")
    assert f"## {_version()}" in changelog


def test_deploy_templates_keep_a_known_stable_tag():
    compose_tag, env_tag = _deploy_tags()
    assert compose_tag == env_tag
    assert _version_tuple(compose_tag) <= _version_tuple(_version())
    compose = (ROOT / "deploy" / "docker-compose.yml").read_text(encoding="utf-8")
    env_example = (ROOT / "deploy" / ".env.example").read_text(encoding="utf-8")
    assert "verified" in compose.lower() and "VERSION" in compose
    assert "verified" in env_example.lower() and "VERSION" in env_example


def test_docker_publish_promotes_the_verified_digest():
    workflow = (ROOT / ".github" / "workflows" / "docker-publish.yml").read_text(encoding="utf-8")
    assert "push-by-digest=true" in workflow
    assert "needs.build.outputs.digest" in workflow
    assert "docker buildx imagetools create" in workflow
    assert "needs.verify.result" in workflow or "needs: [build, verify]" in workflow or "needs: [build verify]" in workflow
    assert workflow.index("verify:") < workflow.index("publish:")
    publish = workflow.split("\n  publish:", 1)[1]
    assert "build-push-action" not in publish
    assert "v$(cat VERSION)" in workflow
    assert "deploy/verify_image.py" in workflow
    assert "tools/browser_smoke.py" in workflow
