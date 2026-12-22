"""Standalone ultrasonic reader, run as a child process by dog.py.

The HC-SR04-style sensor is timed by busy-waiting on the echo pin in Python.
Inside the console process that spin holds the interpreter lock and starves
every other thread (gait, camera, web server, gyro). In its own process it
costs nothing to them. Prints one line per reading: "<unix_ts> <cm>", where
cm is -1 for "no echo within ~3 m" and -2 for a fault.
"""
import sys
import time

from robot_hat import Pin, Ultrasonic

PERIOD = 0.08   # ~12 readings per second


def open_sensor(wait_s=5.0):
    """The pins can still be held for a moment by the process we replace."""
    deadline = time.time() + wait_s
    while True:
        try:
            return Ultrasonic(Pin("D1"), Pin("D0"), timeout=0.017)
        except Exception as e:
            if time.time() > deadline:
                sys.stderr.write(f"ultrasonic: cannot open pins: {e}\n")
                raise
            time.sleep(0.3)


def main():
    sensor = open_sensor()
    while True:
        try:
            cm = float(sensor.read(times=3))
        except Exception:
            cm = -2.0
        sys.stdout.write(f"PIDOG_DIST {time.time():.3f} {cm:.1f}\n")
        sys.stdout.flush()
        time.sleep(PERIOD)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
