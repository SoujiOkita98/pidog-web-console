"""Command box, clicking the picture, sense events and E-STOP in actions."""
import re
import threading
from pathlib import Path

import pytest

import abilities
import dog
import vision
from abilities import CommandError, parse_line
from senses import Senses
from test_console import engage, last_state, server, settled, wait_for  # noqa: F401

STATIC = Path(__file__).parent.parent / "static"


def kinds(line):
    return [[k for _, k, _ in g] for g in parse_line(line)]


def result_after(ws, msg, text):
    ws.send_json(msg)
    return last_state(ws, lambda m: settled(m) and m["script"] is None
                      and text in m["last"]["text"], timeout=20)["last"]


# ------------------------------------------------------------------ parsing
def test_line_splits_into_then_and_together():
    assert kinds("sit; say hi & wag tail；turn left 45") == [["action"], ["say", "action"], ["turn"]]


def test_every_action_name_and_label_is_a_command():
    for name, label in abilities.LABELS.items():
        assert parse_line(name)[0][0][1:] == ("action", {"name": name})
        assert parse_line(label.upper())[0][0][1:] == ("action", {"name": name})


@pytest.mark.parametrize("line,kind,args", [
    ("forward 3", "step", {"dir": "forward", "count": 3}),
    ("back", "step", {"dir": "backward", "count": 1}),
    ("turn right 90", "turn", {"degrees": 90}),
    ("turn left 45°", "turn", {"degrees": -45}),
    ("head right 30", "head", {"yaw": -30}),
    ("head center", "head", {"yaw": 0, "pitch": 0}),
    ("look sound", "look", {"target": "sound"}),
    ("light off", "light", {"style": "monochromatic", "color": "black"}),
    ("light steady blue", "light", {"style": "monochromatic", "color": "blue"}),
    ('say "你好; hello & bye"', "say", {"text": "你好; hello & bye"}),
])
def test_commands(line, kind, args):
    (_, k, a), = parse_line(line)[0]
    assert (k, a) == (kind, args)


@pytest.mark.parametrize("line", ["", "dance", "forward 9", "forward two", "turn 90", "say",
                                  "sit & forward", "light mauve", "wait 60", "sit; stop",
                                  "; ".join(["nod"] * 13)])
def test_bad_lines_are_refused_before_anything_runs(line):
    with pytest.raises(CommandError):
        parse_line(line)


# ------------------------------------------------------------------ running
def test_line_runs_in_order(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        r = result_after(ws, {"type": "command", "text": "engage; sit; head left 30; light blue & say hi"}, "all 4")
        assert r["ok"] and srv.dog.posture == "sit"
        assert srv.dog.head == [30, 0] and srv.dog.light["color"] == "blue"


def test_line_stops_at_first_failure(server, monkeypatch):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        monkeypatch.setattr(type(srv.faces), "faces", [])
        r = result_after(ws, {"type": "command", "text": "sit; look face; stand"}, "step 2 of 3")
        assert not r["ok"] and "no face" in r["text"] and "1 later step not run" in r["text"]
        assert srv.dog.posture == "sit"


def test_typo_runs_nothing(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        r = result_after(ws, {"type": "command", "text": "sit; dnace"}, "nothing was run")
        assert not r["ok"] and srv.dog.posture == "stand"


@pytest.mark.parametrize("how", [{"type": "estop"}, {"type": "command", "text": "STOP"}])
def test_stop_cancels_the_rest_of_the_line(server, how):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "command", "text": "sit; lie; stand"})
        last_state(ws, lambda m: m["script"] and m["script"]["step"] == 1 and m["task"])
        r = result_after(ws, how, "stopped at step 1 of 3")
        assert not r["ok"] and srv.dog.posture != "lie"


def test_clicks_are_refused_while_a_line_runs(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "command", "text": "wait 2"})
        last_state(ws, lambda m: m["script"])
        ws.send_json({"type": "action", "name": "sit"})
        wait_for(ws, lambda m: m["type"] == "log" and "command line running" in m["msg"])


def test_standby_inside_a_line_is_not_an_interruption(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        assert result_after(ws, {"type": "command", "text": "standby; say bye"}, "all 2")["ok"]
        assert not srv.dog.engaged


# ------------------------------------------------------------------ looking
def test_click_in_picture_turns_head_toward_it(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        r = result_after(ws, {"type": "look", "x": 0.0, "y": 0.5}, "looking at")
        assert r["ok"] and srv.dog.head[0] == pytest.approx(vision.FOV_H / 2)
        r = result_after(ws, {"type": "look", "x": 0.0, "y": 0.5}, "54° left")
        r = result_after(ws, {"type": "look", "x": 0.0, "y": 0.5}, "head limit")
        assert srv.dog.head[0] == 80


def test_look_at_sound_uses_left_as_positive_yaw(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        srv.senses.last_sound = (300, srv.now())     # 300 clockwise = 60 left
        ws.send_json({"type": "look_at", "target": "sound"})
        last_state(ws, lambda m: settled(m) and "60° left" in m["last"]["text"])
        assert srv.dog.head[0] == 60


# ------------------------------------------------------------------- senses
def test_sense_events():
    s = Senses()
    face = [{"x": .2, "y": .5, "w": .2, "h": .4}]
    assert s.update({"touch": "L"}, [], False, 10) == ["Touched: back of the head"]
    assert s.update({"touch": "L"}, [], False, 10.2) == []           # still the same touch
    assert s.update({}, face, False, 11) == []                       # a flicker doesn't count
    assert s.update({}, face, False, 12.1) == ["1 face in view: nearest left, near"]
    heard = {"sound_detected": True, "sound_angle": 90, "accel_g": 1.6}
    assert s.update(heard, face, True, 13) == []                     # its own noise and jolts
    assert s.update({"sound_detected": True, "sound_angle": 270, "accel_g": 1.6}, face, False, 20) \
        == ["Heard a sound: 270°, left", "Picked up or bumped"]


def test_steady_noise_is_one_line_but_direction_stays_fresh():
    s, lines = Senses(), []
    for i in range(10):
        lines += s.update({"sound_detected": True, "sound_angle": 90 + i}, [], False, 50 + i * .2)
    assert lines == ["Heard a sound: 90°, right"] and s.last_sound[0] == 99


# --------------------------------------------------- E-STOP in real actions
class FakePidog:
    def __init__(self):
        self.moves, self.on_move = 0, None

    def legs_move(self, *a, **k):
        self.moves += 1
        if self.on_move:
            self.on_move()

    head_move = do_action = legs_move

    def body_stop(self):
        self.stopped = True

    def wait_all_done(self):
        pass

    wait_head_done = wait_all_done


def test_estop_ends_a_looping_action(monkeypatch):
    d = dog.RealDog()
    d._dog, d.posture = FakePidog(), "sit"

    def shake(p):                        # like SunFounder's: keeps queueing moves
        for _ in range(8):
            p.legs_move([[0] * 8], speed=90)
            p.wait_all_done()
    monkeypatch.setattr(d, "_run_action", lambda p, name: shake(p))
    d._dog.on_move = lambda: d._dog.moves == 3 and d.estop()
    assert d.action("handshake") == "stopped by E-STOP"
    assert d._dog.moves == 3 and d._head_unknown


def test_standing_up_levels_the_head_first():
    d = dog.RealDog()
    d._dog, d.posture = FakePidog(), "sit"
    d._ensure_standing()
    assert d._dog.moves == 2 and d.posture == "stand"      # stand, then head


# --------------------------------------------------------------- page match
def test_guide_names_every_ability():
    guide = re.sub(r"<[^>]+>|&amp;", "", (STATIC / "guide.html").read_text())
    for _, (label, _pre, _after, does) in abilities.ACTIONS.items():
        assert label in guide and does in guide, label
    for typed, _ in abilities.SYNTAX:
        for piece in re.split(r" [·/] ", typed):
            assert piece in guide, piece


# ---------------------------------------------------------------- following
def test_follow_commands():
    assert parse_line("follow face & say hi")[0][0][1:] == ("follow", {"on": True})
    assert parse_line("follow off")[0][0][1:] == ("follow", {"on": False})
    with pytest.raises(CommandError):
        parse_line("follow the leader")


def test_follower_settles_on_the_face_without_swinging():
    f, head, t = vision.Follower(), [60.0, -20.0], 0.0
    f.on = True
    person = vision.MockFaces(lambda: head)
    head[:] = [15.0, -10.0]                     # person near the edge of the picture
    turns = []
    for _ in range(30):
        t += 0.1
        to = f.target(head, person.faces, t)
        if to:
            turns.append(to[0] - head[0])
            head[:] = to
            f.moved_at = t
    assert abs(head[0] - person.YAW) < f.DEADBAND and abs(head[1] - person.PITCH) < f.DEADBAND
    assert turns and all(d < 0 for d in turns)  # always toward the face, never back
    assert len(turns) < 5


def test_follower_ignores_pictures_from_before_the_last_move():
    f = vision.Follower()
    f.on, f.moved_at = True, 10.0
    face = [{"x": 0.9, "y": 0.5, "w": 0.2, "h": 0.2}]
    assert f.target((0, 0), face, 10.1) is None
    assert f.target((0, 0), face, 10.5) is not None


def test_following_centres_the_face_and_keeps_going(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        assert result_after(ws, {"type": "follow", "on": True}, "following")["ok"]
        wait_for(ws, lambda m: m["type"] == "telemetry" and abs(m["head"][0] + 10.8) < 5)
        srv.faces.YAW = 5.0                      # the person walks to the left
        wait_for(ws, lambda m: m["type"] == "telemetry" and abs(m["head"][0] - 5) < 5)
        assert srv.follow.on


@pytest.mark.parametrize("msg,text", [
    ({"type": "estop"}, "E-STOP"),
    ({"type": "standby"}, "standby"),
    ({"type": "follow", "on": False}, "stopped following"),
    ({"type": "head", "yaw": 40, "pitch": 0}, "stopped following"),
    ({"type": "look", "x": 0.2, "y": 0.5}, "stopped following"),
])
def test_these_end_following(server, msg, text):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        result_after(ws, {"type": "follow", "on": True}, "following the nearest")
        result_after(ws, msg, text)
        assert not srv.follow.on


def test_following_needs_engage(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        assert not result_after(ws, {"type": "follow", "on": True}, "Engage first")["ok"]
        assert not srv.follow.on


# ---------------------------------------------------- scan, tilt, turn to, sounds
def test_new_words():
    assert parse_line("scan; turn to head; head tilt right 25; sound growl & say hi") == [
        [("scan", "scan", {})], [("turn to head", "turn_to", {"target": "head"})],
        [("head tilt right 25", "tilt", {"degrees": 25})],
        [("sound growl", "sound", {"name": "growl"}), ("say hi", "say", {"text": "hi"})]]
    for bad in ("sound moo", "turn to moon", "head tilt", "hush"):
        with pytest.raises(CommandError):
            parse_line(bad)


def test_scan_reports_distances_and_people_then_walking_forgets_it(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        r = result_after(ws, {"type": "head", "yaw": 20, "pitch": 0}, "20° left")
        r = result_after(ws, {"type": "scan"}, "scan")
        assert r["ok"] and "left 75°: 155 cm" in r["text"] and "ahead: clear" in r["text"]
        assert r["text"].endswith("faces: right 11°")            # one person, once
        assert srv.dog.head == [20, 0] and len(srv.scan_points) == 7
        result_after(ws, {"type": "step", "dir": "backward", "count": 1}, "backward")
        assert srv.scan_points == []


def test_turn_to_head_turns_the_body_there(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        result_after(ws, {"type": "head", "yaw": 45, "pitch": 0}, "45° left")
        r = result_after(ws, {"type": "turn_to", "target": "head"}, "turned left")
        assert r["ok"] and srv.dog.heading == -45 and srv.dog.head == [0, 0]


def test_sitting_reports_how_low_the_head_really_goes(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        result_after(ws, {"type": "action", "name": "sit"}, "Sit")
        r = result_after(ws, {"type": "head", "yaw": 0, "pitch": -30}, "while sitting")
        assert srv.dog.head[1] == -5 and "5° down" in r["text"]


def test_tilt_is_levelled_by_the_next_look(server):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        result_after(ws, {"type": "tilt", "degrees": -20}, "tilted left 20°")
        assert srv.dog.tilt == -20
        result_after(ws, {"type": "look", "x": 0.2, "y": 0.5}, "looking")
        assert srv.dog.tilt == 0


@pytest.mark.parametrize("how", [{"type": "hush"}, {"type": "command", "text": "hush"}, {"type": "estop"}])
def test_talking_can_be_cut_short(server, how):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        ws.send_json({"type": "say", "text": "a very long sentence " * 9})
        last_state(ws, lambda m: m["speech"])
        t = __import__("time").time()
        ws.send_json(how)
        last_state(ws, lambda m: not m["speech"])
        assert __import__("time").time() - t < 1.5


# ----------------------------------------------------------- honest last result
def test_lights_during_a_walk_do_not_look_like_its_result(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        last_state(ws, lambda m: m["task"])
        ws.send_json({"type": "light", "style": "breath", "color": "blue"})
        wait_for(ws, lambda m: m["type"] == "log" and "lights blue" in m["msg"])
        done = last_state(ws, lambda m: m["task"] is None and "backward" in m["last"]["text"])
        assert done["last"]["ok"]


def test_a_stop_is_stopped_not_failed_and_said_once(server):
    _, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        ws.send_json({"type": "command", "text": "back 5; sit"})
        last_state(ws, lambda m: m["task"])
        ws.send_json({"type": "estop"})
        logs = []
        def end(m):
            if m["type"] == "log":
                logs.append(m)
            return m["type"] == "state" and m["script"] is None and "step 1 of 2" in m["last"]["text"]
        assert wait_for(ws, end)["last"]["stopped"]
        stops = [m for m in logs if "stop" in m["msg"].lower()]
        assert len(stops) == 2 and all(m["level"] == "warn" for m in stops)


def test_a_fallen_dog_stops_moving(server, monkeypatch):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        real = srv.dog.telemetry
        monkeypatch.setattr(srv.dog, "telemetry", lambda: {**real(), "upright": False})
        ws.send_json({"type": "step", "dir": "backward", "count": 5})
        wait_for(ws, lambda m: m["type"] == "log" and "fallen over" in m["msg"])
        assert "stopped" in last_state(ws, lambda m: m["task"] is None)["last"]["text"]


# ----------------------------------------------- the same on the hardware class
class HeadPidog(FakePidog):
    """Records head moves; an obstacle 40 cm away, but only to the right."""
    def __init__(self):
        super().__init__()
        self.heads, self.spoken = [], []

    def head_move(self, yrps, pitch_comp=0, **kw):
        self.heads.append((tuple(yrps[-1]), pitch_comp))

    def read_distance(self):
        return 40.0 if self.heads and self.heads[-1][0][0] < 0 else -1

    def speak(self, name, volume=100):
        self.spoken.append(name)
        return False if name == "missing" else None


def real(posture="stand"):
    d = dog.RealDog()
    d._dog, d.posture, d.engaged = HeadPidog(), posture, True
    return d


def test_real_scan_measures_each_stop_and_returns_the_head():
    d = real()
    d.head_set(30, 10)
    got = d.scan()
    assert [p["yaw"] for p in got] == list(dog.SCAN_YAWS)
    assert [p["cm"] for p in got] == [None] * 4 + [40.0] * 3 and all(p["ok"] for p in got)
    assert d.head == [30, 10] and d._dog.heads[-1][0] == (30, 0, 10)


def test_real_scan_ends_on_estop():
    d = real()
    assert d.scan(lambda t: d.estop() or []) is None
    assert len(d._dog.heads) == 1


def test_real_tilt_and_sitting_limit():
    d = real("sit")
    d.head_tilt(-99)
    assert d._dog.heads[-1] == ((0, -30, 0), -40) and d.tilt == -30
    d.head_set(0, -30)                                  # -5 + -40 = the motor's -45
    assert d._dog.heads[-1] == ((0, 0, -5), -40) and d.tilt == 0


def test_real_turning_checks_for_obstacles_backing_up_does_not():
    d = real()
    d._distance = lambda: 12.0
    assert d._blocked("left") == 12.0 == d._blocked("forward") and d._blocked("backward") is None


def test_real_sounds(monkeypatch):
    d = real()
    for name, file in dog.SOUNDS.items():
        d.sound(name)
        assert d._dog.spoken[-1] == file
    monkeypatch.setitem(dog.SOUNDS, "growl", "missing")
    with pytest.raises(RuntimeError):
        d.sound("growl")


def test_hush_cuts_the_player_short(tmp_path, monkeypatch):
    import speech
    import threading
    import time
    player = tmp_path / "aplay"
    player.write_text("#!/bin/sh\nexec sleep 8\n")
    player.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}:/bin:/usr/bin")
    monkeypatch.setattr(speech, "synthesize", lambda *a: None)
    monkeypatch.setattr(speech, "louder", lambda w: w)
    threading.Timer(0.4, speech.hush).start()
    t = time.time()
    assert speech.speak("hello") is False and time.time() - t < 2


# ---------------------------------------------------- a fall and a lost camera
def test_a_fallen_dog_refuses_to_move(server, monkeypatch):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        real_tel, up = srv.dog.telemetry, [False]
        monkeypatch.setattr(srv.dog, "telemetry", lambda: {**real_tel(), "upright": up[0]})
        wait_for(ws, lambda m: srv.fallen())
        ws.send_json({"type": "action", "name": "push_up"})
        got = last_state(ws, lambda m: "fallen over" in m["last"]["text"])
        assert got["last"]["ok"] is False and got["task"] is None
        ws.send_json({"type": "drive", "fwd": 1, "turn": 0})
        wait_for(ws, lambda m: m["type"] == "log" and "fallen over" in m["msg"])
        assert srv.dog.driving is None or not srv.dog.driving
        up[0] = True                                  # someone picks it up
        wait_for(ws, lambda m: not srv.fallen())
        ws.send_json({"type": "action", "name": "wag_tail"})
        last_state(ws, lambda m: m["last"]["ok"] and m["last"]["text"] == "Wag tail")


def test_a_fallen_dog_can_still_go_to_standby(server, monkeypatch):
    srv, client = server
    with client.websocket_connect("/ws") as ws:
        engage(ws)
        real_tel = srv.dog.telemetry
        monkeypatch.setattr(srv.dog, "telemetry", lambda: {**real_tel(), "upright": False})
        wait_for(ws, lambda m: srv.fallen())
        ws.send_json({"type": "standby"})
        last_state(ws, lambda m: m["last"]["ok"] and "standby" in m["last"]["text"])


def test_camera_that_stops_is_noticed():
    import types
    import video
    t, pic = [0.0], [types.SimpleNamespace(shape=1)]
    cam = video.Camera(lambda: pic[0], clock=lambda: t[0])
    assert cam.look() and cam.status == "ok"
    t[0] = 2.9
    assert not cam.look() and cam.frame() is pic[0]
    t[0] = 3.1                                        # the same picture for 3 s
    assert cam.look() and cam.status == "stopped" and cam.frame() is None
    pic[0] = types.SimpleNamespace(shape=1)
    assert cam.look() and cam.status == "ok"
    assert video.Camera(None, "not found").frame() is None


def test_page_is_told_the_camera_stopped(server):
    import types
    srv, client = server
    frame = types.SimpleNamespace(shape=1)
    srv.camera.get_frame, srv.camera.STALE_S = lambda: frame, 0.5
    with client.websocket_connect("/ws") as ws:
        wait_for(ws, lambda m: m["type"] == "telemetry" and m["camera"] == "ok")
        wait_for(ws, lambda m: m["type"] == "log" and "camera lost" in m["msg"])
        wait_for(ws, lambda m: m["type"] == "telemetry" and m["camera"] == "stopped")
