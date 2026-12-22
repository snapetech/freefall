import json

import pytest

from freefall import catalog
from freefall.cli import main


@pytest.fixture
def configure(tmp_path, monkeypatch):
    monkeypatch.setattr(catalog, "fetch", lambda *_: pytest.fail("offline mode cannot fetch"))
    monkeypatch.setattr(catalog, "tested_ids", lambda *_: {"tested", "small", "unknown"})
    conf = tmp_path / "profile.toml"
    conf.write_text(f'data_dir = "{tmp_path.as_posix()}"\n')
    return ["models", "--config", str(conf), "--provider", "openrouter", "--offline"]


def test_shortlist_without_network(configure, tmp_path, capsys):
    catalog._write_cache(
        tmp_path / "catalog/openrouter.json",
        1,
        [
            catalog.Model(name, name, True, name != "missing-tools", context)
            for name, context in [
                ("tested", 32000),
                ("small", 512),
                ("unknown", 0),
                ("unmeasured", 64000),
                ("missing-tools", 64000),
            ]
        ],
    )
    args = configure + ["--vision", "--tools", "--min-context", "32000"]
    assert main([*args, "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert [m["id"] for m in result["models"]] == ["tested", "unmeasured"]
    assert "offline" in result["source"]
    assert main([*args, "--tested"]) == 0
    text = capsys.readouterr().out
    assert "32000" in text and "openrouter:tested" in text and "unmeasured" not in text


@pytest.mark.parametrize("content", [None, "invalid", '{"models":[],"fetched_at":1e300}'])
def test_offline_requires_usable_cache(configure, tmp_path, capsys, content):
    if content:
        path = tmp_path / "catalog/openrouter.json"
        path.parent.mkdir()
        path.write_text(content)
    assert main(configure) == 1
    assert "cache" in capsys.readouterr().err


@pytest.mark.parametrize("flags", [["--refresh"], ["--min-context", "-1"]])
def test_invalid_options(configure, flags):
    with pytest.raises(SystemExit) as exc:
        main([*configure, *flags])
    assert exc.value.code == 2
