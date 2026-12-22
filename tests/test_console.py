"""End-to-end tests of the console protocol against MockDog.

Run:  .venv/bin/python -m pytest -q tests
"""
import importlib
import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ["PIDOG_MOCK"] = "1"


@pytest.fixture()
def server():
    import server as srv
    srv = importlib.reload(srv)          # fresh app, fresh MockDog, fresh globals
    with TestClient(srv.app) as client:
        yield srv, client


def wait_for(ws, pred, timeout=10.0):
    """Read messages until pred(msg) is true. Telemetry arrives at 5 Hz, so
    the loop always gets a chance to check the deadline."""
    end = time.time() + timeout
    last_ping = 0.0
    while time.time() < end:
        if time.time() - last_ping > 0.5:        # keep the heartbeat watchdog fed
            ws.send_json({"type": "ping"})
            last_ping = time.time()
        msg = ws.receive_json()
        if pred(msg):
            return msg
    raise AssertionError("timed out waiting for message")


def last_state(ws, pred, timeout=10.0):
    return wait_for(ws, lambda m: m.get("type") == "state" and pred(m), timeout)


def settled(m):
    return m["task"] is None and m["last"]["at"] is not None


def engage(ws):
    ws.send_json({"type": "engage"})
    last_state(ws, lambda m: m["engaged"] and m["task"] is None)


def test_healthz(server):
    _, client = server
    r = client.get("/healthz").json()
    assert r["ok"] and r["mock"] and r["engaged"] is False


def test_index_and_guide_served(server):
    _, client = server
    assert client.get("/").status_code == 200
    assert client.get("/guide.html").status_code == 200
    assert client.get("/app.js").headers["cache-control"] == "no-cache"


def test_changed_files_get_new_addresses(server, tmp_path, monkeypatch):
    """A browser once paired the new page with its old style.css."""
    import re
    import shutil
    srv, client = server
    shutil.copytree(srv.STATIC, tmp_path / "static")
    monkeypatch.setattr(srv, "STATIC", tmp_path / "static")
    links = lambda: re.findall(r'="(/[^"]+\?v=\w+)"', client.get("/").text)
    before = links()
    assert [x.split("?")[0] for x in before] == ["/style.css", "/guide.html", "/vendor/anime.min.js", "/app.js"]
    assert all(client.get(x).status_code == 200 for x in before)
    (tmp_path / "static/style.css").write_text("body{}")
    after = links()
    assert after[0] != before[0] and after[1:] == before[1:]


def test_first_client_drives_second_watches(server):
    _, client = server
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        assert wait_for(a, lambda m: m["type"] == "role")["role"] == "driver"
        assert wait_for(b, lambda m: m["type"] == "role")["role"] == "viewer"
        b.send_json({"type": "engage"})           # viewer commands are ignored
        time.sleep(1.0)
        assert client.get("/healthz").json()["engaged"] is False


def test_viewer_can_estop(server):
    _, client = server
    with client.websocket_connect("/ws") as a, client.websocket_connect("/ws") as b:
        wait_for(b, lambda m: m["type"] == "role")
        engage(a)
        a.send_json({"type": "step", "dir": "backward", "count": 5})
        last_state(a, lambda m: m["task"] is not None)
        b.send_json({"type": "estop"})
        m = last_state(a, lambda m: m["task"] is None and "E-STOP" in m["last"]["text"])
        assert m["last"]["ok"] is False


def test_movement_requires_engage(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "step", "dir": "forward", "count": 1})
        m = last_state(ws, settled)
        assert m["last"]["ok"] is False and "Engage first" in m["last"]["text"]


def test_step_reports_task_then_result(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 3})
        busy = last_state(ws, lambda m: m["task"] is not None)
        assert "backward 3 steps" in busy["task"]
        done = last_state(ws, settled)
        assert done["last"]["ok"] is True and "backward 3 steps" in done["last"]["text"]


def test_step_count_is_clamped(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 99})
        busy = last_state(ws, lambda m: m["task"] is not None)
        assert "5 steps" in busy["task"]


def test_busy_rejects_instead_of_queueing(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        last_state(ws, lambda m: m["task"] is not None)
        ws.send_json({"type": "action", "name": "sit"})
        rej = last_state(ws, lambda m: m["last"]["ok"] is False)
        assert "busy" in rej["last"]["text"]


def test_estop_interrupts_a_walk(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        last_state(ws, lambda m: m["task"] is not None)
        ws.send_json({"type": "estop"})
        m = last_state(ws, lambda m: m["task"] is None
                       and "stopped by E-STOP" in m["last"]["text"])
        assert m["last"]["ok"] is False


def test_turn_by_angle_moves_heading_and_reset(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "turn", "degrees": -90})
        done = last_state(ws, settled, timeout=15)
        assert done["last"]["ok"] and "left" in done["last"]["text"]
        t = wait_for(ws, lambda m: m["type"] == "telemetry")
        assert abs(t["heading"] - (-90)) <= 6
        ws.send_json({"type": "reset_heading"})
        wait_for(ws, lambda m: m["type"] == "telemetry" and abs(m["heading"]) < 0.5)


def test_say_works_in_standby(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "say", "text": "Hello, I am a dog"})
        speaking = last_state(ws, lambda m: m["speech"] is not None)
        assert "Hello" in speaking["speech"]
        done = last_state(ws, lambda m: m["speech"] is None and m["last"]["ok"])
        assert "said" in done["last"]["text"]


def test_lights_validate_and_apply(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "light", "style": "disco", "color": "red"})
        bad = last_state(ws, lambda m: m["last"]["ok"] is False)
        assert "invalid light" in bad["last"]["text"]
        ws.send_json({"type": "light", "style": "breath", "color": "blue"})
        last_state(ws, lambda m: m["last"]["ok"] is True and "blue" in m["last"]["text"])
        t = wait_for(ws, lambda m: m["type"] == "telemetry"
                     and m["light"]["color"] == "blue")
        assert t["light"]["style"] == "breath"


def test_telemetry_has_every_sensor(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        t = wait_for(ws, lambda m: m["type"] == "telemetry" and m["engaged"])
        for key in ("posture", "distance_cm", "distance_status", "pitch", "roll", "upright", "touch",
                    "sound_detected", "sound_angle", "battery_v", "battery_pct",
                    "cpu_temp", "head", "light", "heading", "imu_ok"):
            assert key in t, key


def test_heartbeat_loss_stops_the_dog(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        # stop pinging: the watchdog must halt the walk within ~2.5 s
        end = time.time() + 6
        while time.time() < end:
            m = ws.receive_json()
            if m.get("type") == "log" and "heartbeat lost" in m["msg"]:
                break
        else:
            raise AssertionError("watchdog never fired")


def test_unknown_action_fails_cleanly(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "action", "name": "fly"})
        m = last_state(ws, lambda m: m["last"]["ok"] is False)
        assert "unknown action" in m["last"]["text"]
