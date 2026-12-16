"""Unit tests for Mapping dimension validation."""

import math

import pytest

from freefall.act.mapping import Mapping


@pytest.mark.parametrize(
    "kwargs",
    [
        dict(shot_w=0, shot_h=100, origin_x=0.0, origin_y=0.0, width_pt=100.0, height_pt=100.0),
        dict(shot_w=100, shot_h=-1, origin_x=0.0, origin_y=0.0, width_pt=100.0, height_pt=100.0),
        dict(shot_w=100, shot_h=100, origin_x=0.0, origin_y=0.0, width_pt=0.0, height_pt=100.0),
        dict(shot_w=100, shot_h=100, origin_x=0.0, origin_y=0.0, width_pt=100.0, height_pt=math.nan),
        dict(shot_w=100, shot_h=100, origin_x=math.inf, origin_y=0.0, width_pt=100.0, height_pt=100.0),
    ],
)
def test_mapping_rejects_non_positive_or_non_finite_geometry(kwargs):
    with pytest.raises(ValueError):
        Mapping(**kwargs)
