"""Static checks on the Compose file, which CI otherwise only checks with Docker."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[3]


class _StrictLoader(yaml.SafeLoader):
    """A YAML loader that refuses duplicate keys (PyYAML silently keeps the last)."""


def _no_duplicates(loader: _StrictLoader, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
    seen: set[Any] = set()
    for key_node, _ in node.value:
        key = key_node.value  # raw scalar text, so merge keys ("<<") count too
        if key in seen:
            raise AssertionError(f"duplicate key {key!r} at line {key_node.start_mark.line + 1}")
        seen.add(key)
    return loader.construct_mapping(node, deep=deep)


_StrictLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicates)


def _compose() -> dict[str, Any]:
    text = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    return yaml.load(text, Loader=_StrictLoader)  # noqa: S506 - SafeLoader subclass


def test_compose_has_no_duplicate_keys_and_every_service() -> None:
    services = _compose()["services"]
    assert {"timescaledb", "redis", "bifrost-gateway", "gateway-edge-guard", "migrate", "control-plane"} <= set(
        services
    )
    assert {"worker", "web-ui"} <= set(services)


def test_worker_and_web_ui_are_separate_containers() -> None:
    services = _compose()["services"]
    assert services["worker"]["command"] == ["python", "-m", "app.worker"]
    assert "build" not in services["worker"]
    assert services["web-ui"]["build"]["context"] == "./apps/web"
    assert services["web-ui"]["container_name"] == "llm-finops-web"


def test_every_component_carries_the_same_version() -> None:
    """One product version: PEP 440 for Python packages, SemVer for npm and Helm."""
    import json
    import re
    import tomllib

    def pep440(semver: str) -> str:
        return re.sub(r"-dev\.(\d+)$", r".dev\1", semver)

    python = {
        p: tomllib.loads((ROOT / p).read_text(encoding="utf-8"))["project"]["version"]
        for p in (
            "services/control-plane/pyproject.toml",
            "services/gateway/pyproject.toml",
            "sdks/python/pyproject.toml",
        )
    }
    edge = re.search(r'^VERSION = "([^"]+)"', (ROOT / "services/gateway/edge_plugin/main.py").read_text("utf-8"), re.M)
    web = json.loads((ROOT / "apps/web/package.json").read_text(encoding="utf-8"))["version"]
    chart = yaml.safe_load((ROOT / "deploy/helm/llm-finops/Chart.yaml").read_text(encoding="utf-8"))
    assert edge is not None
    versions = {*python.values(), edge.group(1), pep440(web), pep440(chart["version"]), pep440(chart["appVersion"])}
    assert len(versions) == 1, versions
