"""A refused Guide line still gives feedback, without a speculative risk request."""

import asyncio

import pytest

from freefall.decide.fake import FakeDecider
from test_brain import _clicks, make


@pytest.mark.parametrize(
    "guide, approve, stop", [(True, False, False), (True, False, True), (False, False, False), (False, True, False)]
)
def test_only_actionable_clicks_send_the_frame_for_scoring(guide, approve, stop):
    risk = FakeDecider({"risk": 4})
    brain, provider, backend, _ = make(
        "", decider=risk, guide=guide, dry_run=False, app_response_timeout_s=0, max_turns=1
    )
    brain.gate.live = True
    asked = []
    started, resume = asyncio.Event(), asyncio.Event()
    execute = brain.executor.execute

    async def confirm(cmd, verdict):
        asked.append(cmd.raw)
        return approve

    async def delayed(cmd, frame):
        if cmd.verb == "say":
            started.set()
            await resume.wait()
        return await execute(cmd, frame)

    async def stream(*args, **kwargs):
        yield 'say "Here"\n'
        await started.wait()
        yield "click 10 10\n"
        if stop:
            brain.killswitch.trigger("user")
        # Let any concurrent assessment start before dispatch can refuse the click.
        asyncio.get_running_loop().call_soon(resume.set)

    async def run():
        async with asyncio.timeout(5):
            return await brain.run("show the control")

    brain.gate.confirm = confirm
    brain.executor.execute = delayed
    provider.stream = stream
    try:
        result = asyncio.run(run())
    finally:
        brain.tasks.close()
    assert [c["images"] for c in risk.calls if "risk" in c["questions"]] == ([] if guide else [1])
    assert asked == ([] if guide else ["click 10 10"])
    assert _clicks(backend) == int(approve)
    assert brain.said == ["Here"]
    if stop:
        assert result.status == "stopped" and not result.error
    elif guide:
        assert result.status == "done"
        assert "click 10 10 (refused: guide mode never acts)" in brain.confirmed
