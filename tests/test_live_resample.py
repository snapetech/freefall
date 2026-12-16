"""Live sends 24 kHz microphone packets, including a short flush on release."""

import struct

import pytest

from freefall.live.base import resample_pcm16


def pcm(*samples):
    return struct.pack(f"<{len(samples)}h", *samples)


def test_live_microphone_preserves_signed_midpoints_and_partial_packets():
    samples = [17, -32768, 32767, 5, -8, -3, 11, 6, 3, -32768, 32767, 32767]
    expected = [17, 0, 5, -5, 11, 4, -32768, 32767]
    for n in range(1, len(samples) + 1):
        # Live keeps at least one sample for any nonempty packet, even a single sample.
        assert resample_pcm16(pcm(*samples[:n]), 24000, 16000) == pcm(*expected[: max(1, n * 2 // 3)])


@pytest.mark.parametrize("samples", [0, 1, 2, 479, 480, 959, 960])
def test_live_silent_packets_keep_their_duration(samples):
    count = max(1, samples * 2 // 3) if samples else 0
    assert resample_pcm16(bytes(samples * 2), 24000, 16000) == bytes(count * 2)


def test_live_keeps_same_rate_and_other_interpolation_ratios():
    packet = pcm(-6, 3, 9)
    assert resample_pcm16(packet, 24000, 24000) == packet
    assert resample_pcm16(packet, 16000, 24000) == pcm(-6, 0, 5, 9)
