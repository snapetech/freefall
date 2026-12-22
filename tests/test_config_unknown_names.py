"""A name in a config file that is not a setting is said, not skipped in
silence (public #2760: `planner = "lmstudio:..."` left the default model on)."""

import pytest

from freefall import config
from freefall.config import Config, load_config


@pytest.fixture(autouse=True)
def _no_provider(monkeypatch):
    monkeypatch.delenv("FREEFALL_PROVIDER", raising=False)


def _load(tmp_path, text):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path)


@pytest.mark.parametrize(
    "text",
    [
        'planner = "lmstudio:some-model"\n',
        'model = "lmstudio:some-model"\n',
        'provder = "lmstudio:some-model"\n',
        '[brain]\nurl = "ws://127.0.0.1:8765"\nprovider = "lmstudio:some-model"\n',
    ],
)
def test_a_wrong_name_for_the_model_names_the_right_one(tmp_path, capsys, text):
    cfg = _load(tmp_path, text)
    err = capsys.readouterr().err
    assert cfg.provider == Config().provider  # as before: said, not guessed
    assert "config.toml" in err and "not a Freefall setting" in err
    assert 'provider = "vendor:model"' in err and "above any [section]" in err
    assert err.count("\n") == 1


def test_a_near_miss_names_the_setting(tmp_path, capsys):
    _load(tmp_path, "max_turn = 9\n")
    assert "Did you mean max_turns?" in capsys.readouterr().err


def test_a_value_is_never_printed(tmp_path, capsys):
    _load(tmp_path, 'my_words = "made-up-value"\n[more_words]\na = "made-up-value"\n')
    err = capsys.readouterr().err
    assert "my_words" in err and "more_words" in err and "made-up-value" not in err


def test_real_settings_say_nothing(tmp_path, capsys):
    cfg = _load(
        tmp_path,
        'provider = "lmstudio:some-model"\nmax-turns = 9\n[keys]\nopenai = "MY_KEY"\n'
        '[base_urls]\nlmstudio = "http://127.0.0.1:1234/v1"\n[ollama]\nthink = true\n',
    )
    assert cfg.provider == "lmstudio:some-model" and cfg.max_turns == 9
    assert capsys.readouterr().err == ""


def test_a_working_folder_file_cannot_flood_or_steer_the_terminal(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    names = ['"\\u001b[2Jx\\ny"', *(f"zz{i}" for i in range(40))]
    (tmp_path / "freefall.toml").write_text("".join(f"{n} = 1\n" for n in names), encoding="utf-8")
    load_config()
    err = capsys.readouterr().err
    assert "\x1b" not in err and err.count("\n") == 6 and "36 more names" in err


def test_a_working_folder_file_points_to_the_file_that_may_choose_the_model(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    (tmp_path / "freefall.toml").write_text('planner = "lmstudio:some-model"\n', encoding="utf-8")
    load_config()
    assert "at the top of ~/.config/freefall/config.toml" in capsys.readouterr().err
    # Named with --config it is trusted, and the only file read.
    for name in ("freefall.toml", "./freefall.toml"):
        load_config(name)
        assert "at the top of the file" in capsys.readouterr().err


def test_a_near_miss_in_a_working_folder_file_says_where_it_can_be_set(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(config, "CONFIG_PATHS", [config.CWD_CONFIG])
    (tmp_path / "freefall.toml").write_text("confirmation = true\nmax_turn = 9\n", encoding="utf-8")
    load_config()
    safety, turns = capsys.readouterr().err.splitlines()
    assert "Did you mean confirmations? Set it in ~/.config/freefall/config.toml." in safety
    assert turns.endswith("Did you mean max_turns?")
    load_config("freefall.toml")
    assert "Set it in" not in capsys.readouterr().err
