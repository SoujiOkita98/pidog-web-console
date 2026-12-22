"""Lighter camera stream.

vilib sends ~30 frames/s at JPEG quality 95 (~77 KB each, ~18 Mbit/s). On a
busy Wi-Fi that is more than the Pi can send, so old frames queue up: the
picture runs late, and the control link shares the same jammed queue.

This stream sends smaller frames less often, and the server keeps its send
buffers small. A slow network then blocks the generator instead of building a
backlog, and the next frame it sends is always the newest one.
"""
import asyncio
import os
import socket
import time

FPS = float(os.environ.get("PIDOG_VIDEO_FPS", "12"))
QUALITY = int(os.environ.get("PIDOG_VIDEO_QUALITY", "70"))
SEND_BUFFER = 32 * 1024  # bytes; Linux doubles it, so about two frames


class Camera:
    """Is the camera delivering? vilib keeps serving its last picture for ever
    after the camera dies, so a frozen picture looks live unless someone checks
    that new ones arrive."""
    STALE_S = 3.0

    def __init__(self, get_frame=None, status="starting", clock=time.monotonic):
        self.get_frame, self.status, self._clock = get_frame, status, clock
        self._last, self._at = None, clock()

    def look(self):
        """Call a few times a second. Returns True when the status changed."""
        if self.get_frame is None:
            return False
        before, frame = self.status, self.get_frame()
        if hasattr(frame, "shape") and frame is not self._last:
            self._last, self._at, self.status = frame, self._clock(), "ok"
        elif self._clock() - self._at > self.STALE_S:
            self.status = "stopped"
        return self.status != before

    def frame(self):
        """The current picture, or None when there is no working camera."""
        return self.get_frame() if self.get_frame and self.status in ("ok", "starting") else None


def limit_backlog(sock, size=SEND_BUFFER):
    if sock is not None:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, size)


def jpeg(frame):
    """The picture as JPEG bytes, b"" while there is no first picture yet, or
    None when the camera is gone."""
    if frame is None:
        return None
    if not hasattr(frame, "shape"):
        return b""
    import cv2
    return cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, QUALITY])[1].tobytes()


async def stream(get_jpeg, fps=FPS, clock=time.monotonic, sleep=asyncio.sleep):
    """Multipart JPEG parts, at most `fps` a second. The closing boundary goes
    out with each frame, so the browser shows it without waiting for the next."""
    period = 1.0 / fps
    yield b"--frame\r\n"
    while True:
        started = clock()
        data = await asyncio.to_thread(get_jpeg)     # encoding must not hold up control
        if data is None:
            return
        if data:
            yield (b"Content-Type: image/jpeg\r\nContent-Length: "
                   + str(len(data)).encode() + b"\r\n\r\n" + data + b"\r\n--frame\r\n")
        await sleep(max(0.0, period - (clock() - started)))
