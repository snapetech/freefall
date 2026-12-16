import array
import math
from pathlib import Path

import pytest

from freefall.audio import EnergyVAD, read_wav, rms_dbfs


@pytest.mark.parametrize("fallback", [False, True])
def test_rms_matches_integer_energy_on_spoken_frames(monkeypatch, fallback):
    if fallback:
        monkeypatch.delattr(math, "sumprod", raising=False)  # Python 3.11
    pcm, rate = read_wav(Path(__file__).parent / "fixtures" / "voice" / "en_fast.wav")
    step = rate * 30 // 1000 * 2
    for start in range(0, len(pcm), step):
        frame = pcm[start : start + step]
        samples = array.array("h", frame)
        power = sum(x * x for x in samples) / len(samples)
        expected = 20 * math.log10(math.sqrt(power) / 32768) if power else -120.0
        assert rms_dbfs(frame) == expected


def test_rms_uses_complete_signed_samples_and_preserves_the_silence_floor():
    for pcm in (b"", b"\xff", bytes(960)):
        assert rms_dbfs(pcm) == -120.0
    peaks = array.array("h", [-32768, 32767] * 240).tobytes()
    power = (32768**2 + 32767**2) / 2
    assert rms_dbfs(peaks + b"\xff") == 20 * math.log10(math.sqrt(power) / 32768)
    # The last sample of a short tail still contributes to the frame's energy.
    tail = array.array("h", [0] * 480 + [-32768]).tobytes()
    assert rms_dbfs(tail) == 20 * math.log10(math.sqrt(32768**2 / 481) / 32768)


def test_vad_requires_energy_strictly_above_the_threshold():
    frame = array.array("h", [-185, 185] * 240).tobytes()
    level = 20 * math.log10(185 / 32768)
    assert not EnergyVAD(min_db=level, start_ms=30).feed(frame)
    just_below = math.nextafter(level, -math.inf)
    assert [event.kind for event in EnergyVAD(min_db=just_below, start_ms=30).feed(frame)] == ["start"]
