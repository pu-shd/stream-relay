#!/usr/bin/env python3
"""Offline tests for scripts/live_event.py, the operator's side of a live event.

The relay-event container is stood in for by a status.json this suite writes; nginx by a
model that serves the feed's segments while `on-air` exists and the standby's otherwise.
"""
import importlib.util
import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
spec = importlib.util.spec_from_file_location("live_event", ROOT / "scripts" / "live_event.py")
le = importlib.util.module_from_spec(spec)
spec.loader.exec_module(le)

T0 = 1_800_000_000.0
FEED = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:3\n#EXTINF:4,\naaaa_main_seg3.ts\n#EXTINF:4,\naaaa_main_seg4.ts\n"
STANDBY = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:900\n#EXTINF:4,\nbbbb_main_seg900.ts\n"


class Rig:
    def __init__(self, test):
        self.dir = Path(tempfile.mkdtemp())
        test.addCleanup(shutil.rmtree, self.dir)
        (self.dir / "maint").mkdir()
        (self.dir / "event").mkdir()
        self.env = self.dir / "deploy.env"
        self.env.write_text(
            f"RELAY_MAINTENANCE_DIR={self.dir / 'maint'}\nRELAY_EVENT_DIR={self.dir / 'event'}\n"
            "RELAY_EVENT_CHANNEL=live-events\nRELAY_EVENT_FEED=live-events-feed\n"
            "RELAY_HOST=relay.example\nEVENT_GAP_SECONDS=30\n")
        self.t = T0
        self.on_air = False
        self.container = "idle"    # what the fake container does on each sleep
        self.alive = True
        self.status("idle")

    @property
    def control(self):
        return self.dir / "maint" / "event"

    def status(self, phase, **extra):
        data = {"updated": datetime.fromtimestamp(self.t, timezone.utc).isoformat(),
                "phase": phase, "on_air": self.on_air, "gap": False}
        if self.control.exists():
            data["entry"] = json.loads(self.control.read_text())["entry"]
        data.update(extra)
        (self.dir / "event" / "status.json").write_text(json.dumps(data))

    def sleep(self, seconds):
        self.t += seconds
        if not self.alive:
            return
        armed = self.control.exists()
        if self.container == "goes-on-air" and armed:
            self.on_air = True
            self.status("on-air")
        elif self.container == "waits" and armed:
            self.status("waiting")
        elif not armed:
            self.on_air = False
            self.status("idle")
        else:
            self.status(self.container)

    def fetch(self, cfg, path):
        if path.startswith("/hls-live/live-events-feed/"):
            return 200, FEED
        if path.startswith("/hls/live-events/"):
            return 200, FEED if self.on_air else STANDBY
        return 404, ""

    def run(self, *argv):
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = le.main([*argv, "--env", str(self.env)], fetch=self.fetch,
                         sleep=self.sleep, now=lambda: self.t)
        return rc, buf.getvalue()


class On(unittest.TestCase):
    def test_rejects_a_bad_entry_without_arming(self):
        r = Rig(self)
        for bad in ["", "1_short", "https://mediacentrallive.princeton.edu/x", "1_abcdefgh;id"]:
            rc, out = r.run("on", "--entry", bad)
            self.assertEqual(rc, 1, bad)
            self.assertIn("not a Kaltura entry ID", out)
            self.assertFalse(r.control.exists())

    def test_refuses_when_the_container_is_not_reporting(self):
        r = Rig(self)
        r.t += 120                       # status.json is now two minutes old
        rc, out = r.run("on", "--entry", "1_z9af9mxz")
        self.assertEqual(rc, 1)
        self.assertIn("stuck or stopped", out)
        self.assertFalse(r.control.exists())

    def test_goes_on_air_and_confirms_viewers_get_the_feed(self):
        r = Rig(self)
        r.container = "goes-on-air"
        rc, out = r.run("on", "--entry", "1_z9af9mxz", "--reason", "seminar")
        self.assertEqual(rc, 0, out)
        self.assertIn("ON AIR", out)
        armed = json.loads(r.control.read_text())
        self.assertEqual(armed["entry"], "1_z9af9mxz")
        self.assertEqual(armed["reason"], "seminar")

    def test_a_broadcast_that_has_not_started_stays_armed_and_succeeds(self):
        r = Rig(self)
        r.container = "waits"
        rc, out = r.run("on", "--entry", "1_z9af9mxz", "--wait", "30")
        self.assertEqual(rc, 0, out)
        self.assertIn("STAYS ARMED", out)
        self.assertTrue(r.control.exists())

    def test_on_air_but_nginx_not_switching_is_a_failure(self):
        r = Rig(self)
        r.container = "goes-on-air"
        r.fetch = lambda cfg, path: (200, STANDBY if path.startswith("/hls/") else FEED)
        rc, out = r.run("on", "--entry", "1_z9af9mxz")
        self.assertEqual(rc, 1)
        self.assertIn("served: standby", out)


class Off(unittest.TestCase):
    def test_disarms_and_confirms_the_standby(self):
        r = Rig(self)
        r.container = "goes-on-air"
        r.run("on", "--entry", "1_z9af9mxz")
        rc, out = r.run("off")
        self.assertEqual(rc, 0, out)
        self.assertIn("STANDBY", out)
        self.assertFalse(r.control.exists())

    def test_off_when_nothing_is_armed_is_fine(self):
        r = Rig(self)
        rc, out = r.run("off")
        self.assertEqual(rc, 0, out)
        self.assertIn("Nothing was armed", out)

    def test_a_container_that_never_returns_is_a_failure(self):
        r = Rig(self)
        r.container = "goes-on-air"
        r.run("on", "--entry", "1_z9af9mxz")
        r.alive = False
        rc, out = r.run("off")
        self.assertEqual(rc, 1)
        self.assertIn("stuck or stopped", out)


class Status(unittest.TestCase):
    def test_reports_armed_container_and_viewers(self):
        r = Rig(self)
        r.container = "goes-on-air"
        r.run("on", "--entry", "1_z9af9mxz")
        r.status("on-air", feed_advances=12, seconds_since_advance=3.9, ffmpeg_running=True)
        rc, out = r.run("status")
        self.assertEqual(rc, 0)
        self.assertIn("Armed: entry 1_z9af9mxz", out)
        self.assertIn("on-air", out)
        self.assertIn("served: feed", out)

    def test_missing_config_is_misconfigured(self):
        r = Rig(self)
        r.env.write_text("RELAY_HOST=x\n")
        rc, out = r.run("status")
        self.assertEqual(rc, 2)
        self.assertIn("RELAY_MAINTENANCE_DIR", out)


if __name__ == "__main__":
    unittest.main(verbosity=1)
