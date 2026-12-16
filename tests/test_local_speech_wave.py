"""Offline comparisons at the input to the optional on-device recognizer."""

from unittest.mock import Mock

import pytest

from freefall.audio.local_speech import RATE, Model


def _model(np):
    model = Model.__new__(Model)
    model.np = np
    model.spec = "parakeet:v3"
    model.options = {}
    model.asr = Mock()
    model.asr.recognize.return_value = " spoken words "
    return model


@pytest.mark.parametrize("rate", [8_000, 16_000, 24_000, 32_000, 44_100, 48_000, 96_000])
def test_recognizer_gets_exact_linear_samples(rate, monkeypatch):
    np = pytest.importorskip("numpy")
    model = _model(np)
    rng = np.random.default_rng(42)
    reference = np.interp
    if rate in (24_000, 32_000, 48_000, 96_000):
        # These rates need no interpolation grids, even for incomplete groups.
        monkeypatch.setattr(np, "interp", Mock(side_effect=AssertionError("unexpected interpolation")))

    for extra in range(-1, 7):
        samples = rng.integers(-32768, 32768, size=rate // 10 + extra, dtype=np.int16)
        # Include overflow, cancellation and fractional midpoints in the first four triples.
        samples[:12] = [1, 32767, 32767, 2, -32768, -32768, -3, -32767, 32767, 4, -32768, 32767]
        at = np.arange(int(len(samples) * RATE / rate)) * rate / RATE
        expected = reference(at, np.arange(len(samples)), samples.astype(np.float32) / 32768).astype(np.float32)
        model.asr.reset_mock()
        result = model.transcribe(samples.tobytes() + b"\xff", rate)
        if len(expected) < RATE // 10:
            assert result == ""
            model.asr.recognize.assert_not_called()
            continue
        assert result == "spoken words"
        model.asr.recognize.assert_called_once()
        call = model.asr.recognize.call_args
        assert call.kwargs == {"sample_rate": RATE}
        wave = call.args[0]
        assert wave.dtype == np.float32 and wave.shape == expected.shape
        assert wave.tobytes() == expected.tobytes()
