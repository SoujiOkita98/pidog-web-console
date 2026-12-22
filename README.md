# PiDog Console

A web page to drive a [SunFounder PiDog](https://github.com/sunfounder/pidog):
live camera, every sensor, walking, 24 actions, speech and lights on one screen.

![The console: camera picture on the left, the dog's state, sensors and log on the right, all controls below](docs/console.png)

*The console running on the simulated dog, with a photo from a real PiDog's camera.*

It is built for two kinds of operator: a person, and an AI agent that looks at
the screen and clicks. Every control is one labelled click, and the page always
says what the dog is doing, whether a control is available, and how the last
command ended.

> **This moves a real robot.** Use it on the floor: the distance sensor sees
> walls and objects but not drop-offs, so the dog will walk off a table. Keep
> fingers and cables away from the legs, and know where E-STOP is (the red
> button or the Space key) before you click ENGAGE.

This is an independent project, not affiliated with SunFounder.

## What it does

- **Walk:** 1, 3 or 5 steps per click, or hold W A S D to keep walking. The gyro
  keeps it straight. Turn by angle, or toward a face, a sound or where the head
  points.
- **Head:** click the picture to look there, follow a face, scan for distances.
- **Command box:** `sit; look face; say Hello & wag tail; forward 2`
- **Speech** in English and Chinese, five sounds, lights.
- **Noticed:** faces, touch, sounds, objects coming close, being picked up.
- **Safety:** E-STOP from any open page, stops within 20 cm of an obstacle, stops when
  the page loses contact, refuses to move after a fall, one driver at a time.

The full list, with the exact words, is in the Guide on the page.

## Try it without a dog

Needs Python 3.11 or newer.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
PIDOG_MOCK=1 .venv/bin/python server.py
```

Open http://localhost:8080. A simulated dog answers every command; there is no
camera picture.

## Install it on the dog

Developed on one PiDog: Raspberry Pi 5, Robot HAT 5, Python 3.11. Other
versions are untested.

1. Follow SunFounder's instructions to assemble and calibrate the dog and to
   install `robot-hat`, `vilib` and `pidog` for the system Python. Check that
   their own examples run.
2. For speech: `sudo apt install espeak alsa-utils`, and `libttspico-utils` if
   your system has it (a nicer English voice). Face features need `mediapipe`.
3. Set up SSH key login from your computer to the Pi. The setup script also
   uses `sudo` there without typing a password.
4. From your computer:

```bash
./deploy.sh user@raspberrypi.local
```

The script copies the code, installs a service named `pidog-console` that starts
with the Pi, and tells you how to read the password. The dog stays still until
you click ENGAGE.

## Password and network

The console makes up a password on its first start and keeps it on the dog in
`~/.config/pidog-console/password`. Without it nobody can open the page, watch
the camera or send a command. Commands from other web pages are refused too.

Traffic is plain HTTP, so someone who can record your network's traffic can
read the password. Use a network you trust, and never forward the port to the
internet.

## Settings

Put them in `/etc/pidog-console.env` on the Pi, one `NAME=value` per line, then
restart the service while the dog is in STANDBY.

| Name | Meaning | Default |
|---|---|---|
| `PIDOG_PASSWORD` | your own password | made up on first start |
| `PIDOG_NO_PASSWORD` | `1` turns the password off: anyone on the network can drive | off |
| `PIDOG_ALLOWED_HOSTS` | extra domain names the console answers to, comma-separated | none |
| `PIDOG_PORT` | web port (`deploy.sh` expects 8080) | 8080 |
| `PIDOG_VIDEO_FPS`, `PIDOG_VIDEO_QUALITY` | camera picture: rate, JPEG quality | 12, 70 |
| `PIDOG_FACES_PER_S` | face checks per second, `0` turns them off | 4 |
| `PIDOG_CAMERA_FOV` | lens angle in degrees, `width,height` | 54,41 |
| `PIDOG_GYRO_SIGN` | `-1` if turning left makes Heading go up | 1 |
| `PIDOG_VOICE_BOOST_DB` | how much louder the voice is made | 12 |
| `PIDOG_ZH_VOICE` | path of a Piper voice for more natural Chinese | none |
| `PIDOG_TAKEOVER_UNITS` | services to pause while the console drives the dog | none |

## Code

| File | Role |
|---|---|
| `server.py` | web server, control link, safety rules |
| `access.py` | password and website check |
| `dog.py` | the real dog and the simulated one |
| `abilities.py` | the one list of actions and command words |
| `drive.py`, `gait.py` | hold-to-walk, straight walking by gyro |
| `vision.py`, `senses.py`, `video.py`, `speech.py` | faces, events, camera, voice |
| `static/` | the page: plain HTML, CSS and JavaScript, no build step |

Run the tests (simulated dog only):

```bash
.venv/bin/python -m pytest -q tests
```

[docs/HARDWARE.md](docs/HARDWARE.md) lists hardware traps that each cost real
time. Worth reading before you change `dog.py`.

## Licence

GPL-2.0-or-later, see [LICENSE](LICENSE). The console runs on SunFounder's
`pidog` and `vilib` (GPL-2.0) and `robot-hat` (GPL-3.0), which you install
separately. Bundled in `static/vendor`: the Barlow font (SIL OFL) and
Anime.js (MIT), each with its own licence file.
