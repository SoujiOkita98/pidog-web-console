"""Steerable walking gait + gyro heading tracker for PiDog.

Why this exists
---------------
The stock library has exactly three forward gaits: straight, "turn_left" and
"turn_right". The turns are arcs: the inner legs take 30 % strides. A real
quadruped never walks perfectly straight (servo trim, floor friction, weight
balance), and the stock gaits give no way to correct a slow drift.

The library builds every gait from per-leg stride scales. So instead of three
fixed gaits we generate a continuum: `steer` in [-1, 1], where 0 = straight,
-1 = the stock full left arc, +1 = the stock full right arc, and anything in
between shortens the inner legs proportionally. A closed loop then picks the
steer for every step from the gyro heading error — the same idea as a car's
lane keeping, just with legs.

Heading comes from integrating the IMU's yaw-rate. There is no magnetometer,
so heading is relative (0 = where the dog faced at engage / last reset) and
drifts slowly; a rate deadband keeps it from creeping while the dog stands.
"""
import math
import threading
import time

# Leg index order in the pidog library: 0,2 = left side, 1,3 = right side
# (LEG_STEP_SCALES_LEFT = [rate, 1, rate, 1] shortens 0 and 2 to turn left).
LEFT_LEGS = (0, 2)
RIGHT_LEGS = (1, 3)
MIN_STRIDE = 0.3          # the stock turning rate: inner stride at full steer

GYRO_LSB_PER_DPS = 16.4   # SH3001 configured for +/-2000 dps
YAW_AXIS = 0              # body x axis points up (accData[0] ~ -1 g when level)
RATE_DEADBAND_DPS = 1.0   # at-rest noise measured 0.18 dps (1 sigma); walking is tens of dps

KP_STEER = 1 / 15.0       # 15 deg of heading error -> full steer
                          # (1/25 left a steady -4° offset in a field test)
HOLD_DEADBAND_DEG = 1.5   # don't steer for errors smaller than this


def stride_scales(steer):
    """Per-leg stride scale for a steer value in [-1, 1]."""
    steer = max(-1.0, min(1.0, float(steer)))
    inner = MIN_STRIDE if abs(steer) >= 1.0 else 1.0 - (1.0 - MIN_STRIDE) * abs(steer)
    scales = [1.0, 1.0, 1.0, 1.0]
    for leg in (LEFT_LEGS if steer < 0 else RIGHT_LEGS if steer > 0 else ()):
        scales[leg] = inner
    return scales


def steer_for_error(error_deg):
    """Proportional steering. error = target - heading, positive = need to go right."""
    if abs(error_deg) < HOLD_DEADBAND_DEG:
        return 0.0
    return max(-1.0, min(1.0, KP_STEER * error_deg))


class GaitBank:
    """Builds and caches leg-angle frames for (direction, quantized steer)."""

    def __init__(self, quantum=0.1):
        self.quantum = quantum
        self._cache = {}

    def frames(self, fb, steer):
        q = round(max(-1.0, min(1.0, steer)) / self.quantum) * self.quantum
        key = (fb, round(q, 3))
        if key not in self._cache:
            self._cache[key] = self._build(fb, q)
        return self._cache[key]

    @staticmethod
    def _build(fb, steer):
        from pidog import Pidog
        from pidog.walk import Walk

        scales = stride_scales(steer)

        class SteerWalk(Walk):
            def __init__(self):
                # Walk.__init__ reads self.LEG_STEP_SCALES[self.lr + 1]; an
                # instance attribute shadows the class table, so lr=0 picks ours.
                self.LEG_STEP_SCALES = [scales, scales, scales]
                super().__init__(fb=fb, lr=Walk.STRAIGHT)

        coords = SteerWalk().get_coords()
        return [Pidog.legs_angle_calculation(c) for c in coords]


class HeadingTracker:
    """Integrates yaw rate from the dog's IMU into a relative heading (deg).
    Positive = turned right (clockwise seen from above) once `sign` is right."""

    def __init__(self, read_gyro, sign=1.0, hz=50.0):
        self._read_gyro = read_gyro
        self.sign = sign
        self._dt = 1.0 / hz
        self._heading = 0.0
        self._rate = 0.0
        self._bias = 0.0          # raw counts, measured while standing still
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.ok = False

    def calibrate(self, seconds=1.0):
        """Average the yaw-rate while the dog stands still. The library also
        subtracts an offset, but measures it while the servos are still
        settling, which can leave a residual that integrates into drift."""
        samples = []
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            try:
                samples.append(float(self._read_gyro()[YAW_AXIS]))
            except Exception:
                pass
            time.sleep(0.02)
        if samples:
            self._bias = sum(samples) / len(samples)
        return self._bias / GYRO_LSB_PER_DPS

    def start(self):
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="heading-tracker")
        self._thread.start()

    def stop(self):
        self._stop.set()

    def reset(self):
        with self._lock:
            self._heading = 0.0

    @property
    def heading(self):
        with self._lock:
            return self._heading

    @property
    def rate(self):
        return self._rate

    def _run(self):
        last = time.monotonic()
        while not self._stop.is_set():
            time.sleep(self._dt)
            t = time.monotonic()
            dt, last = t - last, t
            try:
                g = self._read_gyro()
                raw = float(g[YAW_AXIS]) - self._bias
            except Exception:
                self.ok = False
                continue
            self.ok = True
            dps = self.sign * raw / GYRO_LSB_PER_DPS
            self._rate = dps
            if abs(dps) < RATE_DEADBAND_DPS:
                continue
            with self._lock:
                self._heading += dps * dt


def wrap180(deg):
    return (deg + 180.0) % 360.0 - 180.0


def fmt_heading(deg):
    return f"{wrap180(deg):+.0f}°"


def is_nan(x):
    return isinstance(x, float) and math.isnan(x)
