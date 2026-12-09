# Water leak monitor for the Raspberry Pi project.
# Gima Ndasi and Sao Barbu - IUP
#
# How it works: a sensor gives a moisture number, the detector decides if
# there is really a leak, and the notifiers send the alert.
#
# python leak_monitor.py --demo          run a fake leak
# python leak_monitor.py --interactive   start/stop a leak with the keyboard
# python -m unittest leak_monitor -v     run the tests

import argparse
import json
import random
import smtplib
import sys
import threading
import time
import unittest
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from email.message import EmailMessage


# ---------- sensors ----------
# read() returns a number from 0.0 (dry) to 1.0 (wet)

class Sensor:
    name = "sensor"

    def read(self):
        raise NotImplementedError


class SimulatedSensor(Sensor):
    # fake sensor with a little random noise
    def __init__(self, name="under-sink", noise=0.02, ramp_rate=0.15):
        self.name = name
        self.noise = noise
        self.ramp_rate = ramp_rate   # how fast the wetness goes up or down
        self.target = 0.0
        self.level = 0.0

    def start_leak(self, severity=0.9):
        self.target = severity

    def stop_leak(self):
        self.target = 0.0

    def read(self):
        if self.level < self.target:
            self.level = min(self.target, self.level + self.ramp_rate)
        elif self.level > self.target:
            self.level = max(self.target, self.level - self.ramp_rate)
        value = self.level + random.uniform(-self.noise, self.noise)
        return max(0.0, min(1.0, value))


class ScriptedSensor(Sensor):
    # returns a fixed list of readings, used for testing
    def __init__(self, readings, name="scripted"):
        self.name = name
        self.readings = list(readings)
        self.i = 0

    def read(self):
        value = self.readings[min(self.i, len(self.readings) - 1)]
        self.i += 1
        return value


class RaspberryPiSensor(Sensor):
    # TODO: fill this in once we have the real sensor.
    # With a digital moisture module it would use gpiozero, something like:
    #   from gpiozero import DigitalInputDevice
    #   pin = DigitalInputDevice(17)
    #   return 0.0 if pin.value else 1.0
    # (check whether the module goes LOW or HIGH when wet)
    def read(self):
        raise NotImplementedError("hardware not connected yet")


# ---------- detector ----------

@dataclass
class Event:
    kind: str       # LEAK_DETECTED, LEAK_CLEARED or REMINDER
    sensor: str
    level: float
    time: datetime

    def message(self):
        stamp = self.time.strftime("%Y-%m-%d %H:%M:%S")
        if self.kind == "LEAK_DETECTED":
            return f"[{stamp}] Water detected at {self.sensor} (level {self.level:.0%})"
        if self.kind == "LEAK_CLEARED":
            return f"[{stamp}] Water cleared at {self.sensor}, sensor is dry again"
        return f"[{stamp}] Still leaking at {self.sensor} (level {self.level:.0%})"


class LeakDetector:
    # threshold: reading at or above this counts as wet
    # confirm_count: wet readings in a row needed before we call it a leak
    # clear_count: dry readings in a row needed before we call it cleared
    # reminder_every: seconds between reminders while still leaking
    def __init__(self, sensor, notifiers, threshold=0.5, confirm_count=3,
                 clear_count=5, reminder_every=60, clock=datetime.now):
        self.sensor = sensor
        self.notifiers = notifiers
        self.threshold = threshold
        self.confirm_count = confirm_count
        self.clear_count = clear_count
        self.reminder_every = reminder_every
        self.clock = clock
        self.leaking = False
        self.wet_streak = 0
        self.dry_streak = 0
        self.last_alert = None

    def send_event(self, kind, level):
        event = Event(kind, self.sensor.name, level, self.clock())
        for n in self.notifiers:
            try:
                n.send(event)
            except Exception as err:
                # if one notifier fails the others should still work
                print("notifier failed:", n.__class__.__name__, err, file=sys.stderr)
        self.last_alert = self.clock()
        return event

    def step(self):
        # one reading; returns an Event if something happened, else None
        level = self.sensor.read()

        if level >= self.threshold:
            self.wet_streak += 1
            self.dry_streak = 0
        else:
            self.dry_streak += 1
            self.wet_streak = 0

        if not self.leaking and self.wet_streak >= self.confirm_count:
            self.leaking = True
            return self.send_event("LEAK_DETECTED", level)

        if self.leaking:
            if self.dry_streak >= self.clear_count:
                self.leaking = False
                return self.send_event("LEAK_CLEARED", level)
            if self.reminder_every is not None and self.last_alert is not None:
                waited = (self.clock() - self.last_alert).total_seconds()
                if waited >= self.reminder_every:
                    return self.send_event("REMINDER", level)
        return None

    def run(self, interval=1.0, stop=None):
        stop = stop or threading.Event()
        while not stop.is_set():
            self.step()
            stop.wait(interval)


# ---------- notifiers ----------

class Notifier:
    def send(self, event):
        raise NotImplementedError


class ConsoleNotifier(Notifier):
    def send(self, event):
        print(event.message())


class FileLogNotifier(Notifier):
    # writes one json line per event
    def __init__(self, path="leak_log.jsonl"):
        self.path = path

    def send(self, event):
        record = {"time": event.time.isoformat(), "event": event.kind,
                  "sensor": event.sensor, "level": round(event.level, 3)}
        with open(self.path, "a") as f:
            f.write(json.dumps(record) + "\n")


class NtfyNotifier(Notifier):
    # push notification to a phone using ntfy.sh (install the ntfy app and
    # subscribe to the same topic name)
    def __init__(self, topic, server="https://ntfy.sh"):
        self.url = server + "/" + topic

    def send(self, event):
        priority = "urgent" if event.kind == "LEAK_DETECTED" else "default"
        req = urllib.request.Request(
            self.url, data=event.message().encode("utf-8"), method="POST",
            headers={"Title": "Leak monitor: " + event.kind,
                     "Priority": priority, "Tags": "droplet"})
        urllib.request.urlopen(req, timeout=10)


class EmailNotifier(Notifier):
    # for gmail use an app password, not the real password
    def __init__(self, host, port, user, password, to):
        self.host = host
        self.port = port
        self.user = user
        self.password = password
        self.to = to

    def send(self, event):
        msg = EmailMessage()
        msg["Subject"] = f"Leak monitor: {event.kind} at {event.sensor}"
        msg["From"] = self.user
        msg["To"] = self.to
        msg.set_content(event.message())
        with smtplib.SMTP_SSL(self.host, self.port) as s:
            s.login(self.user, self.password)
            s.send_message(msg)


class RecordingNotifier(Notifier):
    # keeps events in a list, used by the tests
    def __init__(self):
        self.events = []

    def send(self, event):
        self.events.append(event)


# ---------- running it ----------

def make_notifiers(args):
    notifiers = [ConsoleNotifier(), FileLogNotifier(args.log)]
    if args.ntfy:
        notifiers.append(NtfyNotifier(args.ntfy))
    return notifiers


def run_demo(args):
    # leak starts at 3s and gets fixed at 14s
    sensor = SimulatedSensor()
    detector = LeakDetector(sensor, make_notifiers(args), reminder_every=6)
    print("Demo: leak starts at 3s, fixed at 14s")
    for t in range(30):
        if t == 3:
            sensor.start_leak()
        if t == 14:
            sensor.stop_leak()
        detector.step()
        time.sleep(1)


def run_interactive(args):
    sensor = SimulatedSensor()
    detector = LeakDetector(sensor, make_notifiers(args), reminder_every=15)
    stop = threading.Event()
    threading.Thread(target=detector.run, args=(1.0, stop), daemon=True).start()
    print("l = start leak, f = fix leak, q = quit")
    try:
        while True:
            cmd = input("> ").strip().lower()
            if cmd == "l":
                sensor.start_leak()
            elif cmd == "f":
                sensor.stop_leak()
            elif cmd == "q":
                break
    except (EOFError, KeyboardInterrupt):
        pass
    stop.set()


def main():
    parser = argparse.ArgumentParser(description="Water leak monitor")
    parser.add_argument("--demo", action="store_true", help="run a fake leak")
    parser.add_argument("--interactive", action="store_true", help="control the leak by keyboard")
    parser.add_argument("--ntfy", metavar="TOPIC", help="also send phone alerts through ntfy.sh")
    parser.add_argument("--log", default="leak_log.jsonl", help="log file name")
    args = parser.parse_args()
    if args.interactive:
        run_interactive(args)
    else:
        run_demo(args)


# ---------- tests ----------

class FakeClock:
    def __init__(self):
        self.t = datetime(2026, 1, 1, 12, 0, 0)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


class DetectorTests(unittest.TestCase):
    def make(self, readings, **kw):
        rec = RecordingNotifier()
        det = LeakDetector(ScriptedSensor(readings), [rec], **kw)
        return det, rec

    def test_dry_sensor_never_alerts(self):
        det, rec = self.make([0.0] * 20)
        for _ in range(20):
            det.step()
        self.assertEqual(rec.events, [])

    def test_single_spike_is_ignored(self):
        det, rec = self.make([0, 0, 0.9, 0, 0, 0, 0])
        for _ in range(7):
            det.step()
        self.assertEqual(rec.events, [])

    def test_sustained_wetness_triggers_one_alert(self):
        det, rec = self.make([0.9] * 10, reminder_every=None)
        for _ in range(10):
            det.step()
        self.assertEqual([e.kind for e in rec.events], ["LEAK_DETECTED"])

    def test_alert_fires_exactly_on_confirm_count(self):
        det, rec = self.make([0.9] * 5, confirm_count=3)
        det.step()
        det.step()
        self.assertEqual(rec.events, [])
        det.step()
        self.assertEqual(len(rec.events), 1)

    def test_leak_clears_after_dry_streak(self):
        det, rec = self.make([0.9] * 3 + [0.0] * 5, reminder_every=None)
        for _ in range(8):
            det.step()
        self.assertEqual([e.kind for e in rec.events], ["LEAK_DETECTED", "LEAK_CLEARED"])

    def test_brief_dry_blip_does_not_clear(self):
        det, rec = self.make([0.9] * 3 + [0.0, 0.9, 0.9, 0.9, 0.9], reminder_every=None)
        for _ in range(8):
            det.step()
        self.assertEqual([e.kind for e in rec.events], ["LEAK_DETECTED"])

    def test_reminders_are_rate_limited(self):
        clock = FakeClock()
        rec = RecordingNotifier()
        det = LeakDetector(ScriptedSensor([0.9] * 50), [rec], reminder_every=60, clock=clock)
        for _ in range(3):
            det.step()
        clock.advance(30)
        det.step()
        self.assertEqual(len(rec.events), 1)   # too soon for a reminder
        clock.advance(31)
        det.step()
        self.assertEqual([e.kind for e in rec.events], ["LEAK_DETECTED", "REMINDER"])

    def test_failing_notifier_does_not_block_others(self):
        class Broken(Notifier):
            def send(self, event):
                raise RuntimeError("network down")
        rec = RecordingNotifier()
        det = LeakDetector(ScriptedSensor([0.9] * 3), [Broken(), rec])
        for _ in range(3):
            det.step()
        self.assertEqual(len(rec.events), 1)

    def test_simulated_sensor_ramps_and_stays_in_range(self):
        s = SimulatedSensor()
        self.assertLess(s.read(), 0.1)
        s.start_leak(0.9)
        values = [s.read() for _ in range(10)]
        self.assertTrue(all(0.0 <= v <= 1.0 for v in values))
        self.assertGreater(values[-1], 0.7)


if __name__ == "__main__":
    main()
