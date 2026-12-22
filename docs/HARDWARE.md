# Hardware facts and traps

Measured on one PiDog: Raspberry Pi 5, Robot HAT 5, robot_hat 2.5.1.

## Motors and walking

- **`speed` is a frame delay, not a percentage.** robot_hat waits
  (1000 - 9.9 x speed) ms per gait frame, and a step is 49 frames: 70 = 15 s per
  step, 90 = 5.3 s, 98 = 1.5 s. The console offers 90 to 98.
- **There is no turn on the spot.** Turns are forward arcs, so they are checked for
  obstacles like Forward.
- **SunFounder's preset actions ignore a stop.** They loop and keep queueing
  moves, and `body_stop()` only empties the queue. `_Stoppable` in `dog.py`
  checks for E-STOP before every queued move.
- **`Pidog.close()` calls `signal.signal`**, which only works on the main thread.
  `_close_pidog()` replaces it.
- **Never restart the service while the dog stands.** Motor power is cut in the
  middle of a pose. `deploy.sh` refuses to.
- **Sitting tips the head down 40 degrees** to look level, and the motor stops at
  -45, so only 5 degrees down are left.
- The legs do not report their position. The page shows the last commanded posture.

## Sensors

- **HAT address.** robot_hat finds the HAT by running `i2cdetect` (in
  `/usr/sbin`). If that is not on PATH it silently assumes 0x14. A HAT at 0x15 then
  reads 0 for everything, and motor commands vanish while the code says "done".
- **A failed I2C read returns 0 V or `False`**, common while the motors work. It is
  not a real reading.
- **Distance is timed by a Python busy-wait.** In the console's own process that
  starved everything else: 11 s steps, frozen video, false stops. It runs in a
  process of its own (`ultrasonic_worker.py`). -1 means no echo within about 3 m,
  -2 a bad echo.
- **The distance sensor is in the head**, so walking centres the head first.
- **The touch pads are at the back (L) and front (R) of the head**, not left/right.
- **Gyro:** SH3001 at 0x36, 16.4 LSB per degree/s, yaw is axis 0. The console
  measures the resting drift again at ENGAGE.

## Camera

- **A fall can knock the camera out** (`ov5647 i2c read error -121`). The Pi only
  looks for a camera when it starts. If it keeps happening, reseat the ribbon cable at
  both ends with the power off.
- **vilib keeps serving its last picture for ever**, so a dead camera looks alive.
  `video.Camera` checks that new pictures arrive.
- **vilib's own web server has no password** and sends about 18 Mbit/s, enough to
  jam a busy Wi-Fi together with the controls. The console never starts it and serves a
  lighter picture itself.

## Sound

- **pico2wave speaks English only.** Given Chinese it reports success and writes an
  empty file. `speech.py` picks an engine per language and checks for silence.
- Recording on this sound card can loop the output back digitally. It does not
  prove that the speaker is audible.

## Network

- **The Pi may also have an IPv6 address**, and browsers try it first. The
  console listens on both.
- Wi-Fi power saving adds delay on some networks. Until the next restart:
  `sudo iw dev wlan0 set power_save off`
