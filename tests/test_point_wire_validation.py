"""Unit tests for outbound pointer wire encoding validation."""

import math

import pytest

from freefall.point import wire


def test_view_rejects_non_positive_rects():
    valid = wire.Rect(0, 0, 100, 100)
    with pytest.raises(ValueError, match="positive"):
        wire.view(wire.Rect(0, 0, 0, 100), valid)
    with pytest.raises(ValueError, match="positive"):
        wire.view(valid, wire.Rect(0, 0, 100, -1))


def test_instruction_validates_session_id_and_frame_id():
    with pytest.raises(ValueError, match="session"):
        wire.instruction("bad session!", "click OK", 0)
    with pytest.raises(ValueError, match="frame"):
        wire.instruction("sess_1", "click OK", -1)


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf, True])
def test_obs_rejects_non_finite_or_bool_values(bad_val):
    with pytest.raises(ValueError):
        wire.obs("sess_1", b"jpeg", (bad_val, 0.5, 0.0, 0.0, 0.0), 1, 0.1, False)
    with pytest.raises(ValueError):
        wire.obs("sess_1", b"jpeg", (0.5, 0.5, 0.0, 0.0, 0.0), 1, bad_val, False)


def test_obs_rejects_bad_session_id():
    with pytest.raises(ValueError, match="session"):
        wire.obs("bad session!", b"jpeg", (0.5, 0.5, 0.0, 0.0, 0.0), 1, 0.1, False)
