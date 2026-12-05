"""Offline demo state loader reports invalid local state without a traceback."""

import importlib.util
from pathlib import Path

import pytest

SCENARIO = Path(__file__).resolve().parents[2] / "examples" / "demo" / "scenario.py"


def _load_scenario():
    spec = importlib.util.spec_from_file_location("demo_scenario", SCENARIO)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_load_reports_truncated_state_with_billing_rerun_hint(tmp_path, monkeypatch) -> None:
    scenario = _load_scenario()
    state_file = tmp_path / ".scenario.json"
    state_file.write_text('{"current": {"content": "Subscription plan: Gro', encoding="utf-8")
    monkeypatch.setattr(scenario, "STATE", state_file)

    with pytest.raises(SystemExit, match="billing_says_growth.py"):
        scenario.load()
