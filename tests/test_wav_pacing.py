import asyncio
from unittest.mock import patch

from freefall.audio.sources import wav_chunks, write_wav


def test_wav_replay_uses_sample_deadlines(tmp_path):
    path = tmp_path / "short.wav"
    pcm = b"\x01\x00" * 1040  # 65 ms, including a 5 ms final chunk
    write_wav(path, pcm, 16000)
    now = 0.0
    times = []

    async def sleep(seconds):
        nonlocal now
        now += seconds

    async def replay():
        nonlocal now
        data = bytearray()
        with (
            patch("freefall.audio.sources.asyncio.sleep", sleep),
            patch("freefall.audio.sources.monotonic", lambda: now),
        ):
            async for chunk, rate in wav_chunks(path):
                assert rate == 16000
                data.extend(chunk)
                times.append(round(now * 1000))
                now += 0.003
        return data

    assert asyncio.run(replay()) == pcm
    assert times == [30, 60, 65]
