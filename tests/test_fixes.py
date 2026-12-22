"""Tests for the 2026-12-20 field fixes: battery glitch filter, ultrasonic
reader status, and a server stall not counting as heartbeat loss.

Run:  .venv/bin/python -m pytest -q tests
"""
import os
import subprocess
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["PIDOG_MOCK"] = "1"

import dog  # noqa: E402
from test_console import engage, server, wait_for  # noqa: E402,F401


# ---------------------------------------------------------------- battery
def _battery_with(monkeypatch, readings, clock):
    fake = types.ModuleType("robot_hat.utils")
    seq = iter(readings)
    fake.get_battery_voltage = lambda: next(seq)
    monkeypatch.setitem(sys.modules, "robot_hat", types.ModuleType("robot_hat"))
    monkeypatch.setitem(sys.modules, "robot_hat.utils", fake)
    monkeypatch.setattr(dog.time, "monotonic", lambda: clock[0])
    stub = types.SimpleNamespace(BATTERY_HOLD_S=dog.RealDog.BATTERY_HOLD_S)
    return lambda: dog.RealDog._battery(stub)


def test_battery_failed_read_holds_last_good(monkeypatch):
    clock = [100.0]
    read = _battery_with(monkeypatch, [8.45, 0.0, False, 8.41], clock)
    assert read() == 8.45
    clock[0] += 1
    assert read() == 8.45          # 0 V = failed I2C read, not an empty pack
    assert read() == 8.45          # robot_hat returns False on OSError
    assert read() == 8.41


def test_battery_failed_reads_expire(monkeypatch):
    clock = [100.0]
    read = _battery_with(monkeypatch, [8.4, 0.0], clock)
    assert read() == 8.4
    clock[0] += dog.RealDog.BATTERY_HOLD_S + 1
    assert read() is None          # too old to trust: show "—", never 0.00 V


def test_battery_never_seen_good(monkeypatch):
    read = _battery_with(monkeypatch, [0.0], [5.0])
    assert read() is None


# ------------------------------------------------------------- ultrasonic
def _reader(lines):
    r = object.__new__(dog.DistanceReader)
    r._value, r._raw, r._at, r._heard, r._first = None, None, 0.0, 0.0, 0.0
    r._proc = types.SimpleNamespace(stdout=iter(lines))
    r._pump()
    return r


def test_distance_reading_parsed_and_chatter_ignored():
    r = _reader(["robot_hat banner text\n", "PIDOG_DIST 1.0 55.4\n"])
    assert r.value == 55.4 and r.status == "ok"


def test_single_bad_echo_keeps_last_good():
    r = _reader(["PIDOG_DIST 1.0 42.0\n", "PIDOG_DIST 1.1 -2.0\n"])
    assert r.value == 42.0 and r.status == "ok"


def test_no_echo_means_clear_not_error():
    r = _reader(["PIDOG_DIST 1.0 42.0\n", "PIDOG_DIST 1.1 -1.0\n"])
    assert r.value is None and r.status == "clear"


def test_only_bad_echoes_for_a_second_is_error():
    r = _reader(["PIDOG_DIST 1.0 -2.0\n"] * 5)
    assert r.status == "starting"               # bad echoes, but < 1 s in
    r._first -= dog.DistanceReader.STALE_S + 0.1
    assert r.status == "error"                  # a full second, nothing good
    r = _reader(["PIDOG_DIST 1.0 30.0\n"])
    r._at -= dog.DistanceReader.STALE_S + 0.1   # last good reading too old
    assert r.value is None and r.status == "error"


def test_worker_script_is_valid_python():
    out = subprocess.run([sys.executable, "-m", "py_compile",
                          os.path.join(ROOT, "ultrasonic_worker.py")],
                         capture_output=True, text=True)
    assert out.returncode == 0, out.stderr


# ------------------------------------------------------------- watchdog
def test_server_stall_is_not_heartbeat_loss(server):
    """A CPU-starved server reads pings late; that must not e-stop the dog."""
    srv, client = server
    real = srv.broadcast
    stalled = []

    async def stalling_broadcast(msg):
        if msg.get("type") == "telemetry" and arm and not stalled:
            stalled.append(1)
            time.sleep(3.0)                     # block the event loop itself
        return await real(msg)

    arm = False
    srv.broadcast = stalling_broadcast
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        arm = True
        seen = []
        try:
            wait_for(ws, lambda m: seen.append(m) or False, timeout=6.0)
        except AssertionError:
            pass                                # ran the full window: expected
        assert stalled, "stall never happened"
        msgs = [m.get("msg", "") for m in seen if m.get("type") == "log"]
        assert not any("heartbeat lost" in t for t in msgs), msgs
        assert srv.dog.engaged


# ------------------------------------------------------------ deploy guard
def _guard(healthz_json):
    script = (
        "if printf '%s' \"$H\" | grep -q '\"engaged\":true'; then exit 1; fi; exit 0")
    return subprocess.run(["sh", "-c", script], env={"H": healthz_json}).returncode


def test_deploy_guard_matches_healthz():
    assert _guard('{"ok":true,"engaged":true,"clients":1}') == 1
    assert _guard('{"ok":true,"engaged":false,"clients":1}') == 0
    with open(os.path.join(ROOT, "deploy.sh")) as f:
        assert "grep -q '\"engaged\":true'" in f.read()


# ------------------------------------------- speed, progress, E-STOP, link
def test_speed_is_seconds_per_step_and_clamped(server):
    srv, client = server
    assert dog.seconds_per_step(98) == 1.5 and dog.seconds_per_step(90) == 5.3
    assert dog.seconds_per_step(70) == 15.0       # the 16 s field report
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "speed", "value": 70})
        m = wait_for(ws, lambda m: m.get("type") == "state" and m["speed"] != 98)
        assert m["speed"] == dog.WALK_SPEED_MIN and m["sec_per_step"] == 5.3
        ws.send_json({"type": "speed", "value": 200})
        m = wait_for(ws, lambda m: m.get("type") == "state" and m["speed"] == 98)
        assert m["sec_per_step"] == 1.5


def test_step_reports_eta_and_progress(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 3, "sent_at": time.time() * 1000})
        m = wait_for(ws, lambda m: m.get("type") == "state" and m["task"])
        assert m["task_eta_s"] == 4.5 and m["task_elapsed_s"] is not None
        t = wait_for(ws, lambda m: m.get("type") == "telemetry" and m.get("progress"))
        assert t["progress"][1] == 3 and 1 <= t["progress"][0] <= 3
        wait_for(ws, lambda m: m.get("type") == "state" and m["task"] is None)


def test_estop_during_the_only_step_is_not_ok(server):
    """The field bug: E-STOP mid-way through a single step still said OK."""
    srv, client = server
    srv.dog.set_speed(90)                          # slow step: ~1.3 s in the mock
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 1})
        wait_for(ws, lambda m: m.get("type") == "state" and m["task"])
        ws.send_json({"type": "estop", "sent_at": time.time() * 1000})
        m = wait_for(ws, lambda m: m.get("type") == "state" and m["task"] is None
                     and "stopped by E-STOP during step 1 of 1" in m["last"]["text"])
        assert m["last"]["ok"] is False


def test_late_estop_says_nothing_was_moving(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "estop", "sent_at": time.time() * 1000 - 1500})
        m = wait_for(ws, lambda m: m.get("type") == "log" and "E-STOP" in m["msg"])
        assert "nothing was moving" in m["msg"]
        assert "after the click" in m["msg"]       # click -> arrival delay shown


def test_idle_link_loss_warns_without_stopping(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        end, seen = time.time() + 4, []
        while time.time() < end:                  # no pings at all
            seen.append(ws.receive_json())
        logs = [m for m in seen if m.get("type") == "log"]
        assert any("while idle" in m["msg"] and m["level"] == "warn" for m in logs)
        assert not any("automatic stop" in m["msg"] for m in logs)
        # motion started while pings are still missing is still stopped
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        end = time.time() + 4
        while time.time() < end:
            m = ws.receive_json()
            if m.get("type") == "log" and "automatic stop" in m["msg"]:
                break
        else:
            raise AssertionError("watchdog did not stop motion on a dead link")
