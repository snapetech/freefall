"""Push-to-talk uses the same 30 ms boundary even after a run of zeros."""

import struct
from unittest.mock import patch

import pytest

from freefall.audio import utterance


def test_silent_windows_skip_rms_without_hiding_a_short_final_sound():
    silence = bytes(720 * 2 * 3)
    tail = struct.pack("<h", 32767)
    with patch.object(utterance, "rms_dbfs", wraps=utterance.rms_dbfs) as rms:
        assert not utterance.heard_speech(silence, 24000)
        rms.assert_not_called()
        assert utterance.heard_speech(silence + tail, 24000)
        rms.assert_called_once_with(tail)


@pytest.mark.parametrize(("sample", "heard"), [(58, False), (59, True), (-58, False), (-59, True)])
def test_quiet_nonzero_audio_still_uses_the_speech_threshold(sample, heard):
    window = struct.pack("<h", sample) * 480
    assert utterance.heard_speech(bytes(len(window)) + window, 16000) is heard
