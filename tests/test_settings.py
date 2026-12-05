from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from veille.settings import Settings


def test_defaults_without_any_config() -> None:
    s = Settings()
    assert s.notify.channels == ["ntfy"]
    assert s.ntfy_topic is None
    assert s.db.prune_content_after_days == 90


def test_toml_and_env_are_combined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "config.toml").write_text(
        '[notify]\nchannels = ["console", "ntfy"]\nquiet_hours_start = 22\n', encoding="utf-8"
    )
    monkeypatch.setenv("NTFY_TOPIC", "mon-topic-secret")
    monkeypatch.setenv("NTFY_TOKEN", "tk_abc")
    s = Settings()
    assert s.notify.channels == ["console", "ntfy"]
    assert s.notify.quiet_hours_start == 22
    assert s.ntfy_topic == "mon-topic-secret"
    assert s.ntfy_token is not None and s.ntfy_token.get_secret_value() == "tk_abc"
    assert "tk_abc" not in repr(s)  # le secret n'apparaît pas dans les journaux


def test_env_overrides_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / ".env").write_text("NTFY_TOPIC=depuis-dotenv\nNTFY_TOKEN=\n", encoding="utf-8")
    assert Settings().ntfy_topic == "depuis-dotenv"
    assert Settings().ntfy_token is None  # valeur vide = non défini
    monkeypatch.setenv("NTFY_TOPIC", "depuis-env")
    assert Settings().ntfy_topic == "depuis-env"


def test_custom_config_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = tmp_path / "autre.toml"
    other.write_text("[db]\nprune_content_after_days = 30\n", encoding="utf-8")
    monkeypatch.setenv("VEILLE_CONFIG", str(other))
    assert Settings().db.prune_content_after_days == 30


def test_unknown_key_in_section_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[notify]\nchanels = ["ntfy"]\n', encoding="utf-8")
    with pytest.raises(ValidationError):
        Settings()


def test_unknown_channel_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "config.toml").write_text('[notify]\nchannels = ["pigeon"]\n', encoding="utf-8")
    with pytest.raises(ValidationError):
        Settings()


def test_repo_config_toml_is_valid(monkeypatch: pytest.MonkeyPatch) -> None:
    repo_config = Path(__file__).resolve().parents[1] / "config.toml"
    monkeypatch.setenv("VEILLE_CONFIG", str(repo_config))
    Settings()
