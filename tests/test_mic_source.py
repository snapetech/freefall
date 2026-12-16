"""Exercise the microphone callbacks without sounddevice or an audio device."""

import asyncio
import sys
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from freefall import audio
from freefall.cli import _voice_start
from freefall.config import Config


@pytest.fixture
def mic(monkeypatch):
    state = SimpleNamespace(opened=asyncio.Event(), closed=False)

    @contextmanager
    def stream(*, callback, finished_callback=None, **kwargs):
        state.feed = callback

        def finish():
            nonlocal finished_callback
            if finished_callback is not None:
                finished_callback()
                finished_callback = None

        state.finish = finish
        state.opened.set()
        try:
            yield
        finally:
            finish()  # An intentional stop can also trigger the callback.
            state.closed = True

    monkeypatch.setitem(sys.modules, "sounddevice", SimpleNamespace(RawInputStream=stream))
    return state


@pytest.mark.parametrize("speaking", [False, True], ids=["idle", "mid-speech"])
def test_stopped_mic_wakes_voice_startup_without_flushing_a_fragment(mic, speaking, monkeypatch):
    stt = audio.FakeSTT("search")
    monkeypatch.setattr(audio, "make_stt", lambda *_: stt)

    async def run():
        brain = SimpleNamespace()
        args = SimpleNamespace(voice_file=None)
        cfg = Config(stt="fake:search")
        task = asyncio.create_task(_voice_start(args, cfg, None, brain, lambda _: None))
        await asyncio.wait_for(mic.opened.wait(), 1)

        def capture():
            if speaking:
                # Enough speech to open the VAD, with no trailing silence.
                for _ in range(3):
                    mic.feed(b"\x00\x20" * 480, 480, None, None)
            mic.finish()

        await asyncio.to_thread(capture)
        with pytest.raises(RuntimeError, match="microphone stream stopped"):
            await asyncio.wait_for(task, 1)
        assert mic.closed and brain._voice_task.done()
        assert stt.calls == 0

    asyncio.run(run(), debug=True)


@pytest.mark.parametrize("overflow_at", [0, 4, 24, None], ids=["first", "mid-speech", "last-silence", "clean"])
def test_mic_overflow_cannot_join_fragments_into_a_request(mic, monkeypatch, overflow_at):
    stt = audio.FakeSTT("search")
    monkeypatch.setattr(audio, "make_stt", lambda *_: stt)

    async def run():
        finals = []
        brain = SimpleNamespace(add_utterance=finals.append)
        args = SimpleNamespace(voice_file=None)
        cfg = Config(stt="fake:search", partial_every_s=10)
        task = asyncio.create_task(_voice_start(args, cfg, None, brain, lambda _: None))
        await asyncio.wait_for(mic.opened.wait(), 1)

        def capture():
            # The device keeps delivering blocks after reporting missing samples.
            # Eight voiced blocks followed by 510 ms of silence close the utterance.
            for i in range(25):
                pcm = b"\x00\x20" * 480 if i < 8 else bytes(960)
                mic.feed(pcm, 480, None, SimpleNamespace(input_overflow=i == overflow_at))

        try:
            await asyncio.to_thread(capture)
            if overflow_at is None:
                assert await asyncio.wait_for(task, 1) == "search"
                assert stt.calls == 1 and finals == ["search"]
            else:
                with pytest.raises(RuntimeError, match="microphone dropped audio"):
                    await asyncio.wait_for(task, 1)
                assert stt.calls == 0 and not finals
                assert mic.closed and brain._voice_task.done()
        finally:
            brain._voice_task.cancel()
            await asyncio.gather(brain._voice_task, return_exceptions=True)

    asyncio.run(run(), debug=True)


def test_mic_delivers_audio_and_cancels_while_waiting_for_more(mic):
    async def run():
        source = audio.mic_chunks()
        first = asyncio.create_task(anext(source))
        await asyncio.wait_for(mic.opened.wait(), 1)
        await asyncio.to_thread(mic.feed, bytes(960), 480, None, None)
        assert await asyncio.wait_for(first, 1) == (bytes(960), 16000)
        waiting = asyncio.create_task(anext(source))
        await asyncio.sleep(0)
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
        assert mic.closed

    asyncio.run(run(), debug=True)
