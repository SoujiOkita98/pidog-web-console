"""Hold-to-drive: the dog walks for as long as a person holds a control.

Safety model: a dead-man's switch
---------------------------------
A held control is a *lease*. The page renews it every DRIVE_RENEW_S while the
key or button is down, and the dog walks only while the lease is fresh.
Release sends an explicit stop, but a lost release message, a frozen tab or a
dropped link all end the same way: the lease runs out and the dog stops.

After any stop that was not a release (lease lost, obstacle, E-STOP, another
command), the drive is *latched off* until the control is released. A renewal
that was already in flight, or a key still held down, can never restart it.

Responsiveness: segments instead of whole steps
-----------------------------------------------
One walk step is 49 frames (~1.5 s at Normal). PiDog's walk moves the legs in
8 sections: a leg swings, then all four feet rest on the ground, then the next
leg swings. The cycle is cut after each rest section, so each segment is one
leg's swing plus its rest (~0.36 s), and a segment always ends with all four
feet down. Intent, obstacle distance and heading are re-read between segments,
so the dog answers a release or a turn within one segment, and a stop always
leaves it standing on four feet.

A stop mid-cycle leaves the legs part-way through a stride. Resuming continues
from there. After SETTLE_IDLE_S without driving, or before any other command,
the legs are brought back to the gait's start pose ("square up").
"""
import collections
import threading
import time

from gait import steer_for_error, wrap180

DRIVE_LEASE_S = 1.0     # a held control must be renewed within this long
DRIVE_RENEW_S = 0.25    # the page renews this often while held
DRIVE_STEER = 0.6       # curve strength when walking with a turn held (1 = full arc)
STEER_SLEW = 0.35       # most steer may change per segment: smooth, no lurches
SETTLE_IDLE_S = 1.0     # square up the stance after this long without driving

# pidog.walk.Walk's structure (checked against the library on the Pi)
SECTION_COUNT = 8
STEP_COUNT = 6
LEG_ORDER = (1, 0, 4, 0, 2, 0, 3, 0)    # 0 = a rest section, all feet down
CYCLE_FRAMES = SECTION_COUNT * STEP_COUNT + 1   # the library appends the start pose


def unit(v):
    """Clamp a control value to -1, 0 or 1."""
    try:
        v = float(v)
    except (TypeError, ValueError):
        return 0
    return 1 if v > 0.5 else -1 if v < -0.5 else 0


def from_direction(d):
    """Legacy single-direction drive messages -> (fwd, turn)."""
    return {"forward": (1, 0), "backward": (-1, 0),
            "left": (0, -1), "right": (0, 1)}.get(d, (0, 0))


def label(fwd, turn):
    if not fwd and not turn:
        return None
    if not fwd:
        return "turning left" if turn < 0 else "turning right"
    base = "forward" if fwd > 0 else "backward"
    return base if not turn else f"{base}-{'left' if turn < 0 else 'right'}"


def segment_bounds(fb):
    """(start, end) frame slices of one walk cycle, cut after every rest
    section (all four feet down). Forward: 4 segments of 12-13 frames.
    Backward plays the sections in reverse, so it starts with a rest:
    a short first segment, then swing+rest pairs."""
    cuts = []
    for s in range(SECTION_COUNT):
        raised = LEG_ORDER[s] if fb == 1 else LEG_ORDER[SECTION_COUNT - s - 1]
        if raised == 0:
            cuts.append((s + 1) * STEP_COUNT)
    if cuts and cuts[-1] == CYCLE_FRAMES - 1:
        cuts[-1] = CYCLE_FRAMES          # fold the final start pose into the last cut
    if not cuts or cuts[-1] != CYCLE_FRAMES:
        cuts.append(CYCLE_FRAMES)
    bounds, a = [], 0
    for c in cuts:
        bounds.append((a, c))
        a = c
    return bounds


class Driver:
    """Runs hold-to-drive on its own thread. `body` provides the hardware:

    lock                 RLock serializing all servo work
    frame_count          frames in one walk cycle (49)
    segment_bounds(fb)   segment slices for a direction
    prepare()            stand up if needed; True if the legs moved to a start pose
    face_forward()       point the head (and its distance sensor) ahead
    blocked()            cm to an obstacle closer than the stop distance, else None
    yaw()                gyro heading in degrees, or None
    play(fb, steer, a, b)  play frames a..b of a cycle; False if interrupted
    square_up()          bring the legs back to the gait's start pose
    """

    def __init__(self, body, clock=time.monotonic):
        self.body = body
        self.clock = clock
        self.events = collections.deque(maxlen=50)
        self.phase = 0            # next frame index in the walk cycle
        self.phase_fb = 1
        self.dirty = False        # legs in an unknown pose (interrupted mid-segment)
        self.steer = 0.0
        self.hold_target = None
        self._lock = threading.Lock()
        self._fwd = self._turn = 0
        self._lease_until = 0.0
        self._latched = None      # why the drive was cut; cleared by a release
        self._end_reason = None
        self._session = None
        self._last_move = 0.0
        self._quit = threading.Event()
        self._thread = None

    # -- control ----------------------------------------------------------
    def command(self, fwd, turn):
        """Set or renew the held control. Returns True if the intent changed."""
        fwd, turn = unit(fwd), unit(turn)
        with self._lock:
            if not fwd and not turn:
                changed = bool(self._fwd or self._turn)
                if changed:
                    self._end_reason = "released"
                self._fwd = self._turn = 0
                self._latched = None
                return changed
            if self._latched:
                return False
            changed = (fwd, turn) != (self._fwd, self._turn)
            self._fwd, self._turn = fwd, turn
            self._lease_until = self.clock() + DRIVE_LEASE_S
            return changed

    def cancel(self, reason):
        """Stop driving now (E-STOP, another command). Latched until release."""
        with self._lock:
            if self._fwd or self._turn or self._session is not None:
                self._latched = reason
                self._end_reason = reason
            self._fwd = self._turn = 0

    @property
    def intent(self):
        with self._lock:
            return self._fwd, self._turn

    @property
    def active(self):
        return self._session is not None or any(self.intent)

    @property
    def label(self):
        s = self._session
        return s["label"] if s else label(*self.intent)

    @property
    def elapsed(self):
        s = self._session
        return round(self.clock() - s["t0"], 1) if s else None

    def pop_events(self):
        out = []
        while self.events:
            out.append(self.events.popleft())
        return out

    # -- thread -----------------------------------------------------------
    def start(self):
        self._quit.clear()
        self._thread = threading.Thread(target=self._run, daemon=True, name="drive")
        self._thread.start()

    def stop(self, timeout=3.0):
        self.cancel("standby")
        self._quit.set()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def _current(self):
        with self._lock:
            if (self._fwd or self._turn) and self.clock() > self._lease_until:
                reason = (f"control lost: not renewed for {DRIVE_LEASE_S:.1f} s "
                          "(release not received, tab frozen or link down)")
                self._latched = self._end_reason = reason
                self._fwd = self._turn = 0
            return self._fwd, self._turn

    def _run(self):
        while not self._quit.is_set():
            fwd, turn = self._current()
            if fwd or turn:
                if self._session is None:
                    self._begin(fwd, turn)
                else:
                    self._relabel(fwd, turn)
                reason = self._segment(fwd, turn)
                if reason:
                    with self._lock:
                        self._latched = reason
                        self._end_reason = None
                        self._fwd = self._turn = 0
                    self._end(reason)
                continue
            if self._session is not None:
                with self._lock:
                    reason, self._end_reason = self._end_reason or "released", None
                self._end(reason)
            if ((self.phase or self.dirty)
                    and self.clock() - self._last_move > SETTLE_IDLE_S):
                self.settle()
            time.sleep(0.02)
        if self._session is not None:      # standby while driving
            with self._lock:
                reason, self._end_reason = self._end_reason or "standby", None
            self._end(reason)

    # -- walking ----------------------------------------------------------
    def settle(self):
        """Square up the legs if they are mid-stride or in an unknown pose."""
        with self.body.lock:
            if self.phase or self.dirty:
                self.body.square_up()
            self.phase, self.dirty, self.steer = 0, False, 0.0

    def forget_pose(self, dirty=False):
        """Another command moved the legs: to a known start pose, or (dirty)
        to an unknown one."""
        with self.body.lock:
            self.phase, self.dirty, self.steer = 0, dirty, 0.0

    def _next_bounds(self, fb):
        bounds = self.body.segment_bounds(fb)
        for a, b in bounds:
            if a == self.phase:
                return a, b
        self.settle()
        return bounds[0]

    def _segment(self, fwd, turn):
        fb = -1 if fwd < 0 else 1          # a turn on its own walks a forward arc
        if self.dirty or (self.phase and fb != self.phase_fb):
            self.settle()                  # a reversal starts from the start pose
        with self.body.lock:
            if self.body.prepare():
                self.phase, self.dirty, self.steer = 0, False, 0.0
            if fb == 1:
                self.body.face_forward()
                dist = self.body.blocked()
                if dist is not None:
                    return f"obstacle at {dist:.0f} cm"
            heading = self.body.yaw()
            if fwd and not turn:
                if self.hold_target is None:
                    self.hold_target = heading
                right = 0.0
                if heading is not None and self.hold_target is not None:
                    right = steer_for_error(wrap180(self.hold_target - heading))
            else:
                self.hold_target = None
                right = turn * (DRIVE_STEER if fwd else 1.0)
            # walking backward, a shorter left stride swings the nose right
            want = right if fb == 1 else -right
            self.steer += max(-STEER_SLEW, min(STEER_SLEW, want - self.steer))
            self.steer = round(self.steer, 3)
            a, b = self._next_bounds(fb)
            if not any(self.intent):
                return None                # released or cancelled meanwhile
            ok = self.body.play(fb, self.steer, a, b)
            self.phase_fb = fb
            self._last_move = self.clock()
            if not ok:
                self.dirty = True
                with self._lock:
                    return self._latched or self._end_reason or "interrupted"
            self.phase = 0 if b >= self.body.frame_count else b
            self._session["frames"] += b - a
        return None

    # -- session log --------------------------------------------------------
    def _begin(self, fwd, turn):
        name = label(fwd, turn)
        self.hold_target = None
        with self._lock:
            self._end_reason = None
        self._session = {"t0": self.clock(), "frames": 0, "label": name,
                         "path": [name]}
        self.events.append({"kind": "start", "text": f"Driving {name} (hold)"})

    def _relabel(self, fwd, turn):
        name = label(fwd, turn)
        s = self._session
        if name != s["label"]:
            s["label"] = name
            s["path"].append(name)

    def _end(self, reason):
        s, self._session = self._session, None
        if s is None:
            return
        dur = self.clock() - s["t0"]
        steps = s["frames"] / self.body.frame_count
        path = " → ".join(s["path"][-6:])
        if reason == "released":
            text = f"drove {path} for {dur:.1f} s (~{steps:.1f} steps), released"
            heading = self.body.yaw()
            if s["label"] in ("forward", "backward") and heading is not None \
                    and self.hold_target is not None:
                text += f", heading held (off by {wrap180(heading - self.hold_target):+.0f}°)"
            self.events.append({"kind": "end", "ok": True, "text": text})
        else:
            text = (f"drive {path} stopped after {dur:.1f} s (~{steps:.1f} steps): "
                    f"{reason} — release, then press again to drive")
            self.events.append({"kind": "end", "ok": False, "text": text})
