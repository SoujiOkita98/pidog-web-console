"""Turns raw readings into short sentences: "Touched: back of the head".

Readings flicker by in 0.2 s; an agent that looks at the screen every few
seconds would miss them. These lines stay on the page with their time.
"""
from collections import deque

from vision import where

# the two pads sit one behind the other on the head, not side by side
TOUCH = {"L": "back of the head", "R": "front of the head",
         "LS": "stroked from back to front", "RS": "stroked from front to back"}
SIDES = ("ahead", "front right", "right", "back right", "behind",
         "back left", "left", "front left")
QUIET_S = 1.5        # its own motors and voice make noise and jolts
JOLT_G = 0.2
FACE_HOLD_S = 1.0    # a face must stay (or stay away) this long to count
CLOSE_CM = 20.0


def side(angle):
    return SIDES[round((angle % 360) / 45) % 8]


class Senses:
    def __init__(self):
        self.events = deque(maxlen=12)
        self.last_sound = None               # (angle, time)
        self._touch = "none"
        self._sound = None
        self._told = (0, -99.0)              # last sound written down
        self._close = self._fallen = False
        self._faces = 0
        self._faces_new = (0, 0.0)
        self._busy_at = -99.0
        self._jolt_at = -99.0

    def update(self, tel, faces, busy, t):
        """Returns the new sentences for this set of readings."""
        out = []
        if busy:
            self._busy_at = t
        quiet = t - self._busy_at > QUIET_S

        touch = tel.get("touch") or "none"
        if touch != "none" and touch != self._touch:
            out.append(f"Touched: {TOUCH.get(touch, touch)}")
        self._touch = touch

        angle = tel.get("sound_angle") if tel.get("sound_detected") else None
        if angle is not None and angle != self._sound and quiet:
            # a steady noise must not push everything else off the list
            moved = abs((angle - self._told[0] + 180) % 360 - 180) > 45
            if t - self._told[1] > 4.0 or (moved and t - self._told[1] > 1.0):
                out.append(f"Heard a sound: {angle}°, {side(angle)}")
                self._told = (angle, t)
            self.last_sound = (angle, t)
        self._sound = angle

        n = len(faces)
        if n != self._faces_new[0]:
            self._faces_new = (n, t)
        if n != self._faces and t - self._faces_new[1] >= FACE_HOLD_S:
            self._faces = n
            out.append("No face in view" if n == 0 else
                       f"{n} face{'s' if n > 1 else ''} in view: nearest {where(faces[0])}")

        cm = tel.get("distance_cm")
        close = cm is not None and cm < CLOSE_CM
        if close and not self._close:
            out.append(f"Something close ahead: {cm:.0f} cm")
        self._close = close

        fallen = tel.get("upright") is False
        if fallen and not self._fallen:
            out.append("Fallen over")
        self._fallen = fallen

        g = tel.get("accel_g")
        if g is not None and quiet and abs(g - 1.0) > JOLT_G and t - self._jolt_at > 3.0:
            self._jolt_at = t
            out.append("Picked up or bumped")
        return out
