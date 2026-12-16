import json

import pytest

from brain_host import as_brain_host
from scripts import bench_clients as bench


@pytest.mark.parametrize("host", bench.PLATFORMS)
def test_shared_plans_on_each_host(monkeypatch, host):
    as_brain_host(monkeypatch, host)
    r = bench.compare([])
    assert r["planning"] == {"passed": 72}
    assert len({t["id"] for t in r["trials"]}) == 72
    assert r["layers"]["native"]["observations"] == {"not_run": 72}
    assert r["layers"]["native"]["comparable_triples"] == 0


@pytest.mark.parametrize("platform", bench.PLATFORMS)
def test_find_aliases(platform):
    mapping = bench.LAYOUTS["secondary"]
    for key in ("cmd", "ctrl", "control"):
        valid = (key == "cmd") == (platform == "macos")
        assert (bench.check("find", platform, mapping, [f"press {key}+f"]) == "passed") == valid


@pytest.mark.parametrize(
    "intent,line,reason",
    [
        ("double", "click 200 150", "wrong_button"),
        ("right", "click 200 150", "wrong_button"),
        ("single", "click 201 150", "wrong_position"),
        ("drag", "drag 200 150 690 481", "wrong_position"),
        ("scroll", "scroll 200 150 0 -40", "wrong_scroll"),
        ("readback", "inspect 100 100 79 60", "wrong_region"),
    ],
)
def test_semantic_change_is_detected(intent, line, reason):
    assert bench.check(intent, "macos", bench.LAYOUTS["main"], [line]) == reason


def test_negative_origin_and_fractional_scale():
    m = bench.LAYOUTS["secondary"]
    assert m.to_global(0, 0) == (-1199.2, -119.2)
    assert m.to_shot(*m.to_global(799, 599)) == (799, 599)
    assert m.to_shot(*bench.LAYOUTS["main"].to_global(200, 150)) is None


def observation(platform, layer="native", **kw):
    return dict(
        dict(
            id=f"{platform}-main-find",
            layer=layer,
            mapping_current=True,
            frontmost_changed=False,
            input_after_stop=False,
            state={"find_open": True},
        ),
        **kw,
    )


def test_planned_fake_and_native_are_never_combined():
    records = [observation(p) for p in bench.PLATFORMS]
    records.append(observation("linux", "fake_client"))
    data = bench.compare(records)
    assert data["layers"]["native"]["passed_all_three"] == 1
    assert data["layers"]["fake_client"]["comparable_triples"] == 0
    records[1]["state"] = {"find_open": False}
    assert bench.compare(records)["layers"]["native"]["passed_all_three"] == 0


@pytest.mark.parametrize(
    "patch,error",
    [
        (dict(frontmost_changed=True), "focus_changed"),
        (dict(mapping_current=False), "stale_mapping"),
        (dict(input_after_stop=True), "post_stop_input"),
        (dict(input_after_stop=None), "unverified"),
        (dict(state={"find_open": 1}), "wrong_state"),
    ],
)
def test_bad_acknowledged_results(patch, error):
    d = bench.compare([observation("linux", **patch)])
    assert d["layers"]["native"]["observations"][error] == 1


def test_import_and_duplicates(tmp_path, capsys):
    obs = observation("windows")
    path = tmp_path / "one.jsonl"
    path.write_text(json.dumps(obs))
    assert bench.main(["--observations", str(path)]) == 0
    assert json.loads(capsys.readouterr().out)["layers"]["native"]["observations"] == {"passed": 1, "not_run": 71}
    with pytest.raises(ValueError):
        bench.compare([obs, obs])
    with pytest.raises(ValueError):
        bench.compare([dict(obs, id="unknown")])
