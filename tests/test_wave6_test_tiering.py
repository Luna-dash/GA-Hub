"""Wave 6.1 verification: L0-L3 test tiering, strict external gates, and Windows short basetemp."""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from server import _paths, constants

_CONFTEST_SPEC = importlib.util.spec_from_file_location(
    "ga_hub_root_conftest", Path(__file__).resolve().with_name("conftest.py")
)
assert _CONFTEST_SPEC is not None and _CONFTEST_SPEC.loader is not None
hub_conftest = importlib.util.module_from_spec(_CONFTEST_SPEC)
_CONFTEST_SPEC.loader.exec_module(hub_conftest)


class _FakeItem:
    def __init__(self, name: str, marker_names: tuple[str, ...] = ()) -> None:
        self.name = name
        self._marker_names = set(marker_names)
        self.added_markers: list[pytest.MarkDecorator] = []

    def get_closest_marker(self, name: str):
        if name in self._marker_names:
            return SimpleNamespace(name=name)
        return None

    def add_marker(self, marker: pytest.MarkDecorator) -> None:
        self.added_markers.append(marker)


def _fake_config(*, strict_flag: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        getoption=lambda opt, default=False: strict_flag if opt == "--strict-external" else default,
    )


def test_default_mode_auto_skips_missing_l2_and_l3_dependencies(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(constants.ENV_STRICT_TEST_DEPS, raising=False)
    monkeypatch.setattr(_paths, "GA_ROOT", None)
    monkeypatch.setattr(_paths, "ADMIN_ROOT", tmp_path)

    l1_item = _FakeItem("test_pure_hub")
    l2_item = _FakeItem("test_ga_bridge", ("requires_ga",))
    l3_item = _FakeItem("test_spa_bundle", ("requires_webui_dist",))

    hub_conftest.pytest_collection_modifyitems(_fake_config(strict_flag=False), [l1_item, l2_item, l3_item])

    assert l1_item.added_markers == []
    assert len(l2_item.added_markers) == 1
    assert "L2 test requires configured GA_ROOT" in l2_item.added_markers[0].kwargs["reason"]
    assert len(l3_item.added_markers) == 1
    assert "L3 test requires built frontend assets" in l3_item.added_markers[0].kwargs["reason"]


@pytest.mark.parametrize("via_env", [False, True])
def test_strict_external_fails_fast_when_l2_or_l3_dependencies_missing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, via_env: bool
) -> None:
    if via_env:
        monkeypatch.setenv(constants.ENV_STRICT_TEST_DEPS, "1")
        cfg = _fake_config(strict_flag=False)
    else:
        monkeypatch.delenv(constants.ENV_STRICT_TEST_DEPS, raising=False)
        cfg = _fake_config(strict_flag=True)

    monkeypatch.setattr(_paths, "GA_ROOT", None)
    monkeypatch.setattr(_paths, "ADMIN_ROOT", tmp_path)

    l2_item = _FakeItem("test_ga_bridge", ("requires_ga",))
    l3_item = _FakeItem("test_spa_bundle", ("requires_webui_dist",))

    with pytest.raises(pytest.UsageError, match="Strict external test dependency gate failed") as exc_info:
        hub_conftest.pytest_collection_modifyitems(cfg, [l2_item, l3_item])

    msg = str(exc_info.value)
    assert "requires_ga" in msg
    assert "requires_webui_dist" in msg


def test_strict_external_passes_when_all_marked_dependencies_exist(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(constants.ENV_STRICT_TEST_DEPS, "true")
    fake_ga = tmp_path / "GA"
    fake_ga.mkdir()
    dist_index = tmp_path / "webui" / "dist" / "index.html"
    dist_index.parent.mkdir(parents=True)
    dist_index.write_text("<!doctype html>", encoding="utf-8")

    monkeypatch.setattr(_paths, "GA_ROOT", fake_ga)
    monkeypatch.setattr(_paths, "ADMIN_ROOT", tmp_path)

    l2_item = _FakeItem("test_ga_bridge", ("requires_ga",))
    l3_item = _FakeItem("test_spa_bundle", ("requires_webui_dist",))

    hub_conftest.pytest_collection_modifyitems(_fake_config(strict_flag=True), [l2_item, l3_item])

    assert l2_item.added_markers == []
    assert l3_item.added_markers == []


def test_windows_tmp_path_stays_well_below_max_path_for_nested_agy_vault(tmp_path: Path) -> None:
    nested_vault_file = (
        tmp_path
        / "agy_runtime"
        / "profiles"
        / "default"
        / "user_data"
        / ".gemini"
        / "antigravity"
        / "brain"
        / "c_2c00117c9a6d9478_session"
        / "implementation_plan.md.resolved.0"
    )
    nested_vault_file.parent.mkdir(parents=True, exist_ok=True)
    nested_vault_file.write_text("ok", encoding="utf-8")
    assert nested_vault_file.read_text(encoding="utf-8") == "ok"
    if os.name == "nt":
        assert len(str(nested_vault_file)) < 245, f"tmp_path too deep on Windows: {nested_vault_file}"
