import json
import pytest
from freefall.cli import main
from freefall.tasks import TaskStore


@pytest.fixture
def history(tmp_path):
    config = tmp_path / "user.toml"
    config.write_text(f'data_dir = "{tmp_path.as_posix()}"\n')
    return ["history", "--config", str(config)]


def test_notes_match_without_exposing_note_or_changing_store(tmp_path, history, capsys):
    db = tmp_path / "tasks.sqlite"
    store = TaskStore(db)
    try:
        first = store.add("Review")
        store.note("Straße 100% PRIVATE", first.id)
        store.note("Straße 100% again", first.id)
        store.done(first.id)
        store.add("STRASSE 1000")
    finally:
        store.close()
    before = db.read_bytes()
    assert main([*history, "STRASSE 100%", "--json"]) == 0
    output = capsys.readouterr().out
    assert "PRIVATE" not in output
    assert json.loads(output) == [{"id": first.id, "title": "Review", "status": "done"}]
    assert main([*history, "strasse", "--limit", "1"]) == 0
    text = capsys.readouterr().out
    assert "STRASSE 1000" in text and "Review" not in text
    assert main([*history, "--status", "done", "--json"]) == 0
    assert [t["id"] for t in json.loads(capsys.readouterr().out)] == [first.id]
    assert db.read_bytes() == before


def test_history_does_not_initialize_or_repair_database(tmp_path, history, capsys):
    db = tmp_path / "tasks.sqlite"
    assert main([*history, "--json"]) == 0
    assert json.loads(capsys.readouterr().out) == []
    assert not db.exists()
    db.write_bytes(b"broken")
    assert main(history) == 1
    assert db.read_bytes() == b"broken"
    assert "history" in capsys.readouterr().err


@pytest.mark.parametrize("limit", ["0", "-1", "101"])
def test_reject_unbounded_history(history, limit):
    with pytest.raises(SystemExit) as exc:
        main([*history, "--limit", limit])
    assert exc.value.code == 2
