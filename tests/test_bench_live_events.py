import asyncio
import json

import pytest

from scripts import bench_live_events as events


@pytest.mark.parametrize("scenario", events.SCENARIOS)
@pytest.mark.parametrize("phase", range(4))
def test_replaying_the_same_schedule_is_stable(scenario, phase):
    a = asyncio.run(events.trial(scenario, phase, 4))
    b = asyncio.run(events.trial(scenario, phase, 4))
    assert a == b and a["passed"] and a["fault"] is None
    if scenario == "cancel":
        assert a["changes"] == int(phase >= 2)
    elif scenario == "interrupt":
        assert a["final_replies"] == 1 and a["changes"] == 0
    elif scenario == "frame_burst":
        assert a["frames_sent"] == phase + 2 < a["frames_seen"]
    else:
        assert a["changes"] == (2 if scenario == "lost_reply" else 1)
        assert a["repeated"] >= 2 and a["replies"] >= 2
        assert a["dropped_replies"] == int(scenario == "lost_reply")


def test_duplicate_mutation_is_detected(monkeypatch):
    orig = events.Fixture.live_act

    async def faulty(self, lines):
        result = await orig(self, lines)
        self.actions.extend(lines)
        return result

    monkeypatch.setattr(events.Fixture, "live_act", faulty)
    result = asyncio.run(events.trial("lost_reply", 2, 6))
    assert not result["passed"] and result["changes"] == 2


def test_answer_cache_keyed_by_arguments_is_detected(monkeypatch):
    original = events.LiveAgent.tool_act
    cache = {}

    async def faulty(self, lines):
        key = ("act", tuple(lines))
        if key not in cache:
            cache[key] = await original(self, lines)
        return cache[key]

    monkeypatch.setattr(events.LiveAgent, "tool_act", faulty)
    result = asyncio.run(events.trial("lost_reply", 0, 6))
    assert not result["passed"] and result["changes"] == 1 and result["replies"] == 2


def test_second_reply_must_use_its_own_id(monkeypatch):
    original = events.Wire.send_tool_result

    async def faulty(self, call_id, name, result):
        if self.replies:
            call_id = self.replies[0][0]
        await original(self, call_id, name, result)

    monkeypatch.setattr(events.Wire, "send_tool_result", faulty)
    result = asyncio.run(events.trial("lost_reply", 2, 6))
    assert not result["passed"] and result["changes"] == result["replies"] == 2


def test_late_fragment_of_interrupted_answer_is_detected(monkeypatch):
    original = events.LiveAgent._on_event

    async def faulty(self, event):
        await original(self, event)
        if event.kind == "interrupted":
            await original(self, events.LiveEvent("transcript_out", text="obsolete."))

    monkeypatch.setattr(events.LiveAgent, "_on_event", faulty)
    result = asyncio.run(events.trial("interrupt", 0, 6))
    assert not result["passed"] and result["final_replies"] == 1


def test_reordered_frames_are_detected_even_if_counts_match(monkeypatch):
    original = events.Wire.send_frame

    async def faulty(self, frame, note=""):
        sent = await original(self, frame, note)
        if len(self.sent) == 2:
            self.sent.reverse()
        return sent

    monkeypatch.setattr(events.Wire, "send_frame", faulty)
    result = asyncio.run(events.trial("frame_burst", 0, 6))
    assert not result["passed"] and result["frames_sent"] == 2


def test_late_duplicate_after_fresh_call_is_detected(monkeypatch):
    original = events.Wire.send_tool_result

    async def faulty(self, call_id, name, result):
        await original(self, call_id, name, result)
        if len(self.replies) == 2:
            self.replies.append(self.replies[0])

    monkeypatch.setattr(events.Wire, "send_tool_result", faulty)
    result = asyncio.run(events.trial("lost_reply", 0, 6))
    a, b, c = result["reply_ids"]
    assert not result["passed"] and a != b and a == c


def test_cached_reply_cannot_leak_between_trials():
    async def go():
        stopped = await events.trial("cancel", 0, 1)
        fresh = await events.trial("redelivery", 0, 1)
        return stopped, fresh

    a, b = asyncio.run(go())
    assert a["changes"] == 0 and b["changes"] == 1 and a["passed"] and b["passed"]


def test_cli_can_repeat_one_scenario(capsys):
    assert events.main(["--scenario", "redelivery", "--seed", "8"]) == 0
    d = json.loads(capsys.readouterr().out)
    assert d["synthetic"] and d["passed"] == d["total"] == 4
    assert not d["failed_by_scenario"]
    assert set(d["vendor_sessions"].values()) == {"not_run"}
