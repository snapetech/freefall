import struct
import wave

import pytest

from freefall.audio.sources import read_wav


@pytest.mark.parametrize(
    ("channels", "samples", "expected"),
    [
        (2, (), ()),
        (2, (-32768, 32767), (-1,)),
        (2, (-32768, -32768, 32767, 32767, -5, 2, 3, 4, 8, -2), (-32768, 32767, -2, 3, 3)),
        (3, (-5, 2, 1, 100, 200, 300), (-1, 200)),
    ],
)
def test_read_wav_floors_each_signed_frame(tmp_path, channels, samples, expected):
    path = tmp_path / "recording.wav"
    with wave.open(str(path), "wb") as audio:
        audio.setparams((channels, 2, 44_100, 0, "NONE", "not compressed"))
        audio.writeframes(struct.pack(f"<{len(samples)}h", *samples))

    assert read_wav(path) == (struct.pack(f"<{len(expected)}h", *expected), 44_100)
