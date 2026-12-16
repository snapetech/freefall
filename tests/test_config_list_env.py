"""Comma-separated list env vars must not keep whitespace around commas.

FREEFALL_EXCLUDE_BUNDLE_IDS is matched exactly against bundle ids, so a leading
space from "com.apple.keychainaccess, com.1password.1password" would silently
fail to hide the second app. Whitespace-only entries must be dropped too.
"""

from freefall import config


def test_list_env_strips_whitespace_and_drops_blanks(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv(
        "FREEFALL_EXCLUDE_BUNDLE_IDS",
        "com.apple.keychainaccess, com.1password.1password, ,  com.apple.Safari  ",
    )
    cfg = config.load_config()
    assert cfg.exclude_bundle_ids == [
        "com.apple.keychainaccess",
        "com.1password.1password",
        "com.apple.Safari",
    ]


def test_list_env_keeps_a_plain_list(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "absent.toml"])
    monkeypatch.setenv("FREEFALL_EXCLUDE_BUNDLE_IDS", "com.apple.Safari,com.1password.1password")
    cfg = config.load_config()
    assert cfg.exclude_bundle_ids == ["com.apple.Safari", "com.1password.1password"]
