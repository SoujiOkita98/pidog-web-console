"""What the dog can do, in one place.

The buttons, the command box and the tests all read this list, so
the page can't show an ability the dog lacks, or hide one it has.
"""
import re

# name -> label, posture it needs first, posture it ends in, what it does
ACTIONS = {
    "sit":        ("Sit",          "none",  "sit",   "sits down"),
    "stand":      ("Stand",        "none",  "stand", "stands up"),
    "lie":        ("Lie down",     "none",  "lie",   "lies down, motors stay on"),
    "wag_tail":   ("Wag tail",     "none",  None,    "wags its tail"),
    "bark":       ("Bark",         "none",  None,    "one bark with a head jerk"),
    "pant":       ("Pant",         "none",  None,    "panting sound, head bobs"),
    "shake_head": ("Shake head",   "none",  None,    "shakes its head: no"),
    "handshake":  ("Shake hands",  "sit",   "sit",   "holds out a front paw and shakes"),
    "high_five":  ("High five",    "sit",   "sit",   "raises a front paw and taps down"),
    "nod":        ("Nod",          "sit",   "sit",   "nods twice: yes"),
    "lick_hand":  ("Lick hand",    "sit",   "sit",   "lifts a paw and licks it"),
    "scratch":    ("Scratch",      "sit",   "sit",   "scratches with a front paw"),
    "think":      ("Think",        "sit",   "sit",   "tilts its head for a second"),
    "surprise":   ("Surprise",     "sit",   "sit",   "jumps back, startled"),
    "alert":      ("Alert",        "sit",   "sit",   "sits up and looks left, then right"),
    "fluster":    ("Fluster",      "sit",   "sit",   "quick nervous head shakes"),
    "feet_shake": ("Shuffle feet", "sit",   "sit",   "shuffles its front feet"),
    "relax_neck": ("Stretch neck", "sit",   "sit",   "rolls and stretches its neck"),
    "howling":    ("Howl",         "sit",   "sit",   "howls with its head up"),
    "push_up":    ("Push-up",      "stand", "stand", "does a push-up"),
    "stretch":    ("Stretch",      "stand", "stand", "stretches its front legs"),
    "twist_body": ("Twist body",   "stand", "sit",   "twists its body, ends sitting"),
    "bark_hard":  ("Bark hard",    "stand", "stand", "lunges forward with a loud bark"),
    "doze_off":   ("Doze off",     "lie",   "lie",   "lies down and breathes slowly"),
}
LABELS = {k: v[0] for k, v in ACTIONS.items()}

SPEEDS = {"normal": 98, "slow": 95, "careful": 90}      # PiDog speed numbers

# sounds without a movement: name -> file in ~/pidog/sounds
SOUNDS = {"woohoo": "woohoo", "growl": "growl_1", "angry": "angry",
          "confused": "confused_1", "snore": "snoring"}

COLORS = ("red", "green", "blue", "yellow", "pink", "cyan", "white")
STYLES = {"breath": "breath", "boom": "boom", "steady": "monochromatic"}
MAX_COMMANDS = 12
MAX_WAIT_S = 10.0

# command-box words other than action names; the page and the guide show these
SYNTAX = [
    ("engage / standby", "stand up and power the motors / lie down and release them"),
    ("forward 2 · back 2 · left 1 · right 1", "walk or turn 1-5 steps"),
    ("turn left 45 · turn right 90", "turn by a measured angle, up to 180"),
    ("head left 30 · head right 30 · head up 15 · head down 15", "point the head at that angle"),
    ("turn to head · turn to face · turn to sound", "turn the body toward where the head points, a face or a sound"),
    ("head tilt left 20 · head tilt right 20", "tilt the head sideways, up to 30; any other look levels it"),
    ("head center", "look straight ahead"),
    ("scan", "sweep the head left to right; reports distances and faces, and marks them on Around"),
    ("look face", "point the head at the nearest face"),
    ("look sound", "point the head at the last sound"),
    ("follow face · follow off", "keep the head on the nearest face as it moves / stop that"),
    ("say Hello there", "speak, English or Chinese"),
    ("sound woohoo · sound growl · sound angry · sound confused · sound snore", "play a sound without moving"),
    ("light blue · light red boom · light off", "light strip; styles breath, boom, steady"),
    ("speed normal · speed slow · speed careful", "walking speed: 1.5, 2.9 or 5.3 seconds per step"),
    ("wait 2", "do nothing for up to 10 seconds"),
    ("hush", "stop talking"),
    ("stop", "E-STOP; also stops talking and cancels a running command line"),
]


def for_page():
    return {"type": "abilities",
            "actions": [{"name": n, "label": l, "needs": pre, "does": d}
                        for n, (l, pre, _after, d) in ACTIONS.items()],
            "sounds": list(SOUNDS),
            "syntax": SYNTAX}


class CommandError(ValueError):
    """The typed line can't be run; the text says what to type instead."""


def _key(text):
    return re.sub(r"[\s_-]+", " ", text.strip().lower())


_ACTION_WORDS = {}
for _n, (_l, *_rest) in ACTIONS.items():
    _ACTION_WORDS[_key(_n)] = _ACTION_WORDS[_key(_l)] = _n
_ACTION_WORDS.update({"lie": "lie", "down": "lie", "wag": "wag_tail", "howl": "howling",
                      "handshake": "handshake", "paw": "handshake", "twist": "twist_body",
                      "doze": "doze_off", "sleep": "doze_off", "pushup": "push_up"})
_STEPS = {"forward": "forward", "back": "backward", "backward": "backward",
          "left": "left", "right": "right"}
# commands that use the legs, head or motors: only one of them at a time
BODY = {"engage", "standby", "step", "turn", "turn_to", "head", "tilt", "look", "scan",
        "action", "wait"}


def is_stop(text):
    return _key(text) in ("stop", "e stop", "estop", "halt")


def is_hush(text):
    return _key(text) in ("hush", "quiet", "shut up", "stop talking")


def _number(word, what):
    try:
        return float(word.rstrip("°"))
    except ValueError:
        raise CommandError(f'"{word}" is not a number — {what}') from None


def parse_one(text):
    """One command -> (kind, args dict)."""
    raw = text.strip()
    m = re.match(r"(?i)say\b[\s:]*(.*)$", raw, re.S)
    if m:
        words = m.group(1).strip().strip("\"“”'")
        if not words:
            raise CommandError("say what? Example: say Hello there")
        return "say", {"text": words}
    k = _key(raw)
    if is_stop(raw):
        raise CommandError("type stop on its own line")
    if is_hush(raw):
        raise CommandError("type hush on its own line")
    if k in _ACTION_WORDS:
        return "action", {"name": _ACTION_WORDS[k]}
    w = k.split()
    if k in ("engage", "standby"):
        return k, {}
    if w[0] in _STEPS and len(w) <= 3:
        n = _number(w[1], f"example: {w[0]} 2") if len(w) > 1 else 1
        if not 1 <= n <= 5 or n != int(n):
            raise CommandError(f"{w[0]} takes 1 to 5 steps, not {w[1]}. "
                               "To turn by degrees: turn left 45")
        return "step", {"dir": _STEPS[w[0]], "count": int(n)}
    if w[0] == "speed":
        if len(w) == 2 and w[1] in SPEEDS:
            return "speed", {"value": SPEEDS[w[1]]}
        raise CommandError("speeds: normal, slow, careful")
    if w[0] == "scan" and len(w) == 1:
        return "scan", {}
    if w[0] == "sound":
        if len(w) == 2 and w[1] in SOUNDS:
            return "sound", {"name": w[1]}
        raise CommandError("sounds: " + ", ".join(SOUNDS))
    if w[:2] == ["turn", "to"]:
        if len(w) == 3 and w[2] in ("head", "face", "sound"):
            return "turn_to", {"target": w[2]}
        raise CommandError("turn to head, turn to face, or turn to sound")
    if w[:2] == ["head", "tilt"]:
        if len(w) in (3, 4) and w[2] in ("left", "right"):
            d = _number(w[3], "example: head tilt left 20") if len(w) > 3 else 20.0
            return "tilt", {"degrees": -d if w[2] == "left" else d}
        raise CommandError("tilt which way? Example: head tilt left 20")
    if w[0] == "turn":
        if len(w) >= 3 and w[1] in ("left", "right"):
            d = _number(w[2], "example: turn left 45")
            if not 1 <= d <= 180:
                raise CommandError("turn takes 1 to 180 degrees")
            return "turn", {"degrees": -d if w[1] == "left" else d}
        raise CommandError("turn which way? Example: turn left 45")
    if w[0] == "head" or w[0] == "look":
        if len(w) == 2 and w[1] in ("center", "centre", "ahead", "straight"):
            return "head", {"yaw": 0, "pitch": 0}
        if w[0] == "look" and w[-1] in ("face", "person", "sound"):
            return "look", {"target": "sound" if w[-1] == "sound" else "face"}
        if len(w) >= 2 and w[1] in ("left", "right", "up", "down"):
            d = _number(w[2], "example: head left 30") if len(w) > 2 else 15.0
            sign = 1 if w[1] in ("left", "up") else -1
            return "head", {("yaw" if w[1] in ("left", "right") else "pitch"): sign * d}
        raise CommandError("head where? Examples: head left 30, head center, look face")
    if w[0] == "follow":
        if w[1:] in ([], ["face"], ["person"], ["me"], ["on"]):
            return "follow", {"on": True}
        if w[1:] in (["off"], ["stop"]):
            return "follow", {"on": False}
        raise CommandError("type follow face, or follow off")
    if w[0] in ("light", "lights"):
        if w[1:] in (["off"], ["black"]):
            return "light", {"style": "monochromatic", "color": "black"}
        color = next((c for c in w[1:] if c in COLORS), None)
        style = next((STYLES[s] for s in w[1:] if s in STYLES), "breath")
        if color is None:
            raise CommandError("light colours: " + ", ".join(COLORS) + ", off")
        return "light", {"style": style, "color": color}
    if w[0] == "wait":
        s = _number(w[1], "example: wait 2") if len(w) > 1 else 1.0
        if not 0 < s <= MAX_WAIT_S:
            raise CommandError(f"wait takes up to {MAX_WAIT_S:.0f} seconds")
        return "wait", {"seconds": s}
    raise CommandError(f'unknown command "{raw[:40]}" — type an action name, '
                       "or see the command list in the Guide")


def _split(text, seps):
    """Split on any of `seps`, but not inside double quotes."""
    parts, cur, quoted = [], "", False
    for ch in text:
        if ch in "\"“”":
            quoted = not quoted
        if ch in seps and not quoted:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    return [p.strip() for p in parts + [cur] if p.strip()]


def parse_line(text):
    """'sit; say hi & wag tail' -> [[(text, kind, args)], [(..), (..)]].
    The whole line is checked before anything runs."""
    groups = []
    for step in _split(text, ";；\n"):
        group = [(c, *parse_one(c)) for c in _split(step, "&")]
        kinds = [k for _, k, _ in group]
        if sum(k in BODY for k in kinds) > 1:
            raise CommandError(f'"{step}": only one movement at a time — use ; between them')
        if kinds.count("say") > 1:
            raise CommandError(f'"{step}": only one sentence at a time — use ; between them')
        if any(k == "wait" for k in kinds) and len(kinds) > 1:
            raise CommandError("wait can't be combined with & — use ; instead")
        groups.append(group)
    if not groups:
        raise CommandError("type a command first, for example: sit; say Hello")
    if len(groups) > MAX_COMMANDS:
        raise CommandError(f"at most {MAX_COMMANDS} steps in one line (you typed {len(groups)})")
    return groups
