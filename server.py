"""PiDog Console server: serves the web console, relays commands to the dog
over one WebSocket, broadcasts telemetry, and enforces the safety rules
(single driver, heartbeat watchdog, out-of-band e-stop, one body task at a
time, obstacle stop on forward motion).

The console is built to be operated by a person *or* by a GUI agent that
reads the screen and clicks: every command is a discrete click, and the
server publishes "what the dog is doing now" and "how the last command
ended" so the operator never has to guess. People can also hold a key or
button to drive continuously (drive.py): a lease the page must keep renewing."""
import asyncio
import contextvars
import hashlib
import json
import logging
import os
import re
import socket
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import uvicorn
from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

import abilities
import access
import video
import vision
from abilities import ACTIONS
from dog import (HEAD_CENTRE_S, LIGHT_COLORS, LIGHT_STYLES, MAX_STEPS,
                 MAX_TURN_STEPS, OBSTACLE_CM, WALK_ACTIONS, WALK_SPEED_MAX,
                 WALK_SPEED_MIN, clean_text, get_dog, seconds_per_step)
from drive import DRIVE_LEASE_S, DRIVE_RENEW_S, from_direction
from senses import Senses, side

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("pidog-console")

STATIC = Path(__file__).parent / "static"
PORT = int(os.environ.get("PIDOG_PORT", "8080"))
# Listen on IPv4 *and* IPv6. The router gives the Pi an IPv6 address, so
# raspberrypi.local resolves to it too and browsers try it first; listening
# on IPv4 only made the page "unreachable". (Binding "::" alone is not enough:
# asyncio marks IPv6 server sockets IPv6-only, which drops IPv4 instead.)
HEARTBEAT_TIMEOUT = 2.0  # seconds without a ping before the watchdog stops the dog
HEARTBEAT_WARN = 1.2     # log ping gaps longer than this (pages ping every 0.5 s)
TELEMETRY_INTERVAL = 0.2

app = FastAPI()
dog = get_dog()
# single worker => all servo-touching commands run strictly one at a time
servo_pool = ThreadPoolExecutor(max_workers=1)
speech_pool = ThreadPoolExecutor(max_workers=1)

clients: dict[WebSocket, dict] = {}   # ws -> {"role": "driver"|"viewer"}
driver: WebSocket | None = None
last_ping = 0.0
watchdog_tripped = False
link_lost_idle = False     # link lost while nothing moved: reported, not tripped

# what the body is doing right now, and how the last command ended
body_task: str | None = None
task_started = 0.0                  # monotonic time the body task began
task_eta: float | None = None       # expected seconds, when knowable
speech_task: str | None = None
script: dict | None = None          # running command line: text, step, of, steps
script_last: dict | None = None     # how the last line ended: steps, step, ok, at
halts = 0                           # counts stops; a changed count ends a command line
in_script = contextvars.ContextVar("in_script", default=False)
outcome = contextvars.ContextVar("outcome", default=None)
senses = Senses()
scan_points: list = []              # what the last scan measured; void once the dog walks
fallen_since: float | None = None
fall_stopped = False                # this fall already stopped the body once
FALLEN_TEXT = "the dog has fallen over: set it on its feet first, or click STANDBY"
last_result = {"ok": None, "text": "No command yet", "at": None, "stopped": False}


def now():
    return time.monotonic()


camera = video.Camera(status="mock" if os.environ.get("PIDOG_MOCK") == "1" else "starting")


faces = (vision.MockFaces(lambda: dog.head) if os.environ.get("PIDOG_MOCK") == "1"
         else vision.FaceWatcher(lambda: camera.frame(), lambda: bool(clients), lambda: follow.on))


follow = vision.Follower()      # keeps the head on the nearest face while on


def fallen():
    """Lying on its side for 0.6 s: a single tilted reading is just a jolt."""
    return dog.engaged and fallen_since is not None and now() - fallen_since > 0.6


def moving():
    return (body_task is not None or dog.driving or script is not None or follow.on)


def halt():
    """Stop the body now; end any running command line and face following."""
    global halts
    halts += 1
    follow.on = False
    dog.estop()


async def broadcast(msg: dict):
    dead = []
    for ws in list(clients):
        try:
            await ws.send_text(json.dumps(msg))
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.pop(ws, None)


async def send_log(text: str, level: str = "info"):
    log.info("console: %s", text)
    await broadcast({"type": "log", "msg": text, "level": level, "ts": time.time()})


def listen_sockets(port):
    """One IPv4 and one IPv6 listening socket on `port`."""
    socks = []
    for family, addr in ((socket.AF_INET, "0.0.0.0"), (socket.AF_INET6, "::")):
        try:
            s = socket.socket(family, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            video.limit_backlog(s)       # Linux hands this on to every connection
            if family == socket.AF_INET6:
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            s.bind((addr, port))
            socks.append(s)
        except OSError as e:
            log.warning("cannot listen on %s port %d: %s", addr, port, e)
    if not socks:
        raise SystemExit(f"cannot listen on port {port}")
    return socks


def state_msg():
    return {"type": "state", "engaged": dog.engaged,
            "has_driver": driver is not None, "speed": dog.walk_speed,
            "sec_per_step": seconds_per_step(dog.walk_speed),
            "speed_min": WALK_SPEED_MIN, "speed_max": WALK_SPEED_MAX,
            "task": body_task,
            "task_elapsed_s": round(now() - task_started, 2) if body_task else None,
            "task_eta_s": task_eta if body_task else None,
            "speech": speech_task, "last": last_result, "script": script,
            "script_last": script_last, "following": follow.on, "scan": scan_points,
            "senses": list(senses.events),
            "max_steps": MAX_STEPS, "obstacle_cm": OBSTACLE_CM,
            "drive_renew_s": DRIVE_RENEW_S, "drive_lease_s": DRIVE_LEASE_S}


async def push_state():
    await broadcast(state_msg())


async def finish(ok: bool, text: str, aside=False):
    """Report how a command ended. An `aside` (lights, voice, sounds) that ends
    well while the body is busy goes to the log only: "OK: lights blue" as the
    last result would read as if the walk had finished."""
    seen = outcome.get()
    if seen is not None:                 # part of a command line: report to it too
        seen.append((ok, text))
    stopped = not ok and bool(re.search(r"E-STOP|stopped (at|by)", text))
    if stopped and seen is not None:
        return                           # the command line reports the stop once
    word, level = ("OK", "ok") if ok else ("STOPPED", "warn") if stopped else ("FAILED", "error")
    if not (aside and ok and (body_task is not None or dog.driving)):
        last_result.update(ok=ok, text=text, at=time.time(), stopped=stopped)
    await send_log(f"{word}: {text}", level)
    await push_state()


def _click_delay_ms(msg):
    """Milliseconds from the click in the page to arrival here, from the
    page's `sent_at` (epoch ms). Mac and Pi clocks are NTP-synced, so this is
    accurate to tens of ms; it tells a late click from a slow server."""
    try:
        d = time.time() * 1000 - float(msg["sent_at"])
    except (KeyError, TypeError, ValueError):
        return None
    return d if -5000 < d < 600000 else None


async def run_in(pool, fn, *args):
    return await asyncio.get_event_loop().run_in_executor(pool, fn, *args)


BUSY = object()          # body() refused: something else is running


async def body(label: str, fn, *args, eta: float | None = None):
    """Run one servo task. Rejects (instead of queueing) if the body is busy,
    so a burst of clicks can never stack up into a long unattended walk."""
    global body_task, task_started, task_eta
    if body_task is not None:
        await finish(False, f"busy ({body_task}) — wait until Now shows Idle")
        return BUSY
    if script is not None and not in_script.get():
        await finish(False, "busy (command line running) — wait until Now shows Idle, "
                            "or type stop")
        return BUSY
    if fallen():
        await finish(False, FALLEN_TEXT)
        return BUSY
    started = now()
    body_task, task_started, task_eta = label, started, eta
    log.info("console: START: %s%s", label,
             f" (expected ~{eta:.1f} s)" if eta else "")
    await push_state()
    try:
        return await run_in(servo_pool, fn, *args)
    finally:
        log.info("console: END: %s after %.1f s", label, now() - started)
        if task_started == started:      # standby may have taken over meanwhile
            body_task, task_eta = None, None


# ---- command handlers (buttons and the command line) -----------------------

async def do_engage():
    if dog.engaged:
        return await finish(True, "already engaged")
    try:
        res = await body("Engaging: powering servos, standing up", dog.engage)
        if res is not BUSY and dog.engaged:
            await finish(True, "engaged — dog is standing")
    except Exception as e:
        log.exception("engage failed")
        await finish(False, f"engage failed: {e}")


async def do_standby():
    """Standby bypasses the busy check: it must always win. It sets its own
    start time, so Now's timer doesn't inherit the previous command's."""
    global body_task, task_started, task_eta
    halt()                            # interrupt anything in progress first
    forget_scan()
    label = "Standing by: lying down, releasing servos"
    body_task, task_started, task_eta = label, now(), None
    log.info("console: START: %s", label)
    await push_state()
    try:
        await run_in(servo_pool, dog.standby)
        ok, text = True, "standby — servos released"
    except Exception as e:
        log.exception("standby failed")
        ok, text = False, f"standby failed: {e}"
    log.info("console: END: %s after %.1f s", label, now() - task_started)
    body_task = None
    await finish(ok, text)


def forget_scan():
    global scan_points
    scan_points = []


async def do_step(direction, count):
    if not dog.engaged:
        return await finish(False, "Engage first")
    if direction not in WALK_ACTIONS:
        return await finish(False, f"unknown direction: {direction}")
    try:
        count = max(1, min(MAX_STEPS, int(count)))
    except (TypeError, ValueError):
        count = 1
    forget_scan()
    label = f"Walking {direction} {count} step{'s' if count > 1 else ''}"
    if direction in ("left", "right"):
        label = f"Turning {direction} {count} step{'s' if count > 1 else ''}"
    eta = count * seconds_per_step(dog.walk_speed)
    if direction != "backward" and any(abs(a) > 1 for a in dog.head):
        eta += HEAD_CENTRE_S                   # head centres before stepping
    try:
        res = await body(label, dog.step, direction, count, eta=round(eta, 1))
        if res is not BUSY:
            await finish(*res)
    except Exception as e:
        log.exception("step failed")
        await finish(False, f"step failed: {e}")


async def do_turn(degrees):
    if not dog.engaged:
        return await finish(False, "Engage first")
    try:
        degrees = max(-180.0, min(180.0, float(degrees)))
    except (TypeError, ValueError):
        return await finish(False, "invalid turn angle")
    if abs(degrees) < 1:
        return await finish(False, "turn angle too small")
    side = "right" if degrees > 0 else "left"
    forget_scan()
    try:
        res = await body(f"Turning {side} {abs(degrees):.0f}° (gyro; "
                         f"~{seconds_per_step(dog.walk_speed):.1f} s per step, "
                         f"at most {MAX_TURN_STEPS} steps)", dog.turn_by, degrees)
        if res is not BUSY:
            await finish(*res)
    except Exception as e:
        log.exception("turn failed")
        await finish(False, f"turn failed: {e}")


async def do_reset_heading():
    if not dog.engaged:
        return await finish(False, "Engage first")
    dog.reset_heading()
    await finish(True, "heading reset to 0° (current facing)")


def head_words():
    yaw, pitch = dog.head
    side = "straight" if abs(yaw) < 1 else f"{abs(yaw):.0f}° {'left' if yaw > 0 else 'right'}"
    height = "level" if abs(pitch) < 1 else f"{abs(pitch):.0f}° {'up' if pitch > 0 else 'down'}"
    return f"head {side}, {height}"


def take_head():
    """A head command from the operator beats following: end it, and say so."""
    was, follow.on = follow.on, False
    return "; stopped following" if was else ""


async def do_head(yaw, pitch):
    if not dog.engaged:
        return await finish(False, "Engage first")
    try:
        yaw, pitch = float(yaw), float(pitch)
    except (TypeError, ValueError):
        return await finish(False, "invalid head angle")
    ended = take_head()
    try:
        if await body("Moving head", dog.head_set, yaw, pitch) is BUSY:
            return
        low = dog.posture == "sit" and pitch < dog.head[1] - 1
        await finish(True, head_words() + (" (as low as it goes while sitting; "
                     "stand to look further down)" if low else "") + ended)
    except Exception as e:
        log.exception("head move failed")
        await finish(False, f"head move failed: {e}")


async def do_look(x, y, what="that point"):
    """Point the head so picture point x, y (0..1) moves to the centre."""
    if not dog.engaged:
        return await finish(False, "Engage first")
    try:
        x, y = min(1.0, max(0.0, float(x))), min(1.0, max(0.0, float(y)))
    except (TypeError, ValueError):
        return await finish(False, "invalid picture point")
    ended = take_head()
    yaw, pitch = vision.aim(dog.head, x, y)
    try:
        if await body(f"Looking at {what}", dog.head_set, yaw, pitch) is BUSY:
            return
    except Exception as e:
        log.exception("look failed")
        return await finish(False, f"head move failed: {e}")
    got_yaw, got_pitch = dog.head
    limit = abs(got_yaw - yaw) > 0.5 or abs(got_pitch - pitch) > 0.5
    await finish(True, f"looking at {what}: {head_words()}"
                 + (" (head limit: turn or stand to see further)" if limit else "") + ended)


async def do_follow(on):
    if on and not dog.engaged:
        return await finish(False, "Engage first")
    if on and faces.status != "ok":
        return await finish(False, f"can't follow a face: {faces.status}")
    follow.on = on
    await finish(True, "following the nearest face with the head" if on
                 else "stopped following")


async def follow_loop():
    """While following is on and the body is free, keep the face centred."""
    while True:
        await asyncio.sleep(0.1)
        if not follow.on or not dog.engaged or body_task is not None or dog.driving:
            continue
        to = follow.target(dog.head, faces.faces, faces.at)
        if to is None:
            continue
        try:
            await run_in(servo_pool, follow_move, *to)
        except Exception:
            log.exception("following failed")
            follow.on = False
            await finish(False, "following stopped: the head did not move")


def follow_move(yaw, pitch):
    if follow.on:                         # E-STOP may have come while queued
        dog.head_set(yaw, pitch)
        follow.moved_at = now()


async def do_look_at(target):
    if not dog.engaged:
        return await finish(False, "Engage first")
    if target == "face":
        seen = faces.faces
        if not seen:
            return await finish(False, "no face in view — turn the head or body and look again")
        return await do_look(seen[0]["x"], seen[0]["y"], "the nearest face")
    if not senses.last_sound or now() - senses.last_sound[1] > 15:
        return await finish(False, "no sound heard in the last 15 s")
    angle = senses.last_sound[0]
    yaw = -((angle + 180) % 360 - 180)            # sound is clockwise, head yaw is left
    if abs(yaw) > 80:
        return await finish(False, f"the sound was {side(angle)} ({angle}°): the head turns "
                            f"80° at most — turn {'left' if yaw > 0 else 'right'} first")
    await do_head(yaw, 0)


def signed_side(degrees):
    """-30 -> 'left 30°' (negative = left, as for turns)."""
    return "ahead" if abs(degrees) < 1 else f"{'right' if degrees > 0 else 'left'} {abs(degrees):.0f}°"


async def do_turn_to(target):
    """Turn the body toward the head's direction, the nearest face or a sound."""
    if not dog.engaged:
        return await finish(False, "Engage first")
    if target == "face":
        if not faces.faces:
            return await finish(False, "no face in view — turn the head or body and look again")
        degrees = -vision.aim(dog.head, faces.faces[0]["x"], 0.5)[0]
    elif target == "sound":
        if not senses.last_sound or now() - senses.last_sound[1] > 15:
            return await finish(False, "no sound heard in the last 15 s")
        degrees = (senses.last_sound[0] + 180) % 360 - 180
    else:
        degrees = -dog.head[0]
    if abs(degrees) < 6:
        return await finish(True, "the body already faces that way")
    await do_turn(degrees)


async def do_tilt(degrees):
    if not dog.engaged:
        return await finish(False, "Engage first")
    ended = take_head()
    try:
        if await body("Tilting head", dog.head_tilt, float(degrees)) is BUSY:
            return
        await finish(True, (f"head tilted {signed_side(dog.tilt)}" if dog.tilt else "head level") + ended)
    except Exception as e:
        log.exception("tilt failed")
        await finish(False, f"head tilt failed: {e}")


def faces_since(t):
    """Body-relative yaw of each face seen after time t (waits for a picture)."""
    end = now() + 0.5
    while faces.status == "ok" and faces.at < t + 0.15 and now() < end:
        time.sleep(0.02)
    return [vision.aim(dog.head, f["x"], 0.5)[0] for f in faces.faces]


async def do_scan():
    global scan_points
    if not dog.engaged:
        return await finish(False, "Engage first")
    ended = take_head()
    try:
        got = await body("Scanning left to right", dog.scan, faces_since, eta=6.0)
    except Exception as e:
        log.exception("scan failed")
        return await finish(False, f"scan failed: {e}")
    if got is BUSY:
        return
    if got is None:
        return await finish(False, "scan stopped by E-STOP")
    scan_points = [{"yaw": p["yaw"], "cm": p["cm"]} for p in got if p["ok"]]
    people = []                                  # one person is seen at several stops
    for yaw in (y for p in got for y in p["faces"]):
        if all(abs(yaw - other) > 15 for other in people):
            people.append(yaw)
    text = ", ".join(f"{signed_side(-p['yaw'])}: "
                     + ("no reading" if not p["ok"] else "clear" if p["cm"] is None
                        else f"{p['cm']:.0f} cm") for p in got)
    text += "; faces: " + (", ".join(signed_side(-y) for y in people) or "none")
    await finish(True, "scan " + text + ended)


async def do_sound(name):
    if not dog.engaged:
        return await finish(False, "Engage first")
    if name not in abilities.SOUNDS:
        return await finish(False, f"unknown sound: {name}")
    try:
        await run_in(None, dog.sound, name)
        await finish(True, f"sound: {name}", aside=True)
    except Exception as e:
        log.exception("sound failed")
        await finish(False, f"sound failed: {e}")


async def do_wait(seconds):
    start, end = halts, now() + seconds
    while now() < end and halts == start:
        await asyncio.sleep(0.05)
    await finish(halts == start, f"waited {seconds:g} s" if halts == start else "wait stopped")


async def run_command(kind, args):
    """Run one parsed command; returns (ok, text)."""
    seen = []
    outcome.set(seen)                     # gather() gave this its own context
    if kind == "head":
        yaw, pitch = dog.head
        args = {"yaw": args.get("yaw", yaw), "pitch": args.get("pitch", pitch)}
    handler = {"engage": do_engage, "standby": do_standby, "turn": do_turn, "head": do_head,
               "look": do_look_at, "say": do_say, "light": do_light, "wait": do_wait,
               "action": do_action, "step": do_step, "follow": do_follow,
               "speed": do_speed, "turn_to": do_turn_to, "tilt": do_tilt, "scan": do_scan, "sound": do_sound}[kind]
    if kind == "step":
        await handler(args["dir"], args["count"])
    else:
        await handler(*args.values())
    return seen[-1] if seen else (False, "no result")


def shorten(text, limit):
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


async def do_script(text):
    """Run a typed line: ';' = then, '&' = at the same time. Stops at the
    first failure, and at any E-STOP, standby or lost link."""
    global script, script_last
    if script is not None:
        return await finish(False, "a command line is already running — wait, or type stop")
    try:
        groups = abilities.parse_line(text)
    except abilities.CommandError as e:
        return await finish(False, f"nothing was run: {e}")
    if body_task is not None:
        return await finish(False, f"busy ({body_task}) — wait until Now shows Idle")
    script = {"text": text[:160], "step": 0, "of": len(groups), "doing": "",
              "steps": [shorten(" & ".join(c for c, _, _ in g), 40) for g in groups]}
    in_script.set(True)
    start, failed = halts, None
    try:
        for i, group in enumerate(groups, 1):
            doing = " & ".join(c for c, _, _ in group)
            script.update(step=i, doing=shorten(doing, 60))
            await push_state()
            results = await asyncio.gather(*(run_command(k, a) for _, k, a in group))
            if any(k == "standby" for _, k, _ in group):
                start += 1                # standby halts first; that one is ours
            bad = next((t for ok, t in results if not ok), None)
            if halts != start:
                failed = f"stopped at step {i} of {len(groups)} ({doing[:60]})"
            elif bad:
                failed = f"step {i} of {len(groups)} ({doing[:60]}): {bad}"
            if failed:
                break
    except Exception as e:
        log.exception("command line failed")
        failed = f"command line failed: {e}"
    finally:
        script_last = {"steps": script["steps"], "step": script["step"],
                       "ok": failed is None, "at": time.time()}
        script = None
    if failed:
        skipped = len(groups) - i
        await finish(False, failed + (f"; {skipped} later step{'s' if skipped > 1 else ''} not run"
                                      if skipped else ""))
    elif len(groups) > 1:
        await finish(True, f"all {len(groups)} steps done: {text[:120]}")
    else:
        await push_state()


async def do_action(name):
    if name not in ACTIONS:
        return await finish(False, f"unknown action: {name}")
    if not dog.engaged:
        return await finish(False, "Engage first")
    label = abilities.LABELS.get(name, name)
    try:
        err = await body(f"Doing: {label}", dog.action, name)
        if err is None:
            await finish(True, label)
        elif err is not BUSY:
            await finish(False, f"{label}: {err}")
    except Exception as e:
        log.exception("action failed")
        await finish(False, f"{label} failed: {e}")


async def do_say(text):
    global speech_task
    text = clean_text(text)
    if not text:
        return await finish(False, "nothing to say")
    if in_script.get():                  # a command line waits its turn to speak
        start = halts
        while speech_task is not None and halts == start:
            await asyncio.sleep(0.05)
    if speech_task is not None:
        return await finish(False, "already speaking — wait")
    speech_task = f'Saying: "{text[:60]}{"…" if len(text) > 60 else ""}"'
    await push_state()
    try:
        whole = await run_in(speech_pool, dog.say, text)
        speech_task = None
        await finish(True, f'said "{text[:80]}"' if whole is not False else "stopped talking", aside=True)
    except Exception as e:
        speech_task = None
        log.exception("say failed")
        await finish(False, f"speech failed: {e}")


async def do_speed(value):
    dog.set_speed(value)
    await finish(True, f"walking speed {seconds_per_step(dog.walk_speed):.1f} s per step", aside=True)


async def do_light(style, color):
    if not dog.engaged:
        return await finish(False, "Engage first")
    if style not in LIGHT_STYLES or color not in LIGHT_COLORS:
        return await finish(False, f"invalid light: {style} {color}")
    try:
        await run_in(None, dog.set_light, style, color)
        lt = dog.light
        desc = "off" if lt["color"] == "black" else f'{lt["color"]} ({lt["style"]})'
        await finish(True, f"lights {desc}", aside=True)
    except Exception as e:
        log.exception("light failed")
        await finish(False, f"lights failed: {e}")


async def do_estop(delay_ms: float | None = None):
    was_moving = moving()
    dog.hush()
    halt()  # deliberately NOT queued — jumps everything
    arrived = f" (arrived {delay_ms:.0f} ms after the click)" if delay_ms is not None else ""
    if was_moving:
        text = "E-STOP — all motion halted" + arrived
    else:
        # say so plainly: a late E-STOP after a command already finished
        # otherwise looks like it was ignored
        ago = (f"; last result came {time.time() - last_result['at']:.1f} s earlier"
               if last_result.get("at") else "")
        text = "E-STOP — nothing was moving" + arrived + ago
    last_result.update(ok=False, text=text, at=time.time(), stopped=True)
    await send_log(text, "warn")
    await push_state()


# ---- HTTP + WebSocket ------------------------------------------------------

app.add_middleware(access.Guard, password=access.load_password(),
                   extra_hosts=os.environ.get("PIDOG_ALLOWED_HOSTS", "").split(","))


@app.get("/")
async def index():
    """The page, with a content number on each file it loads. A browser that
    kept an old style.css or app.js can't mix it with a new page: a changed
    file has a new address."""
    def numbered(m):
        digest = hashlib.sha256((STATIC / m[2]).read_bytes()).hexdigest()[:10]
        return f'{m[1]}="/{m[2]}?v={digest}"'
    page = (STATIC / "index.html").read_text(encoding="utf-8")
    page = re.sub(r'(data-guide|href|src)="/([\w./-]+\.(?:css|js|html))"', numbered, page)
    return HTMLResponse(page)


@app.get("/healthz")
async def healthz():
    return JSONResponse({"ok": True, "engaged": dog.engaged,
                         "clients": len(clients), "task": body_task,
                         "driving": dog.direction,
                         "mock": os.environ.get("PIDOG_MOCK") == "1"})


@app.get("/video")
async def video_feed():
    """The camera as MJPEG. Ends when the camera stops; the page then says so."""
    if camera.frame() is None:
        return JSONResponse({"error": "no camera"}, status_code=503)
    return StreamingResponse(video.stream(lambda: video.jpeg(camera.frame())),
                             media_type="multipart/x-mixed-replace; boundary=frame")


DRIVER_SILENT_S = 5.0        # a driver page pings twice a second


async def tell_role(ws, role):
    try:
        await ws.send_text(json.dumps({"type": "role", "role": role}))
    except Exception:
        pass


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    global driver, last_ping, watchdog_tripped, link_lost_idle, drive_refused
    await ws.accept()
    role = "viewer"
    if driver is not None and now() - last_ping > DRIVER_SILENT_S:
        # its page is gone but the connection has not noticed: hand over
        old, driver = driver, None
        clients[old]["role"] = "viewer"
        asyncio.create_task(tell_role(old, "viewer"))
    if driver is None:
        driver = ws
        drive_refused = False
        role = "driver"
        last_ping = now()
        watchdog_tripped = False
    clients[ws] = {"role": role}
    await ws.send_text(json.dumps({"type": "role", "role": role}))
    await ws.send_text(json.dumps(abilities.for_page()))
    await ws.send_text(json.dumps(state_msg()))
    await send_log(f"client connected as {role} ({len(clients)} online)")
    try:
        while True:
            msg = json.loads(await ws.receive_text())
            t = msg.get("type")
            if t == "ping":
                if ws is driver:
                    gap = now() - last_ping
                    vis = str(msg.get("vis", "?"))[:10]
                    if watchdog_tripped or link_lost_idle:
                        await send_log(f"heartbeat back after {gap:.1f} s (page {vis})")
                    elif gap > HEARTBEAT_WARN:
                        log.warning("heartbeat gap %.1f s (page %s)", gap, vis)
                    last_ping = now()
                    watchdog_tripped = link_lost_idle = False
                await ws.send_text(json.dumps({"type": "pong"}))
                continue
            if t == "drive":
                await handle_drive(ws, msg)
                continue
            delay_ms = _click_delay_ms(msg)
            log.info("console: received %s%s", t,
                     f" {delay_ms:.0f} ms after the click" if delay_ms is not None else "")
            if t == "estop":
                # any connected tab may stop the dog — viewers included
                await do_estop(delay_ms)
                continue
            if ws is not driver:
                continue  # viewers can't command anything else
            # long-running handlers run as tasks so E-STOP is never stuck
            # behind them in this receive loop
            if t == "engage":
                asyncio.create_task(do_engage())
            elif t == "standby":
                asyncio.create_task(do_standby())
            elif t == "step":
                asyncio.create_task(do_step(msg.get("dir"), msg.get("count", 1)))
            elif t == "turn":
                asyncio.create_task(do_turn(msg.get("degrees", 0)))
            elif t == "reset_heading":
                await do_reset_heading()
            elif t == "head":
                asyncio.create_task(do_head(msg.get("yaw", 0), msg.get("pitch", 0)))
            elif t == "look":
                asyncio.create_task(do_look(msg.get("x"), msg.get("y")))
            elif t == "look_at":
                asyncio.create_task(do_look_at(msg.get("target")))
            elif t == "follow":
                asyncio.create_task(do_follow(bool(msg.get("on"))))
            elif t == "turn_to":
                asyncio.create_task(do_turn_to(msg.get("target")))
            elif t == "tilt":
                asyncio.create_task(do_tilt(msg.get("degrees", 0)))
            elif t == "scan":
                asyncio.create_task(do_scan())
            elif t == "sound":
                asyncio.create_task(do_sound(msg.get("name")))
            elif t == "hush":
                dog.hush()
            elif t == "command":
                text = str(msg.get("text", "")).strip()[:500]
                if abilities.is_stop(text):
                    await do_estop(delay_ms)
                elif abilities.is_hush(text):
                    dog.hush()
                else:
                    asyncio.create_task(do_script(text))
            elif t == "head_reset":
                asyncio.create_task(do_head(0, 0))
            elif t == "speed":
                await do_speed(msg.get("value", WALK_SPEED_MAX))
            elif t == "action":
                asyncio.create_task(do_action(msg.get("name", "")))
            elif t == "say":
                asyncio.create_task(do_say(msg.get("text", "")))
            elif t == "light":
                asyncio.create_task(do_light(msg.get("style"), msg.get("color")))
    except WebSocketDisconnect:
        pass
    finally:
        clients.pop(ws, None)
        if ws is driver:
            driver = None
            if dog.engaged or script is not None:
                halt()
                await send_log("driver disconnected — safety stop", "error")
            # promote the oldest viewer to driver
            for other in clients:
                driver = other
                last_ping = now()
                clients[other]["role"] = "driver"
                try:
                    await other.send_text(json.dumps({"type": "role", "role": "driver"}))
                except Exception:
                    pass
                break
        await send_log(f"client disconnected ({len(clients)} online)")
        await push_state()


drive_refused_at = 0.0
drive_refused = False        # a refused hold stays refused until it is released


async def handle_drive(ws, msg):
    """Hold-to-drive: {fwd, turn} in -1/0/1, re-sent every DRIVE_RENEW_S while
    held (legacy: {dir}). Renewals arrive 4x a second, so only changes are
    logged. Refused while not engaged or while a click command runs."""
    global drive_refused_at, drive_refused
    if ws is not driver:
        return
    if "fwd" in msg or "turn" in msg:
        fwd, turn = msg.get("fwd", 0), msg.get("turn", 0)
    else:
        fwd, turn = from_direction(msg.get("dir"))
    wants = bool(fwd or turn)
    if not wants:
        drive_refused = False
    elif drive_refused:
        return                       # still the same press: don't start by itself
    if wants and (not dog.engaged or body_task is not None or script is not None or fallen()):
        drive_refused = True
        dog.cancel_drive("replaced by another command")
        if now() - drive_refused_at > 2.0:      # once per press, not per renewal
            drive_refused_at = now()
            await finish(False, "drive refused — Engage first" if not dog.engaged
                         else FALLEN_TEXT if fallen()
                         else f"drive refused — busy ({body_task or 'command line running'})")
        return
    if wants:
        forget_scan()
    if dog.drive(fwd, turn):
        delay_ms = _click_delay_ms(msg)
        log.info("console: drive fwd=%s turn=%s%s", fwd, turn,
                 f" ({delay_ms:.0f} ms after the input)" if delay_ms is not None else "")


async def stop_if_fallen(data):
    """Legs that keep walking on their side can hurt fingers and gears. The
    tilt must last 0.6 s: every step jolts the sensor. Standby is left alone,
    because it is how the operator puts a fallen dog to rest."""
    global fallen_since, fall_stopped
    if data.get("upright") is not False:
        fallen_since, fall_stopped = None, False
    elif fallen_since is None:
        fallen_since = now()
    elif fallen() and moving() and not fall_stopped \
            and not (body_task or "").startswith("Standing by"):
        fall_stopped = True
        halt()
        await send_log("fallen over — automatic stop", "error")


async def telemetry_loop():
    while True:
        if clients:
            data = await run_in(None, dog.telemetry)
            data["type"] = "telemetry"
            data["server_time"] = round(time.time(), 3)   # page shows data age
            # live progress of a walk/turn: [step, of] (of = null for turns)
            data["progress"] = list(dog.progress) if dog.progress else None
            data["faces"], data["face_status"] = faces.faces, faces.status
            if camera.look():
                if camera.status == "stopped":
                    await send_log("camera lost: no new picture for 3 s", "error")
                elif camera.status == "ok":
                    log.info("camera picture is arriving")
            data["camera"] = camera.status
            await stop_if_fallen(data)
            busy = body_task is not None or dog.driving or speech_task is not None \
                or now() - follow.moved_at < 0.5
            fresh = senses.update(data, data["faces"], busy, now())
            for text in fresh:
                senses.events.append({"text": text, "at": time.time()})
                log.info("console: sense: %s", text)
            if fresh:
                await push_state()
            if body_task:
                data["task_elapsed_s"] = round(now() - task_started, 2)
            await broadcast(data)
        for ev in dog.pop_events():               # hold-to-drive start / end
            if ev["kind"] == "start":
                log.info("console: START: %s", ev["text"])
                await send_log(ev["text"] + " — release to stop", "info")
            else:
                log.info("console: END: %s", ev["text"])
                await finish(ev["ok"], ev["text"])
        await asyncio.sleep(TELEMETRY_INTERVAL)


async def watchdog_loop():
    """Stop the dog when the driver's page stops pinging.

    If this server itself stalls (CPU starved), pings pile up unread and the
    gap looks like a lost browser. A late wake-up of this loop proves the
    stall is ours, so the stalled time is not counted against the browser.
    A lost link only matters while something moves: then it E-STOPs. While
    the dog stands idle it just reports the lost link."""
    global watchdog_tripped, last_ping, link_lost_idle
    tick = 0.5
    prev = now()
    while True:
        await asyncio.sleep(tick)
        t = now()
        lag = (t - prev) - tick
        prev = t
        if lag > 0.5:
            last_ping += lag
            log.warning("server stalled %.1f s; not counted as heartbeat loss", lag)
            continue
        if driver is None or not dog.engaged or t - last_ping <= HEARTBEAT_TIMEOUT:
            continue
        gap = t - last_ping
        if moving() and not watchdog_tripped:
            # checked every tick: motion that starts while pings are still
            # missing is stopped too
            watchdog_tripped = True
            halt()
            await send_log(f"heartbeat lost ({gap:.1f} s) — automatic stop", "error")
        elif not moving() and not link_lost_idle and not watchdog_tripped:
            link_lost_idle = True
            await send_log(f"heartbeat lost ({gap:.1f} s) while idle — nothing was "
                           "moving, so no stop was needed", "warn")


@app.on_event("startup")
async def startup():
    if os.environ.get("PIDOG_MOCK") != "1":
        try:
            from vilib import Vilib
            Vilib.camera_start(vflip=False, hflip=False)
            # Vilib.display() is left out on purpose: it would serve the camera
            # on port 9000 to anyone, without the password
            camera.get_frame = lambda: Vilib.flask_img
            log.info("camera started")
        except Exception:
            camera.get_frame, camera.status = None, "not found"
            log.exception("camera start failed — console continues without video")
    faces.start()
    asyncio.create_task(telemetry_loop())
    asyncio.create_task(watchdog_loop())
    asyncio.create_task(follow_loop())


@app.on_event("shutdown")
async def shutdown():
    dog.close()


app.mount("/", StaticFiles(directory=STATIC), name="static")

if __name__ == "__main__":
    # an open camera picture never ends by itself: don't wait for it on shutdown
    uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=2)).run(
        sockets=listen_sockets(PORT))
