"""Unit tests for the steering math and heading integration (no hardware)."""
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import gait  # noqa: E402
from dog import battery_percent, normalize_light  # noqa: E402


def test_stride_scales_straight_and_full_turns():
    assert gait.stride_scales(0) == [1, 1, 1, 1]
    # full left = the stock turn_left table: left legs (0, 2) at 30 %
    assert gait.stride_scales(-1) == [0.3, 1, 0.3, 1]
    assert gait.stride_scales(1) == [1, 0.3, 1, 0.3]
    assert gait.stride_scales(5) == gait.stride_scales(1)       # clamped


def test_steer_is_proportional_with_deadband():
    assert gait.steer_for_error(1.0) == 0.0                      # inside deadband
    assert gait.steer_for_error(10) == 10 * gait.KP_STEER
    assert gait.steer_for_error(-100) == -1.0


def test_wrap180():
    assert gait.wrap180(190) == -170
    assert gait.wrap180(-190) == 170
    assert gait.wrap180(0) == 0


def test_heading_tracker_integrates_and_ignores_noise():
    rate = {"raw": 0.0}
    tr = gait.HeadingTracker(lambda: [rate["raw"], 0, 0], hz=200)
    tr.start()
    try:
        rate["raw"] = 0.5 * gait.GYRO_LSB_PER_DPS     # 0.5 dps: below deadband
        time.sleep(0.4)
        assert abs(tr.heading) < 0.01
        rate["raw"] = 30 * gait.GYRO_LSB_PER_DPS      # 30 dps for 0.5 s ~ 15 deg
        time.sleep(0.5)
        rate["raw"] = 0.0
        time.sleep(0.05)
        assert 12 <= tr.heading <= 18, tr.heading
        tr.reset()
        assert tr.heading == 0
    finally:
        tr.stop()


def test_heading_tracker_bias_calibration():
    bias = 4 * gait.GYRO_LSB_PER_DPS                  # a still dog reading 4 dps
    tr = gait.HeadingTracker(lambda: [bias, 0, 0], hz=200)
    assert abs(tr.calibrate(0.2) - 4.0) < 1e-6
    tr.start()
    try:
        time.sleep(0.3)
        assert abs(tr.heading) < 0.01                 # bias removed, no creep
    finally:
        tr.stop()


def test_battery_percent():
    assert battery_percent(8.4) == 100
    assert battery_percent(6.6) == 0
    assert battery_percent(7.5) == 50
    assert battery_percent(0) is None


def test_lights_off_is_steady_black():
    assert normalize_light("breath", "black") == ("monochromatic", "black")
    assert normalize_light("nope", "nope") == ("breath", "white")
