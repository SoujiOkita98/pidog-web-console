"""Hold-to-drive: the lease (dead-man's switch), segments, mixing, latching,
and the server protocol around it."""
import os
import sys
import threading
import time

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["PIDOG_MOCK"] = "1"

import drive  # noqa: E402
from drive import CYCLE_FRAMES, Driver, segment_bounds  # noqa: E402
from test_console import engage, server, wait_for  # noqa: E402,F401


# ---- segments -----------------------------------------------------------

def test_forward_segments_end_after_each_rest():
    assert segment_bounds(1) == [(0, 12), (12, 24), (24, 36), (36, 49)]


def test_backward_segments_start_with_a_rest():
    assert segment_bounds(-1) == [(0, 6), (6, 18), (18, 30), (30, 42), (42, 49)]


def test_segments_tile_one_cycle():
    for fb in (1, -1):
        b = segment_bounds(fb)
        assert b[0][0] == 0 and b[-1][1] == CYCLE_FRAMES
        assert all(x[1] == y[0] for x, y in zip(b, b[1:]))


# ---- Driver against a fake body -------------------------------------------

class FakeBody:
    frame_count = CYCLE_FRAMES

    def __init__(self, seg_s=0.004):
        self.lock = threading.RLock()
        self.seg_s = seg_s
        self.plays = []            # (fb, steer, a, b)
        self.squares = 0
        self.obstacle = None
        self.heading = 0.0
        self.interrupt = threading.Event()

    def segment_bounds(self, fb):
        return segment_bounds(fb)

    def prepare(self):
        return False

    def face_forward(self):
        pass

    def blocked(self):
        return self.obstacle

    def yaw(self):
        return self.heading

    def play(self, fb, steer, a, b):
        self.plays.append((fb, steer, a, b))
        return not self.interrupt.wait(self.seg_s)

    def square_up(self):
        self.squares += 1


@pytest.fixture()
def drv():
    body = FakeBody()
    d = Driver(body)
    d.start()
    yield d, body
    d.stop()


def hold(d, fwd, turn, seconds):
    """Hold a control, renewing like the page does."""
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        d.command(fwd, turn)
        time.sleep(0.05)


def ends(d):
    return [e for e in d.events if e["kind"] == "end"]


def wait_until(pred, timeout=2.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return False


def test_holding_walks_past_the_click_limit(drv):
    d, body = drv
    hold(d, 1, 0, 0.6)
    assert len(body.plays) > 5 * 4            # more than 5 whole steps
    assert d.active and d.label == "forward"


def test_release_stops_within_one_segment(drv):
    d, body = drv
    hold(d, 1, 0, 0.2)
    d.command(0, 0)
    assert wait_until(lambda: not d.active)
    n = len(body.plays)
    time.sleep(0.1)
    assert len(body.plays) == n
    e = ends(d)[-1]
    assert e["ok"] and "released" in e["text"]


def test_lost_renewal_stops_and_latches(drv, monkeypatch):
    monkeypatch.setattr(drive, "DRIVE_LEASE_S", 0.15)
    d, body = drv
    d.command(1, 0)                           # pressed once, never renewed
    assert wait_until(lambda: not d.active, 1.0)
    e = ends(d)[-1]
    assert not e["ok"] and "control lost" in e["text"]
    # a renewal still in flight cannot restart it...
    assert d.command(1, 0) is False
    time.sleep(0.05)
    assert not d.active
    # ...only a release and a fresh press can
    d.command(0, 0)
    assert d.command(1, 0) is True
    assert wait_until(lambda: d.active)


def test_obstacle_stops_and_latches(drv):
    d, body = drv
    hold(d, 1, 0, 0.1)
    body.obstacle = 15.0
    assert wait_until(lambda: not d.active)
    e = ends(d)[-1]
    assert not e["ok"] and "obstacle at 15 cm" in e["text"]
    assert d.command(1, 0) is False           # latched until released


def test_obstacle_does_not_block_backing_away(drv):
    d, body = drv
    body.obstacle = 15.0
    hold(d, -1, 0, 0.2)
    assert body.plays and all(p[0] == -1 for p in body.plays)


def test_estop_mid_segment_squares_up_before_the_next_drive(drv):
    d, body = drv
    body.seg_s = 0.2
    d.command(1, 0)
    assert wait_until(lambda: body.plays)
    d.cancel("E-STOP")
    body.interrupt.set()
    assert wait_until(lambda: not d.active)
    e = ends(d)[-1]
    assert not e["ok"] and "E-STOP" in e["text"]
    assert d.dirty
    body.interrupt.clear()
    body.seg_s = 0.004
    d.command(0, 0)
    squares = body.squares
    hold(d, 1, 0, 0.1)
    assert body.squares > squares             # unknown pose fixed before walking


def test_turn_alone_is_a_full_arc_reached_smoothly(drv):
    d, body = drv
    hold(d, 0, -1, 0.15)
    steers = [p[1] for p in body.plays]
    assert steers[:3] == [-0.35, -0.7, -1.0]  # slew-limited, then full arc
    assert all(p[0] == 1 for p in body.plays)  # arcs walk forward


def test_forward_with_turn_curves_gently(drv):
    d, body = drv
    hold(d, 1, 1, 0.15)
    assert max(p[1] for p in body.plays) == pytest.approx(drive.DRIVE_STEER)


def test_backward_turn_flips_the_steer(drv):
    d, body = drv
    hold(d, -1, 1, 0.15)                      # nose right while reversing
    assert min(p[1] for p in body.plays) == pytest.approx(-drive.DRIVE_STEER)


def test_straight_drive_holds_heading(drv):
    d, body = drv
    hold(d, 1, 0, 0.05)
    body.heading = 6.0                        # veered 6° right
    n = len(body.plays)
    hold(d, 1, 0, 0.05)
    later = body.plays[n + 1:]
    assert len(later) >= 2 and all(p[1] < 0 for p in later)  # steering back left


def test_reversing_mid_stride_squares_up_first(drv):
    d, body = drv
    body.seg_s = 0.03
    d.command(1, 0)
    assert wait_until(lambda: d.phase != 0)
    d.command(0, 0)
    assert wait_until(lambda: not d.active)
    squares = body.squares
    hold(d, -1, 0, 0.1)
    assert body.squares > squares
    first_back = next(p for p in body.plays if p[0] == -1)
    assert first_back[2] == 0                 # backward starts at its cycle start


def test_idle_mid_stride_settles(drv, monkeypatch):
    monkeypatch.setattr(drive, "SETTLE_IDLE_S", 0.05)
    d, body = drv
    body.seg_s = 0.03
    d.command(1, 0)
    assert wait_until(lambda: d.phase != 0)
    d.command(0, 0)
    assert wait_until(lambda: d.phase == 0 and body.squares >= 1, 1.0)


# ---- server protocol (MockDog) ----------------------------------------------

def renew(ws, fwd, turn, seconds, log=None):
    """Hold like the page: drive every 0.25 s, ping every 0.5 s."""
    end, last_ping, last = time.time() + seconds, 0.0, 0.0
    msgs = []
    while time.time() < end:
        if time.time() - last >= 0.25:
            ws.send_json({"type": "drive", "fwd": fwd, "turn": turn})
            last = time.time()
        if time.time() - last_ping >= 0.5:
            ws.send_json({"type": "ping"})
            last_ping = time.time()
        msgs.append(ws.receive_json())
    return msgs


def test_server_hold_release_logs_one_drive(server):
    srv, client = server
    srv.dog._distance = lambda: 150.0         # open floor
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        msgs = renew(ws, 1, 0, 1.2)
        tele = [m for m in msgs if m.get("type") == "telemetry"]
        assert any(m["driving"] == "forward" for m in tele)
        ws.send_json({"type": "drive", "fwd": 0, "turn": 0})
        m = wait_for(ws, lambda m: m.get("type") == "log" and "drove forward" in m["msg"])
        assert m["msg"].startswith("OK:") and "released" in m["msg"]
        starts = [x for x in msgs if x.get("type") == "log" and "Driving forward" in x["msg"]]
        assert len(starts) == 1                # renewals don't spam the log


def test_server_stops_when_renewals_stop(server):
    srv, client = server
    srv.dog._distance = lambda: 150.0
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "drive", "fwd": 1, "turn": 0})   # never renewed
        m = wait_for(ws, lambda m: m.get("type") == "log" and "control lost" in m["msg"])
        assert m["msg"].startswith("FAILED:")


def test_server_refuses_drive_when_not_engaged(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "drive", "fwd": 1, "turn": 0})
        m = wait_for(ws, lambda m: m.get("type") == "log" and "drive refused" in m["msg"])
        assert "Engage first" in m["msg"]


def test_estop_while_driving_latches(server):
    srv, client = server
    srv.dog._distance = lambda: 150.0
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        renew(ws, 1, 0, 0.6)
        ws.send_json({"type": "estop"})
        wait_for(ws, lambda m: m.get("type") == "log" and "drive forward stopped" in m["msg"]
                 and "E-STOP" in m["msg"])
        msgs = renew(ws, 1, 0, 0.8)             # key still held: must not restart
        tele = [m for m in msgs if m.get("type") == "telemetry"]
        assert len(tele) >= 3 and all(m["driving"] is None for m in tele[2:])


def test_standby_timer_starts_at_zero(server):
    srv, client = server
    srv.dog._distance = lambda: 150.0
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 3})
        wait_for(ws, lambda m: m.get("type") == "state" and m["task"] is None
                 and m["last"]["at"] is not None, 10)
        time.sleep(1.0)
        ws.send_json({"type": "standby"})
        m = wait_for(ws, lambda m: m.get("type") == "state"
                     and (m["task"] or "").startswith("Standing by"))
        assert m["task_elapsed_s"] < 0.5        # not the previous command's start


def test_telemetry_carries_server_time(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        m = wait_for(ws, lambda m: m.get("type") == "telemetry")
        assert abs(m["server_time"] - time.time()) < 2


def test_a_held_drive_does_not_restart_after_another_command(server):
    """Hold W, click Sit, keep holding: the dog must not walk off afterwards."""
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "engage"})
        wait_for(ws, lambda m: m["type"] == "state" and m["engaged"] and m["task"] is None)
        hold = {"type": "drive", "fwd": -1, "turn": 0}
        ws.send_json(hold)
        time.sleep(0.3)
        assert srv.dog.driving
        ws.send_json({"type": "action", "name": "sit"})
        for _ in range(16):                      # renewals go on, through Sit and after
            ws.send_json(hold)
            ws.send_json({"type": "ping"})
            time.sleep(0.1)
        assert srv.body_task is None and not srv.dog.driving
        ws.send_json({"type": "drive", "fwd": 0, "turn": 0})
        ws.send_json(hold)                       # a new press works
        time.sleep(0.3)
        assert srv.dog.driving


def test_now_keeps_showing_standby_after_it_interrupts_a_walk(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "engage"})
        wait_for(ws, lambda m: m["type"] == "state" and m["engaged"] and m["task"] is None)
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        wait_for(ws, lambda m: m["type"] == "state" and m["task"])
        ws.send_json({"type": "standby"})
        wait_for(ws, lambda m: m["type"] == "state" and "Standing by" in (m["task"] or ""))
        while True:
            m = wait_for(ws, lambda m: m["type"] == "state")
            if not m["engaged"]:
                break
            assert "Standing by" in (m["task"] or ""), m["task"]


def test_a_silent_driver_hands_over_to_a_new_page(server):
    srv, client = server
    with client.websocket_connect("/ws") as old:
        assert wait_for(old, lambda m: m["type"] == "role")["role"] == "driver"
        srv.last_ping -= 6
        with client.websocket_connect("/ws") as new:
            assert wait_for(new, lambda m: m["type"] == "role")["role"] == "driver"
            assert wait_for(old, lambda m: m["type"] == "role")["role"] == "viewer"
