"""DogController — thin, safe wrapper around the SunFounder pidog library.

Two implementations behind one interface:
  RealDog  — drives the actual PiDog hardware (only importable on the Pi)
  MockDog  — logs actions and synthesizes telemetry, for development on a laptop

Select with env var PIDOG_MOCK=1.

Every command an operator (human or GUI agent) can issue is a discrete,
self-terminating call: step N, turn the head by a fixed angle, run a preset,
say a sentence, set the lights. The one exception is hold-to-drive for
people (drive.py): it walks only while the page keeps renewing a short lease.
"""
import math
import os
import subprocess

import speech
from gait import (GaitBank, HeadingTracker, steer_for_error, wrap180)
from drive import CYCLE_FRAMES, Driver, from_direction
from drive import segment_bounds as drive_segment_bounds
import threading
import time
import logging

from abilities import ACTIONS, SOUNDS

log = logging.getLogger("pidog-console")

# direction name from the web client -> pidog action name
WALK_ACTIONS = {
    "forward": "forward",
    "backward": "backward",
    "left": "turn_left",
    "right": "turn_right",
}

HEAD_YAW_LIMIT = 80
HEAD_PITCH_LIMIT = 30
MAX_STEPS = 5               # most steps one click may ask for
OBSTACLE_CM = 20.0          # forward motion refuses to start/continue below this
FALL_DEG = 55.0             # |pitch| or |roll| beyond this = fallen over
SAY_MAX_CHARS = 200

# Walking speed. PiDog's `speed` is not a percentage: robot_hat waits
# (1000 - 9.9*speed) ms per gait frame, and one walk step is 49 frames
# (counted from pidog.walk on the Pi). 70 = 15 s/step, 90 = 5.3 s, 98 = 1.5 s
# (98 is what SunFounder's own walking examples use). Below 90 is uselessly
# slow and makes E-STOP wait longer for the current frame, so the console
# only offers 90..98 and shows the result in seconds per step.
WALK_FRAMES = 49
WALK_SPEED_MIN, WALK_SPEED_MAX = 90, 98
DEFAULT_WALK_SPEED = 98
HEAD_CENTRE_S = 0.5           # extra time when the head must centre first
SETTLE_SPEED = 80             # squaring up after a mid-stride stop: ~0.2 s


def frame_ms(speed):
    return max(10.0, 1000.0 - 9.9 * speed)


def seconds_per_step(speed, frames=WALK_FRAMES):
    return round(frames * frame_ms(speed) / 1000.0, 1)


def clamp_walk_speed(v):
    try:
        v = int(v)
    except (TypeError, ValueError):
        return DEFAULT_WALK_SPEED
    return max(WALK_SPEED_MIN, min(WALK_SPEED_MAX, v))


MAX_TURN_STEPS = 24        # safety cap for one turn-by-angle command
TURN_DONE_DEG = 6.0        # stop turning when this close to the target
# +1 or -1: makes "turned right" read as positive heading. Verified on the
# real dog with one turn_left step.
GYRO_SIGN = float(os.environ.get("PIDOG_GYRO_SIGN", "1"))

LIGHT_STYLES = {"breath", "boom", "bark", "monochromatic"}
LIGHT_COLORS = {"red", "green", "blue", "yellow", "pink", "cyan", "white", "black"}

# Other controller stacks (e.g. a resident agent's body daemon) that must be
# paused while this console drives the dog, and resumed on standby.
# Comma-separated systemd units, e.g. "my-dog-daemon.service"
TAKEOVER_UNITS = [u.strip() for u in
                  os.environ.get("PIDOG_TAKEOVER_UNITS", "").split(",") if u.strip()]


def _systemctl(verb, units):
    if not units:
        return
    try:
        subprocess.run(["sudo", "-n", "systemctl", verb, *units],
                       check=True, timeout=8)
    except subprocess.TimeoutExpired:
        if verb == "stop":
            log.warning("systemctl stop timed out; killing stale units: %s",
                        " ".join(units))
            subprocess.run(["sudo", "-n", "systemctl", "kill", "-s", "SIGKILL", *units],
                           check=False, timeout=5)
            subprocess.run(["sudo", "-n", "systemctl", "reset-failed", *units],
                           check=False, timeout=5)
            return
        raise
    log.info("systemctl %s %s", verb, " ".join(units))


# head pitch compensation per posture (from the official keyboard example)
PITCH_COMP = {"stand": 0, "sit": -40, "lie": 0}
# the head motor stops at -45 deg, and sitting already uses 40 of them
PITCH_MIN = {"sit": -5}
TILT_LIMIT = 30
SCAN_YAWS = (75, 50, 25, 0, -25, -50, -75)    # left to right


def limit_head(posture, yaw, pitch):
    return [max(-HEAD_YAW_LIMIT, min(HEAD_YAW_LIMIT, float(yaw))),
            max(PITCH_MIN.get(posture, -HEAD_PITCH_LIMIT),
                min(HEAD_PITCH_LIMIT, float(pitch)))]


def limit_tilt(degrees):
    return max(-TILT_LIMIT, min(TILT_LIMIT, float(degrees)))


def battery_percent(volts):
    """Rough state of charge for the 2S Li-ion pack: 6.6 V empty, 8.4 V full."""
    if volts is None or volts <= 0:
        return None
    return int(max(0, min(100, round((volts - 6.6) / (8.4 - 6.6) * 100))))


def clean_text(text):
    text = " ".join(str(text or "").split())
    return text[:SAY_MAX_CHARS]


def normalize_light(style, color):
    style = style if style in LIGHT_STYLES else "breath"
    color = color if color in LIGHT_COLORS else "white"
    if color == "black":
        style = "monochromatic"   # "off"
    return style, color


def _close_pidog(d):
    """Pidog.close() without its signal handlers.

    The library's close() calls signal.signal(), which Python only allows on
    the main thread; the console runs every dog call on a worker thread, so
    the stock close() raised and left the dog standing and engaged. This
    mirrors its steps with join timeouts instead of SIGALRM, and never raises."""
    def attempt(label, fn):
        try:
            fn()
        except Exception:
            log.exception("close step failed: %s", label)

    def restart_threads():
        if getattr(d, "exit_flag", False):
            d.exit_flag = False
            d.action_threads_start()

    attempt("restart action threads", restart_threads)
    attempt("stop and lie", d.stop_and_lie)
    attempt("stop threads", d.close_all_thread)
    for name in ("dual_touch", "ears", "ultrasonic"):
        part = getattr(d, name, None)
        if part:
            attempt(f"close {name}", part.close)
    for name in ("legs_thread", "head_thread", "tail_thread"):
        th = getattr(d, name, None)
        if th:
            th.join(timeout=3)
    if "rgb" in getattr(d, "thread_list", []):
        d.rgb_thread_run = False
        th = getattr(d, "rgb_strip_thread", None)
        if th:
            th.join(timeout=2)
        attempt("close rgb", d.rgb_strip.close)
    th = getattr(d, "imu_thread", None)
    if th:
        th.join(timeout=2)
    proc = getattr(d, "sensory_process", None)
    if proc is not None:
        attempt("stop sensory process", proc.terminate)


class DistanceReader:
    """Reads the ultrasonic sensor through ultrasonic_worker.py in a child
    process and keeps the latest value.

    Why a child process: the sensor is timed by a Python busy-wait. Running
    it in this process held the interpreter lock and starved the gait, camera,
    web server and gyro threads (18 s steps, frozen video, false heartbeat
    stops). Pidog's own child reader dies on this Pi during 'ultrasonic init',
    so we run our own. A blocking pipe read costs this process nothing."""

    STALE_S = 1.0

    def __init__(self):
        import sys
        worker = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                              "ultrasonic_worker.py")
        self._proc = subprocess.Popen([sys.executable, "-u", worker],
                                      stdout=subprocess.PIPE,
                                      stderr=None, text=True)   # errors go to the service log
        self._value = None
        self._raw = None
        self._at = 0.0            # last good reading (a distance or "clear")
        self._heard = 0.0         # last line of any kind from the worker
        self._first = 0.0         # first line from the worker
        self._thread = threading.Thread(target=self._pump, daemon=True,
                                        name="distance-pipe")
        self._thread.start()

    def _pump(self):
        for line in self._proc.stdout:       # blocks in the OS, not in Python
            parts = line.split()
            if len(parts) != 3 or parts[0] != "PIDOG_DIST":
                continue                      # library chatter on stdout
            try:
                cm = float(parts[2])
            except ValueError:
                continue
            self._heard = time.monotonic()
            if not self._first:
                self._first = self._heard
            if cm == -2:
                continue          # one bad echo; keep the last good reading
            self._raw = cm
            self._value = cm if cm > 0 else None
            self._at = time.monotonic()

    def _fresh(self):
        return time.monotonic() - self._at < self.STALE_S

    @property
    def value(self):
        return self._value if self._fresh() else None

    @property
    def status(self):
        """ok | clear (no echo within ~3 m) | error (fault or no data)."""
        if not self._fresh():
            # error once a full second passes with no good reading, whether
            # the readings went bad or never got good after start-up
            if self._at or (self._first and
                            time.monotonic() - self._first > self.STALE_S):
                return "error"
            return "starting"
        return "ok" if self._raw > 0 else "clear"

    def close(self):
        try:
            self._proc.terminate()
            self._proc.wait(timeout=2)
        except Exception:
            try:
                self._proc.kill()
            except Exception:
                pass


class _DriveMixin:
    """Hold-to-drive plumbing shared by RealDog and MockDog. The Driver
    (drive.py) calls back into the dog through: lock, frame_count,
    segment_bounds, prepare, face_forward, blocked, yaw, play, square_up."""

    frame_count = CYCLE_FRAMES

    @property
    def direction(self):
        """What hold-to-drive is doing, for telemetry ('forward-left'), or None."""
        d = self._driver
        return d.label if (d is not None and d.active) else None

    @property
    def driving(self):
        return self._driver is not None and self._driver.active

    def drive(self, fwd, turn):
        """Set or renew the held control. Returns True if the intent changed."""
        if self._driver is None:
            return False
        changed = self._driver.command(fwd, turn)
        if changed and any(self._driver.intent):
            self._abort.clear()        # a fresh press after an earlier E-STOP
        return changed

    def set_direction(self, d):
        """Legacy single-key drive message."""
        return self.drive(*from_direction(d))

    def pop_events(self):
        return self._driver.pop_events() if self._driver is not None else []

    def segment_bounds(self, fb):
        return drive_segment_bounds(fb)

    def _start_driver(self):
        self._driver = Driver(self)
        self._driver.start()

    def _stop_driver(self):
        if self._driver is not None:
            self._driver.stop()
            self._driver = None

    def cancel_drive(self, reason):
        self._cancel_drive(reason)

    def _cancel_drive(self, reason):
        if self._driver is not None:
            self._driver.cancel(reason)

    def _settle_drive(self):
        if self._driver is not None:
            self._driver.settle()

    def _forget_pose(self, dirty=False):
        if self._driver is not None:
            self._driver.forget_pose(dirty)


class MockDog(_DriveMixin):
    """Hardware-free stand-in: same interface, fake telemetry."""

    def __init__(self):
        self.engaged = False
        self.posture = "lie"
        self.walk_speed = DEFAULT_WALK_SPEED
        self.progress = None          # (step, of) while stepping/turning
        self.head = [0, 0]  # yaw, pitch
        self.tilt = 0
        self._hushed = threading.Event()
        self.light = {"style": "monochromatic", "color": "black"}
        self.heading = 0.0
        self.drift = 0.0              # simulated veer, degrees per walk cycle
        self.lock = threading.RLock()
        self._driver = None
        self._abort = threading.Event()
        self._t0 = time.time()

    def engage(self):
        time.sleep(0.5)
        self.engaged = True
        self.posture = "stand"
        self.heading = 0.0
        self._abort.clear()
        self._start_driver()
        log.info("[mock] engaged, standing")

    # drive hooks (see _DriveMixin)
    def prepare(self):
        if self.posture != "stand":
            self.posture = "stand"
            return True
        return False

    def face_forward(self):
        self.head = [0, 0]

    def blocked(self):
        d = self._distance()
        return d if 0 < d < OBSTACLE_CM else None

    def yaw(self):
        return self.heading if self.engaged else None

    def play(self, fb, steer, a, b):
        frac = (b - a) / CYCLE_FRAMES
        # 4x faster than the dog, like step(), so tests stay quick
        interrupted = self._abort.wait(frac * seconds_per_step(self.walk_speed) / 4)
        self.heading += (steer * fb * 15.0 + self.drift) * frac
        return not interrupted

    def square_up(self):
        time.sleep(0.01)

    def reset_heading(self):
        self.heading = 0.0

    def turn_by(self, degrees):
        if not self.engaged:
            return False, "not engaged"
        degrees = max(-180.0, min(180.0, float(degrees)))
        self._cancel_drive("replaced by a turn")
        self._settle_drive()
        self._abort.clear()
        self.posture, self.head, self.tilt = "stand", [0, 0], 0
        target = self.heading + degrees
        steps = 0
        try:
            while abs(target - self.heading) > TURN_DONE_DEG and steps < MAX_TURN_STEPS:
                if self._abort.is_set():
                    return False, f"stopped by E-STOP after {steps} steps"
                self.progress = (steps + 1, None)
                self.heading += math.copysign(min(15.0, abs(target - self.heading)),
                                              target - self.heading)
                steps += 1
                self._abort.wait(seconds_per_step(self.walk_speed) / 4)
                if self._abort.is_set():
                    return False, f"stopped by E-STOP during step {steps}"
        finally:
            self.progress = None
        side = "right" if degrees > 0 else "left"
        return True, f"turned {side} {abs(degrees):.0f}° in {steps} steps"

    def standby(self):
        self.posture = "lying down"
        self._stop_driver()
        time.sleep(0.3)
        self.engaged = False
        self.posture = "lie"
        log.info("[mock] standby, lying down")

    def estop(self):
        self._cancel_drive("E-STOP")
        self._abort.set()
        log.info("[mock] EMERGENCY STOP")

    def set_speed(self, v):
        self.walk_speed = clamp_walk_speed(v)

    def _distance(self):
        return round(60 + 45 * math.sin((time.time() - self._t0) / 3), 1)

    def step(self, direction, count):
        if direction not in WALK_ACTIONS:
            return False, f"unknown direction: {direction}"
        count = max(1, min(MAX_STEPS, int(count)))
        self._cancel_drive("replaced by a step command")
        self._settle_drive()
        self._abort.clear()
        self.posture = "stand"
        if direction != "backward":
            self.head, self.tilt = [0, 0], 0
        try:
            for i in range(count):
                if self._abort.is_set():
                    return False, f"stopped by E-STOP after {i} of {count} steps"
                dist = self._distance()
                if direction != "backward" and 0 < dist < OBSTACLE_CM:
                    return False, f"blocked: obstacle at {dist:.0f} cm after {i} of {count} steps"
                self.progress = (i + 1, count)
                if direction in ("left", "right"):
                    self.heading += 15.0 if direction == "right" else -15.0
                # a step takes as long as it would on the dog, scaled down
                # 4x so the tests stay quick (1.5 s/step -> ~0.37 s)
                self._abort.wait(seconds_per_step(self.walk_speed) / 4)
                if self._abort.is_set():
                    return False, f"stopped by E-STOP during step {i + 1} of {count}"
        finally:
            self.progress = None
        return True, f"{direction} {count} step{'s' if count > 1 else ''}"

    def head_set(self, yaw, pitch):
        self.head, self.tilt = limit_head(self.posture, yaw, pitch), 0

    def head_tilt(self, degrees):
        self.tilt = limit_tilt(degrees)

    def scan(self, faces_since=lambda t: []):
        self._abort.clear()
        before, out = list(self.head), []
        for yaw in SCAN_YAWS:
            self.head = [yaw, 0]
            if self._abort.wait(0.15):
                return None
            cm = None if yaw == 0 else 80 + yaw      # clear ahead, close on the right
            out.append({"yaw": yaw, "cm": cm, "ok": True, "faces": faces_since(0)})
        self.head = before
        return out

    def hush(self):
        self._hushed.set()

    def sound(self, name):
        log.info("[mock] sound: %s", name)

    def action(self, name):
        if name not in ACTIONS:
            return f"unknown action: {name}"
        _label, pre, after, _does = ACTIONS[name]
        self._cancel_drive(f"replaced by action {name}")
        self._abort.clear()
        if pre != "none":
            self.posture = pre
        if self._abort.wait(1.0):
            return "stopped by E-STOP"
        self.posture = after or self.posture
        log.info("[mock] action: %s", name)
        return None

    def say(self, text):
        log.info("[mock] say: %s", text)
        self._hushed.clear()
        return not self._hushed.wait(min(4.0, 0.3 + 0.06 * len(text)))

    def set_light(self, style, color):
        style, color = normalize_light(style, color)
        self.light = {"style": style, "color": color}

    def telemetry(self):
        t = time.time() - self._t0
        volts = round(8.2 + 0.1 * math.sin(t / 10), 2)
        heard = int(t) % 7 == 0
        return {
            "engaged": self.engaged,
            "posture": self.posture,
            "driving": self.direction,
            "drive_elapsed_s": self._driver.elapsed if self._driver else None,
            "distance_cm": self._distance() if self.engaged else None,
            "distance_status": "ok" if self.engaged else None,
            "pitch": round(3 * math.sin(t / 2), 1) if self.engaged else None,
            "roll": round(2 * math.cos(t / 2), 1) if self.engaged else None,
            "upright": True if self.engaged else None,
            "accel_g": 1.0 if self.engaged else None,
            "touch": ("L" if int(t) % 11 == 0 else "none") if self.engaged else None,
            "sound_detected": heard if self.engaged else None,
            "sound_angle": (int(t * 37) % 360) if (self.engaged and heard) else None,
            "battery_v": volts,
            "battery_pct": battery_percent(volts),
            "cpu_temp": 47.0,
            "head": self.head,
            "tilt": self.tilt,
            "light": self.light,
            "heading": round(wrap180(self.heading), 1) if self.engaged else None,
            "imu_ok": True if self.engaged else None,
            "mock": True,
        }

    def close(self):
        self.standby()


class ActionStopped(Exception):
    """E-STOP arrived during a preset action."""


class _Stoppable:
    """The dog as preset actions see it. SunFounder's actions are long loops
    that keep queueing moves; E-STOP only empties the queue, so the next turn
    of the loop would move again. Here every move checks for E-STOP first."""
    MOVES = {"legs_move", "head_move", "head_move_raw", "tail_move", "do_action", "speak"}
    WAITS = {"wait_all_done", "wait_legs_done", "wait_head_done", "wait_tail_done"}

    def __init__(self, dog, abort):
        self._dog, self._abort = dog, abort

    def __getattr__(self, name):
        real = getattr(self._dog, name)
        if name not in self.MOVES and name not in self.WAITS:
            return real

        def call(*args, **kw):
            if self._abort.is_set():
                raise ActionStopped
            out = real(*args, **kw)
            if self._abort.is_set():        # E-STOP slipped in while queueing
                self._dog.body_stop()
                raise ActionStopped
            return out
        return call


class RealDog(_DriveMixin):
    """Drives the actual PiDog. All servo work is serialized through one lock so
    the gait loop, head moves and preset actions never fight over the legs."""

    def __init__(self):
        self.engaged = False
        self.posture = "lie"
        self.walk_speed = DEFAULT_WALK_SPEED
        self.progress = None          # (step, of) while stepping/turning
        self.head = [0, 0]
        self.tilt = 0
        self.light = {"style": "monochromatic", "color": "black"}
        self._dog = None
        self._servo_lock = threading.RLock()
        self.lock = self._servo_lock  # the drive thread serializes on it too
        self._driver = None
        self._abort = threading.Event()
        self._last_sound = {"angle": None, "at": 0.0}
        self._head_unknown = False
        self._gaits = GaitBank()
        self._tracker = None
        self._ranger = None          # our own ultrasonic reader (see DistanceReader)

    # -- lifecycle ---------------------------------------------------------
    def engage(self):
        if self.engaged:
            return
        _systemctl("stop", TAKEOVER_UNITS)  # borrow the body from any resident agent
        time.sleep(1.0 if TAKEOVER_UNITS else 0)
        try:
            from pidog import Pidog
            self._dog = Pidog()
            time.sleep(0.5)
            with self._servo_lock:
                self._dog.do_action("stand", speed=70)
                self._dog.wait_all_done()
        except Exception:
            # init failed: don't leave the body ownerless
            if self._dog:
                _close_pidog(self._dog)
                self._dog = None
            _systemctl("start", TAKEOVER_UNITS)
            raise
        self.posture = "stand"
        # the library calibrates the gyro offset during its first second;
        # by now (after standing up) that is done, so start integrating
        self._tracker = HeadingTracker(lambda: self._dog.gyroData, sign=GYRO_SIGN)
        time.sleep(0.5)  # let the stand-up wobble die out
        residual = self._tracker.calibrate(1.0)
        log.info("gyro yaw residual bias %.2f dps removed", residual)
        self._tracker.start()
        self._start_ranger()
        self.engaged = True
        self._abort.clear()
        self._start_driver()
        log.info("engaged: servos on, standing")

    def standby(self):
        if not self._dog:
            self.engaged = False
            return
        self.posture = "lying down"
        self._abort.set()
        self._stop_driver()
        with self._servo_lock:
            _close_pidog(self._dog)      # lies down; never raises
            self._dog = None
        # sensors go last, so a failure above never leaves the UI blind
        if self._tracker:
            self._tracker.stop()
            self._tracker = None
        if self._ranger:
            self._ranger.close()
            self._ranger = None
        self.engaged = False
        self.posture = "lie"
        self.light = {"style": "monochromatic", "color": "black"}
        log.info("standby: servos released")
        try:
            _systemctl("start", TAKEOVER_UNITS)  # hand the body back
        except Exception:
            log.exception("failed to restart resident agent units")

    def estop(self):
        """Out-of-band stop: callable from any thread, jumps the action queue."""
        self._cancel_drive("E-STOP")
        self._abort.set()
        self._head_unknown = True     # may have been halted part-way
        if not self._dog:
            return
        try:
            self._dog.body_stop()  # immediate halt of legs/head/tail queues
        except Exception:
            log.exception("estop body_stop failed")
        log.warning("EMERGENCY STOP")

    # -- drive hooks (see _DriveMixin) --------------------------------------
    def segment_bounds(self, fb):
        n = len(self._gaits.frames(fb, 0.0))
        if n == CYCLE_FRAMES:
            return drive_segment_bounds(fb)
        return [(0, n)]               # unknown gait layout: whole steps only

    def prepare(self):
        if self.posture != "stand":
            self._ensure_standing()
            return True
        return False

    def face_forward(self):
        self._face_forward()

    def blocked(self):
        return self._blocked("forward")

    def yaw(self):
        return self._heading()

    def play(self, fb, steer, a, b):
        if not self._dog:
            return False
        frames = self._gaits.frames(fb, steer)[a:b]
        self._dog.legs_move(frames, immediately=False, speed=self.walk_speed)
        self._dog.wait_legs_done()
        return not self._abort.is_set()

    def square_up(self):
        """Back to the gait's start pose after a mid-stride stop. One target
        frame: the servo driver interpolates there in ~0.2 s."""
        if not self._dog:
            return
        start = self._gaits.frames(1, 0.0)[-1]
        self._dog.legs_move([start], immediately=False, speed=SETTLE_SPEED)
        self._dog.wait_legs_done()

    # -- heading -------------------------------------------------------------
    def _heading(self):
        t = self._tracker
        return t.heading if (t and t.ok) else None

    def reset_heading(self):
        if self._tracker:
            self._tracker.reset()

    def _walk_step(self, direction, target):
        """Queue and finish ONE gait cycle. Forward/backward steer toward
        `target` heading (closed loop); left/right are the stock full arcs."""
        if direction in ("left", "right") or target is None:
            if direction in ("forward", "backward"):
                self._dog.do_action(WALK_ACTIONS[direction], step_count=1,
                                    speed=self.walk_speed)
            else:
                fb, steer = 1, (-1.0 if direction == "left" else 1.0)
                self._dog.legs_move(self._gaits.frames(fb, steer),
                                    immediately=False, speed=self.walk_speed)
        else:
            error = wrap180(target - self._heading())
            steer = steer_for_error(error)
            fb = 1 if direction == "forward" else -1
            if fb == -1:
                # walking backward, a shorter left stride swings the nose
                # right, so the correction flips sign
                steer = -steer
            self._dog.legs_move(self._gaits.frames(fb, steer),
                                immediately=False, speed=self.walk_speed)
        self._dog.wait_legs_done()

    def set_speed(self, v):
        self.walk_speed = clamp_walk_speed(v)

    BATTERY_HOLD_S = 10.0

    def _battery(self):
        """Battery volts, ignoring failed reads.

        robot_hat returns 0 V when an I2C read fails (its retry wrapper turns
        the error into False), which happens while servos load the bus. A
        2-cell pack can't read below ~6 V while the Pi runs on it, so a
        reading under 1 V is a failed read: hold the last good value."""
        try:
            from robot_hat.utils import get_battery_voltage
            v = float(get_battery_voltage())
        except Exception:
            v = 0.0
        now = time.monotonic()
        if v >= 1.0:
            self._batt_good = (round(v, 2), now)
            return round(v, 2)
        good = getattr(self, "_batt_good", None)
        if good and now - good[1] < self.BATTERY_HOLD_S:
            return good[0]
        return None

    def _start_ranger(self):
        """Use the library's ultrasonic reading if it is alive; otherwise
        stop its dead child process (it may still hold the pins) and read
        the sensor ourselves."""
        time.sleep(0.5)
        try:
            if float(self._dog.read_distance()) > 0:
                log.info("ultrasonic: using pidog's sensor process")
                return
        except Exception:
            pass
        proc = getattr(self._dog, "sensory_process", None)
        if proc is not None and proc.is_alive():
            proc.terminate()
            proc.join(timeout=2)
        try:
            self._ranger = DistanceReader()
            log.info("ultrasonic: pidog's reader is dead, using DistanceReader")
        except Exception:
            log.exception("ultrasonic unavailable — obstacle stop disabled")

    def _distance_status(self):
        if self._ranger is not None:
            return self._ranger.status
        try:
            d = float(self._dog.read_distance())
        except Exception:
            return "error"
        return "ok" if d > 0 else ("clear" if d == -1 else "error")

    def _distance(self):
        if self._ranger is not None:
            return self._ranger.value
        try:
            d = float(self._dog.read_distance())
        except Exception:
            return None
        return d if d > 0 else None

    def _blocked(self, direction):
        if direction == "backward":      # turning walks a forward arc: check too
            return None
        d = self._distance()
        return d if (d is not None and d < OBSTACLE_CM) else None

    def _ensure_standing(self):
        if self.posture != "stand":
            self._dog.do_action("stand", speed=70)
            self._dog.wait_all_done()
            self.posture = "stand"
            self._forget_pose()
            # sitting tips the head down 40 deg to look level; undo that, or
            # the distance sensor looks at the floor while walking
            self.head_set(*self.head)
            time.sleep(0.3)

    def _face_forward(self):
        """The ultrasonic sensor is in the head: before walking forward, point
        it where the body is going, or obstacle stop checks the wrong way."""
        if self._head_unknown or abs(self.head[0]) > 1 or abs(self.head[1]) > 1:
            self.head_set(0, 0)
            time.sleep(0.3)          # let a fresh distance reading arrive
            return True
        return False

    def step(self, direction, count):
        """Click-to-move: walk exactly `count` steps, then stop. Returns
        (ok, message). Forward checks the ultrasonic sensor before every step."""
        if not self._dog:
            return False, "not engaged"
        if direction not in WALK_ACTIONS:
            return False, f"unknown direction: {direction}"
        count = max(1, min(MAX_STEPS, int(count)))
        self._cancel_drive("replaced by a step command")
        self._abort.clear()
        target = self._heading() if direction in ("forward", "backward") else None
        with self._servo_lock:
            self._ensure_standing()
            self._settle_drive()
            centred = self._face_forward() if direction != "backward" else False
            try:
                for i in range(count):
                    if self._abort.is_set():
                        return False, f"stopped by E-STOP after {i} of {count} steps"
                    dist = self._blocked(direction)
                    if dist is not None:
                        return False, (f"blocked: obstacle at {dist:.0f} cm "
                                       f"after {i} of {count} steps")
                    self.progress = (i + 1, count)
                    self._walk_step(direction, target)
                    if self._abort.is_set():
                        # E-STOP cleared the frames mid-step: the step did
                        # not finish, so this must not report OK
                        self._forget_pose(dirty=True)
                        return False, f"stopped by E-STOP during step {i + 1} of {count}"
            finally:
                self.progress = None
        msg = f"{direction} {count} step{'s' if count > 1 else ''}"
        if direction == "forward" and self._distance_status() == "error":
            msg += " [distance sensor error: obstacle stop could not act]"
        if centred:
            msg += " (head centred first)"
        if target is not None:
            drift = wrap180(self._heading() - target)
            msg += f", heading held (off by {drift:+.0f}°)"
        elif direction in ("forward", "backward"):
            msg += " (gyro unavailable: no heading hold)"
        return True, msg

    def turn_by(self, degrees):
        """Turn by an angle using the gyro. PiDog has no turn-in-place gait,
        so this walks a forward arc: it moves ahead a little while turning."""
        if not self._dog:
            return False, "not engaged"
        if self._heading() is None:
            return False, "gyro unavailable — use Turn Left/Right steps instead"
        degrees = max(-180.0, min(180.0, float(degrees)))
        self._cancel_drive("replaced by a turn")
        self._abort.clear()
        start = self._heading()
        target = start + degrees
        steps = 0
        with self._servo_lock:
            self._ensure_standing()
            self._settle_drive()
            self._face_forward()
            try:
                while steps < MAX_TURN_STEPS:
                    error = wrap180(target - self._heading())
                    if abs(error) <= TURN_DONE_DEG:
                        break
                    if self._abort.is_set():
                        return False, f"stopped by E-STOP after {steps} steps"
                    dist = self._blocked("forward")
                    if dist is not None:
                        turned = wrap180(self._heading() - start)
                        return False, (f"blocked: obstacle at {dist:.0f} cm after "
                                       f"turning {turned:+.0f}°")
                    # full arc while far away, gentler as the target approaches
                    mag = 1.0 if abs(error) > 20 else max(0.5, abs(error) / 20)
                    steer = math.copysign(mag, error)
                    self.progress = (steps + 1, None)
                    self._dog.legs_move(self._gaits.frames(1, steer),
                                        immediately=False, speed=self.walk_speed)
                    self._dog.wait_legs_done()
                    steps += 1
                    if self._abort.is_set():
                        self._forget_pose(dirty=True)
                        turned = wrap180(self._heading() - start)
                        return False, (f"stopped by E-STOP during step {steps} "
                                       f"(turned {turned:+.0f}°)")
            finally:
                self.progress = None
        turned = wrap180(self._heading() - start)
        side = "right" if degrees > 0 else "left"
        ok = abs(wrap180(target - self._heading())) <= TURN_DONE_DEG * 2
        return ok, (f"turned {side}: {turned:+.0f}° of {degrees:+.0f}° "
                    f"in {steps} steps" + ("" if ok else " (step limit reached)"))

    # -- head ----------------------------------------------------------------
    def head_set(self, yaw, pitch, tilt=0):
        self.head, self.tilt = limit_head(self.posture, yaw, pitch), limit_tilt(tilt)
        yaw, pitch = self.head
        if not self._dog:
            return
        with self._servo_lock:
            self._dog.head_move([[yaw, self.tilt, pitch]],
                                pitch_comp=PITCH_COMP.get(self.posture, 0),
                                immediately=True, speed=80)
            self._dog.wait_head_done()
            self._head_unknown = False

    def head_tilt(self, degrees):
        """Sideways tilt; negative is left. The next head_set levels it."""
        self.head_set(*self.head, tilt=degrees)

    def scan(self, faces_since=lambda t: []):
        """Look left to right and measure at each stop. Returns a list of
        {yaw, cm (None = clear), ok, faces}, or None if E-STOP ended it."""
        before, out = list(self.head), []
        self._abort.clear()
        for yaw in SCAN_YAWS:
            if self._abort.is_set():
                return None
            self.head_set(yaw, 0)
            t = time.monotonic()
            # wait for an echo measured after the head came to rest
            while time.monotonic() - t < 0.8:
                if self._abort.wait(0.05):
                    self._head_unknown = True
                    return None
                if self._ranger is None or self._ranger._at > t + 0.15:
                    break
            status = self._distance_status()
            out.append({"yaw": yaw, "cm": self._distance(),
                        "ok": status in ("ok", "clear"), "faces": faces_since(t)})
        self.head_set(*before)
        return out

    # -- preset actions ------------------------------------------------------
    def action(self, name):
        if name not in ACTIONS:
            return f"unknown action: {name}"
        if not self._dog:
            return "not engaged"
        _label, pre, after, _does = ACTIONS[name]
        self._cancel_drive(f"replaced by action {name}")
        self._abort.clear()
        with self._servo_lock:
            d = _Stoppable(self._dog, self._abort)
            try:
                if pre != "none" and self.posture != pre:
                    d.do_action(pre, speed=70)
                    d.wait_all_done()
                    self.posture = pre
                self._run_action(d, name)
                d.wait_all_done()
                if name == "howling" and self.light:
                    self.set_light(**self.light)      # howling borrows the lights
                if after:
                    self.posture = after
                self._forget_pose()        # legs are in a preset pose now
                if name != "wag_tail":
                    # actions leave the head anywhere; the distance sensor is
                    # in it, so put it back where the page says it points
                    self.head_set(*self.head)
            except ActionStopped:
                self._head_unknown = True
                self._forget_pose()
                return "stopped by E-STOP"
        return None

    def _run_action(self, d, name):
        from pidog import preset_actions as p
        comp = PITCH_COMP.get(self.posture, 0)
        yrp = [self.head[0], 0, self.head[1]]

        def hold(seconds):
            if self._abort.wait(seconds):
                raise ActionStopped

        if name in ("sit", "stand", "lie"):
            d.do_action(name, speed=70)
        elif name == "stretch":
            d.do_action("stretch", speed=80)
        elif name == "doze_off":
            d.do_action("doze_off", speed=95)
        elif name == "wag_tail":
            d.do_action("wag_tail", step_count=5, speed=100)
        elif name == "bark":
            p.bark(d, yrp, pitch_comp=comp)
        elif name == "pant":
            p.pant(d, yrp, pitch_comp=comp)
        elif name == "shake_head":
            p.shake_head(d, [yrp[0], 0, yrp[2] + comp])
        elif name == "think":
            p.think(d, pitch_comp=comp)
            hold(1.0)
        elif name == "nod":
            # from the sitting pose the head can only dip 5 deg, which does not
            # read as a nod; start it higher
            p.nod(d, pitch_comp=-20)
        elif name in ("surprise", "alert", "fluster", "relax_neck"):
            getattr(p, name)(d, pitch_comp=comp)
        elif name == "twist_body":
            p.body_twisting(d)
        elif name == "bark_hard":
            p.attack_posture(d)
            p.bark_action(d, yrp, "single_bark_1")
            d.do_action("stand", speed=70)
        else:
            {"handshake": p.hand_shake, "high_five": p.high_five, "lick_hand": p.lick_hand,
             "scratch": p.scratch, "feet_shake": p.feet_shake, "howling": p.howling,
             "push_up": p.push_up}[name](d)
        if name == "alert":
            d.wait_all_done()
            d.do_action("sit", speed=70)

    # -- voice & lights ------------------------------------------------------
    def say(self, text):
        return speech.speak(text)

    def hush(self):
        speech.hush()

    def sound(self, name):
        if not self._dog:
            raise RuntimeError("not engaged")
        if self._dog.speak(SOUNDS[name]) is False:
            raise RuntimeError(f"the sound file {SOUNDS[name]} is missing")

    def set_light(self, style, color):
        if not self._dog:
            raise RuntimeError("not engaged")
        style, color = normalize_light(style, color)
        self._dog.rgb_strip.set_mode(style, color, bps=1, brightness=0.8)
        self.light = {"style": style, "color": color}

    # -- telemetry -----------------------------------------------------------
    def telemetry(self):
        data = {
            "engaged": self.engaged,
            "posture": self.posture,
            "driving": self.direction,
            "drive_elapsed_s": self._driver.elapsed if self._driver else None,
            "head": self.head,
            "tilt": self.tilt,
            "light": self.light,
            "cpu_temp": _cpu_temp(),
            "mock": False,
        }
        h = self._heading()
        data["heading"] = round(wrap180(h), 1) if h is not None else None
        data["imu_ok"] = bool(self._tracker and self._tracker.ok) if self.engaged else None
        volts = self._battery()
        if volts is not None:
            data["battery_v"] = volts
            data["battery_pct"] = battery_percent(volts)
        if self._dog:
            # each sensor independently: a missing peripheral shows "–" in the UI
            acc = getattr(self._dog, "accData", None)
            if acc and any(acc):
                pitch = round(float(getattr(self._dog, "pitch", 0.0)), 1)
                roll = round(float(getattr(self._dog, "roll", 0.0)), 1)
                data["pitch"], data["roll"] = pitch, roll
                data["upright"] = abs(pitch) < FALL_DEG and abs(roll) < FALL_DEG
                # total pull in g: 1.0 at rest whatever way the dog leans
                data["accel_g"] = round(math.sqrt(sum(float(a) ** 2 for a in acc)) / 16384, 2)
            data["distance_cm"] = (round(d, 1) if (d := self._distance()) is not None
                                   else None)
            data["distance_status"] = self._distance_status()
            try:
                t = self._dog.dual_touch.read()
                data["touch"] = t if t and t != "N" else "none"
            except Exception:
                pass
            try:
                ears = self._dog.ears
                if ears.isdetected():
                    angle = ears.read()
                    if angle is not None and angle >= 0:
                        self._last_sound = {"angle": int(angle), "at": time.time()}
                recent = time.time() - self._last_sound["at"] < 3.0
                data["sound_detected"] = recent
                data["sound_angle"] = self._last_sound["angle"] if recent else None
            except Exception:
                pass
        return data

    def close(self):
        try:
            self.standby()
        except Exception:
            log.exception("close failed")


def _cpu_temp():
    try:
        with open("/sys/class/thermal/thermal_zone0/temp") as f:
            return round(int(f.read().strip()) / 1000, 1)
    except OSError:
        return None


def get_dog():
    if os.environ.get("PIDOG_MOCK") == "1":
        log.info("PIDOG_MOCK=1 — using MockDog")
        return MockDog()
    return RealDog()
