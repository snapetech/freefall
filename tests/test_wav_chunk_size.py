import asyncio

import pytest

from freefall.audio import sources


async def chunks(path, **kwargs):
    return [part async for part in sources.wav_chunks(path, realtime=False, **kwargs)]


@pytest.mark.parametrize(("rate", "samples"), [(33, 1), (34, 1), (100, 3)])
def test_wav_chunks_keep_whole_samples_at_low_rates(tmp_path, rate, samples):
    path = tmp_path / "low.wav"
    pcm = bytes(range(14))
    sources.write_wav(path, pcm, rate)
    step = samples * 2
    assert asyncio.run(chunks(path)) == [(pcm[i : i + step], rate) for i in range(0, len(pcm), step)]


@pytest.mark.parametrize(("rate", "ms"), [(0, 30), (-1, 30), (33, 0), (33, -1)])
def test_wav_chunks_do_not_round_invalid_inputs_up(monkeypatch, rate, ms):
    monkeypatch.setattr(sources, "read_wav", lambda _: (b"\x01\x00", rate))
    with pytest.raises(ValueError, match="positive"):
        asyncio.run(chunks("unused.wav", chunk_ms=ms))
