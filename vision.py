"""Finds faces in the camera picture a few times a second.

Runs in the console process: the detector is native code that releases
Python's lock, and one look costs about 14 ms on the Pi 5.
"""
import logging
import os
import threading
import time

log = logging.getLogger("pidog-console")

LOOKS_PER_S = float(os.environ.get("PIDOG_FACES_PER_S", "4"))   # 0 = off
FRESH_S = 1.5
# what the camera sees left-right and up-down, in degrees (OV5647 lens)
FOV_H, FOV_V = (float(v) for v in os.environ.get("PIDOG_CAMERA_FOV", "54,41").split(","))


def aim(head, x, y):
    """Head (yaw, pitch) that puts picture point x, y (0..1) in the centre.
    Positive yaw is left, positive pitch is up."""
    return head[0] + (0.5 - x) * FOV_H, head[1] + (0.5 - y) * FOV_V


def where(face):
    side = "left" if face["x"] < 0.38 else "right" if face["x"] > 0.62 else "centre"
    size = "near" if face["h"] > 0.35 else "far" if face["h"] < 0.12 else "mid-distance"
    return f"{side}, {size}"


class FaceWatcher:
    def __init__(self, get_frame, wanted, following=lambda: False):
        self._get_frame, self._wanted, self._following = get_frame, wanted, following
        self._faces, self._at = [], 0.0
        self.status = "off" if LOOKS_PER_S <= 0 else "starting"

    def start(self):
        if LOOKS_PER_S > 0:
            threading.Thread(target=self._run, daemon=True, name="faces").start()

    @property
    def at(self):
        """When the last picture was examined (monotonic seconds)."""
        return self._at

    @property
    def faces(self):
        """Faces seen just now, nearest first: x, y = centre, w, h; all 0..1."""
        return self._faces if time.monotonic() - self._at < FRESH_S else []

    def _run(self):
        try:
            import cv2
            import mediapipe as mp
            finder = mp.solutions.face_detection.FaceDetection(
                model_selection=1, min_detection_confidence=0.6)
        except Exception as e:
            self.status = "unavailable"
            log.warning("face detection unavailable: %s", e)
            return
        last = None
        while True:
            t0 = time.monotonic()
            wanted = self._wanted()
            frame = self._get_frame() if wanted else None
            if wanted and frame is None:
                self.status = "no camera"
            elif hasattr(frame, "shape") and frame is not last:
                last = frame
                try:
                    found = finder.process(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)).detections
                    self._faces = self._tidy(found or [])
                    self._at = time.monotonic()
                    self.status = "ok"
                except Exception:
                    self.status = "error"
                    log.exception("face detection failed")
                    time.sleep(5)
            rate = max(LOOKS_PER_S, 10) if self._following() else LOOKS_PER_S
            time.sleep(max(0.05, 1 / rate - (time.monotonic() - t0)))

    @staticmethod
    def _tidy(found):
        out = []
        for d in found:
            b = d.location_data.relative_bounding_box
            out.append({"x": round(b.xmin + b.width / 2, 3), "y": round(b.ymin + b.height / 2, 3),
                        "w": round(b.width, 3), "h": round(b.height, 3)})
        return sorted(out, key=lambda f: -f["w"] * f["h"])[:5]


class Follower:
    """Decides how to turn the head so it stays on the nearest face.

    Each correction waits for a picture taken after the head came to rest:
    aiming from an older picture overshoots and makes the head swing.
    """
    DEADBAND = 5.0       # degrees; smaller errors are left alone
    GAIN = 0.7           # part of the error corrected at once
    SETTLE_S = 0.3       # camera and detector delay after a head move

    def __init__(self):
        self.on = False
        self.moved_at = -99.0

    def target(self, head, faces, seen_at):
        """New (yaw, pitch), or None when there is nothing to correct."""
        if not (self.on and faces) or seen_at < self.moved_at + self.SETTLE_S:
            return None
        yaw, pitch = aim(head, faces[0]["x"], faces[0]["y"])
        dy, dp = yaw - head[0], pitch - head[1]
        if abs(dy) < self.DEADBAND and abs(dp) < self.DEADBAND:
            return None
        return head[0] + self.GAIN * dy, head[1] + self.GAIN * dp


class MockFaces:
    """One pretend person who stands still in the room, slightly to the right,
    so turning the head moves the face in the picture as it would for real."""
    status = "ok"
    YAW, PITCH = -10.8, 4.1

    def __init__(self, head=lambda: (0, 0)):
        self._head = head

    @property
    def at(self):
        return time.monotonic()

    @property
    def faces(self):
        yaw, pitch = self._head()
        x, y = 0.5 - (self.YAW - yaw) / FOV_H, 0.5 - (self.PITCH - pitch) / FOV_V
        return [{"x": round(x, 3), "y": round(y, 3), "w": 0.16, "h": 0.24}] \
            if 0 <= x <= 1 and 0 <= y <= 1 else []

    def start(self):
        pass
