from __future__ import annotations

from pathlib import Path

from src.main import (
    DEFAULT_CONFIG, SOURCE_TYPES, build_sources, load_config,
)
from src.schedule import load_schedule


def test_default_config_has_valid_editable_settings():
    cfg = load_config(DEFAULT_CONFIG)

    assert 0 <= int(cfg["run"]["threshold"]) <= 10
    assert 0 <= int(cfg["run"]["exploration_floor"]) < int(cfg["run"]["threshold"])
    assert int(cfg["run"]["exploration_cap"]) >= 0
    assert int(cfg["run"]["job_cap"]) >= 0
    assert int(cfg["feedback"]["rescore_weekly_cap"]) >= 0
    assert int(cfg["linkedin_hydration"]["max_jobs"]) >= 0
    assert int(cfg["impact_hydration"]["max_jobs"]) >= 0
    assert cfg["scoring"]["screen_model"]
    assert cfg["scoring"]["final_model"]
    assert cfg["scoring"]["screen_model"] == "gpt-6-luna"
    assert cfg["scoring"]["final_model"] == "gpt-6.2-sol"
    assert cfg["scoring"]["command"] == "codex"
    assert "provider" not in cfg["scoring"]

    # Exact values remain Telegram-configurable; verify only that they parse.
    assert load_schedule(DEFAULT_CONFIG).timezone
    assert (Path.cwd() / "feedback" / "agent-guidance.md").exists()
    registered = {name for name, _source_type, _uses_scope in SOURCE_TYPES}
    enabled = {
        name for name, source in cfg["sources"].items()
        if source.get("enabled")
    }
    assert enabled <= registered
    assert build_sources(cfg)

