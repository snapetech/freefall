import io
import json
import sys

import pytest

from freefall import config
from freefall.cli import main


def test_optional_default_config_files_may_be_absent(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    assert isinstance(config.load_config(), config.Config)


@pytest.mark.parametrize("kind", ["missing", "directory", "malformed"])
def test_doctor_reports_explicit_config_errors_before_checking_permissions(kind, tmp_path, monkeypatch, capsys):
    path = tmp_path / "freefall.toml"
    if kind == "directory":
        path.mkdir()
    elif kind == "malformed":
        path.write_text("provider = [", encoding="utf-8")

    def unexpected_permission_check():
        pytest.fail("an invalid explicit config must stop before permission checks")

    monkeypatch.setattr("freefall.cli._perm_checks", unexpected_permission_check)
    assert main(["doctor", "--config", str(path)]) == 2
    captured = capsys.readouterr()
    assert str(path) in captured.err
    assert "config" in captured.err.lower()
    assert captured.out == ""


def test_explicit_config_expands_home(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))  # Path.home() on Windows reads USERPROFILE
    monkeypatch.delenv("FREEFALL_MAX_TURNS", raising=False)
    (tmp_path / "freefall-test.toml").write_text("max_turns = 29\n", encoding="utf-8")
    assert config.load_config("~/freefall-test.toml").max_turns == 29


@pytest.mark.parametrize(
    ("env_name", "bad_value", "expected"),
    [
        ("FREEFALL_FPS", "four", "must be a number"),
        ("FREEFALL_FPS", "", "must be a number"),
        ("FREEFALL_FPS", "nan", "must be a finite number"),
        ("FREEFALL_FPS", "inf", "must be a finite number"),
        ("FREEFALL_MAX_TURNS", "abc", "must be an integer"),
        ("FREEFALL_MAX_TURNS", "", "must be an integer"),
        ("FREEFALL_MAX_TURNS", "3.5", "must be an integer"),
        ("FREEFALL_POINTER_MAX_PRESSES", "notanint", "must be an integer"),
        ("FREEFALL_POINTER_MAX_SECONDS", "soon", "must be a number"),
    ],
)
def test_invalid_numeric_env_raises_config_error(env_name, bad_value, expected, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv(env_name, bad_value)
    with pytest.raises(config.ConfigError, match=f"{env_name} {expected}"):
        config.load_config()


@pytest.mark.parametrize("argv", [["doctor"], ["run", "--dry-run", "--text", "hi"], ["serve"]])
def test_cli_exits_2_on_invalid_numeric_env(argv, monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("FREEFALL_FPS", "four")
    assert main(argv) == 2
    captured = capsys.readouterr()
    assert "error: FREEFALL_FPS must be a number" in captured.err
    assert captured.out == ""


def test_valid_numeric_env_overrides_load(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("FREEFALL_FPS", "4.5")
    monkeypatch.setenv("FREEFALL_MAX_TURNS", "12")
    cfg = config.load_config()
    assert cfg.fps == 4.5
    assert cfg.max_turns == 12


@pytest.mark.parametrize("bad_value", ["ture", "enabled", "2", "y"])
@pytest.mark.parametrize("env_name", ["FREEFALL_DRY_RUN", "FREEFALL_CONFIRMATIONS", "FREEFALL_DEXTER_ALLOW_CLEARTEXT"])
def test_unrecognised_bool_env_raises_instead_of_reading_false(env_name, bad_value, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv(env_name, bad_value)
    with pytest.raises(config.ConfigError, match=f"{env_name} must be one of"):
        config.load_config()


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1", True), ("TRUE", True), (" yes ", True), ("on\n", True), ("0", False), (" False", False), ("off", False)],
)
def test_bool_env_ignores_case_and_surrounding_space(raw, expected, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("FREEFALL_DRY_RUN", raw)
    monkeypatch.setenv("FREEFALL_CONFIRMATIONS", raw)
    cfg = config.load_config()
    assert cfg.dry_run is expected
    assert cfg.confirmations is expected


def test_cli_exits_2_on_unrecognised_bool_env(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("FREEFALL_DRY_RUN", "ture")
    assert main(["run", "--text", "hi"]) == 2
    captured = capsys.readouterr()
    assert "error: FREEFALL_DRY_RUN must be one of" in captured.err


@pytest.mark.parametrize(
    ("env", "value"),
    [
        ("FREEFALL_MAX_TURNS", "abc"),
        ("FREEFALL_FPS", "fast"),
        ("FREEFALL_DISPLAY", "main"),
    ],
)
def test_invalid_env_var_raises_config_error(env, value, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv(env, value)
    with pytest.raises(config.ConfigError, match=env):
        config.load_config()


def test_cli_reports_invalid_env_var_cleanly(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("FREEFALL_MAX_TURNS", "abc")

    assert main(["doctor"]) == 2
    captured = capsys.readouterr()
    assert "FREEFALL_MAX_TURNS" in captured.err
    assert captured.out == ""

    assert main(["notes", "--json"]) == 2
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert "FREEFALL_MAX_TURNS" in payload["error"]


@pytest.mark.parametrize(
    ("encoding", "expected"),
    [
        ("cp1252", r"\u4f60\u597d.toml"),
        ("utf-8", "你好.toml"),
    ],
)
def test_cli_handles_unencodable_config_error_on_stderr(monkeypatch, tmp_path, encoding, expected):
    raw = io.BytesIO()
    stderr = io.TextIOWrapper(raw, encoding=encoding, errors="strict")
    monkeypatch.setattr(sys, "stderr", stderr)

    missing = tmp_path / "你好.toml"
    assert main(["doctor", "--config", str(missing)]) == 2

    stderr.flush()
    text = raw.getvalue().decode(encoding)
    assert text.startswith("error: ")
    assert expected in text
