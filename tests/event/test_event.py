#!/usr/bin/env python3
"""Offline tests for docker/event/event.py.

No ffmpeg, no relay, no nginx. ffmpeg is a fake process; the feed is a playlist file this
suite writes; the clock and sleep are fakes. What a viewer is served is decided by a MODEL
of the rendered nginx rules for the event channel - 503 while `gap` exists, the feed while
`on-air` exists, the standby otherwise - so each test asks what the wall shows, not
whether a file was written.
"""
import importlib.util
import json
import re
import shutil
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
spec = importlib.util.spec_from_file_location("event", ROOT / "docker" / "event" / "event.py")
ev = importlib.util.module_from_spec(spec)
sys.modules["event"] = ev   # dataclasses resolve annotations through sys.modules
spec.loader.exec_module(ev)

ENTRY = "1_z9af9mxz"
T0 = 1_800_000_000.0


class FakePuller:
    def __init__(self):
        self.alive = False
        self.starts: list[list[str]] = []
        self.stops = 0

    def running(self):
        return self.alive

    def start(self, argv, entry):
        self.starts.append(argv)
        self.alive = True

    def stop(self):
        if self.alive:
            self.stops += 1
        self.alive = False


class Rig:
    """A daemon wired to a temporary directory, a fake clock and a fake ffmpeg."""

    def __init__(self, test, **overrides):
        self.dir = Path(tempfile.mkdtemp())
        test.addCleanup(shutil.rmtree, self.dir)
        (self.dir / "control").mkdir()
        (self.dir / "state").mkdir()
        (self.dir / "hls" / "live-events-feed").mkdir(parents=True)
        values = dict(
            control=self.dir / "control" / "event", state_dir=self.dir / "state",
            hls_dir=self.dir / "hls", feed_path="live-events-feed", srt_host="stream-relay",
            srt_port=8890, partner_id="1449362", stale_seconds=120.0, gap_seconds=30.0,
            max_hours=6.0, poll_seconds=2.0, restart_backoff=10.0,
        )
        values.update(overrides)
        self.s = ev.Settings(**values)
        self.t = T0
        self.seen_during_sleep: list[str] = []
        self.logs: list[str] = []
        self.puller = FakePuller()
        self.d = ev.Daemon(self.s, puller=self.puller, now=lambda: self.t,
                           sleep=self._sleep, log=self.logs.append)
        self.seq = 0

    def _sleep(self, seconds):
        self.seen_during_sleep.append(self.served())
        self.t += seconds

    def served(self) -> str:
        """The model of nginx for /hls/live-events/main_stream.m3u8."""
        if self.s.gap.exists():
            return "503"
        if self.s.on_air.exists():
            return "feed"
        return "standby"

    def arm(self, entry=ENTRY, since=None):
        since = T0 if since is None else since
        self.s.control.write_text(json.dumps({
            "entry": entry, "since": datetime.fromtimestamp(since, timezone.utc).isoformat(),
            "by": "test",
        }))

    def disarm(self):
        self.s.control.unlink()

    def feed_writes(self):
        """MediaMTX writes one more segment."""
        self.seq += 1
        segs = "".join(f"#EXTINF:4.0,\nseg{self.seq + i}.ts\n" for i in range(7))
        self.s.feed_playlist.write_text(
            f"#EXTM3U\n#EXT-X-TARGETDURATION:4\n#EXT-X-MEDIA-SEQUENCE:{self.seq}\n{segs}")

    def tick(self, advance=4.0):
        self.d.tick()
        self.d.write_status()
        self.t += advance

    def status(self):
        return json.loads(self.s.status.read_text())


class Idle(unittest.TestCase):
    def test_nothing_armed_shows_the_standby_and_starts_nothing(self):
        r = Rig(self)
        r.tick()
        self.assertEqual(r.served(), "standby")
        self.assertEqual(r.puller.starts, [])
        self.assertEqual(r.status()["phase"], "idle")

    def test_a_bad_entry_id_is_not_an_arming(self):
        r = Rig(self)
        for bad in ["1_short", "x_abcdefgh", "1_abcdefgh; rm -rf /", "../../etc", ""]:
            r.arm(entry=bad)
            r.tick()
            self.assertEqual(r.puller.starts, [], bad)
            self.assertEqual(r.status()["phase"], "idle", bad)
            self.assertIn("not a Kaltura entry ID", r.status()["error"], bad)

    def test_a_control_file_that_is_not_json_is_not_an_arming(self):
        r = Rig(self)
        r.s.control.write_text("entry=1_z9af9mxz\n")
        r.tick()
        self.assertEqual(r.puller.starts, [])
        self.assertIn("not JSON", r.status()["error"])


class GoingOnAir(unittest.TestCase):
    def test_armed_pulls_the_entry_with_an_argument_list(self):
        r = Rig(self)
        r.arm()
        r.tick()
        argv = r.puller.starts[0]
        self.assertEqual(argv[0], "ffmpeg")
        self.assertIn("https://cdnapisec.kaltura.com/p/1449362/sp/144936200/playManifest/"
                      f"entryId/{ENTRY}/format/applehttp/protocol/https/a.m3u8", argv)
        self.assertEqual(argv[argv.index("-c") + 1], "copy")
        self.assertEqual(argv[-1], "srt://stream-relay:8890?streamid=publish:live-events-feed&pkt_size=1316")
        self.assertEqual(r.status()["phase"], "waiting")
        self.assertEqual(r.served(), "standby")

    def test_waits_until_the_feed_has_advanced_twice(self):
        r = Rig(self)
        r.arm()
        r.tick()
        r.feed_writes(); r.tick()   # first sight: a position, no advance
        r.feed_writes(); r.tick()   # one advance
        self.assertEqual(r.served(), "standby")
        r.feed_writes(); r.tick()   # two
        self.assertEqual(r.served(), "feed")
        self.assertEqual(r.status()["phase"], "on-air")

    def test_a_playlist_left_over_from_an_earlier_feed_never_goes_on_air(self):
        r = Rig(self)
        r.feed_writes()             # stale, from some earlier publisher
        r.arm()
        for _ in range(20):
            r.tick()
        self.assertEqual(r.served(), "standby")
        self.assertEqual(r.status()["phase"], "waiting")

    def test_switching_on_answers_503_for_the_gap_and_never_shows_standby_then_feed(self):
        r = Rig(self)
        r.arm()
        for _ in range(4):
            r.feed_writes(); r.tick()
        self.assertEqual(set(r.seen_during_sleep), {"503"})
        self.assertEqual(r.t - T0 >= 30, True)
        self.assertFalse(r.s.gap.exists())

    def test_no_gap_when_gap_seconds_is_zero(self):
        r = Rig(self, gap_seconds=0.0)
        r.arm()
        for _ in range(4):
            r.feed_writes(); r.tick()
        self.assertEqual(r.served(), "feed")
        self.assertEqual(r.seen_during_sleep, [])


def on_air(test, **overrides) -> Rig:
    r = Rig(test, **overrides)
    r.arm()
    for _ in range(4):
        r.feed_writes(); r.tick()
    test.assertEqual(r.served(), "feed")
    return r


class ComingOff(unittest.TestCase):
    def test_feed_stops_returns_to_standby_after_stale_seconds(self):
        r = on_air(self)
        r.tick(advance=60)
        self.assertEqual(r.served(), "feed")         # 60s quiet: still on
        r.tick(advance=61)
        r.tick()
        self.assertEqual(r.served(), "standby")
        st = r.status()
        self.assertEqual(st["phase"], "ended")
        self.assertIn("feed stopped", st["ended_reason"])
        self.assertFalse(r.puller.alive)
        self.assertEqual(set(r.seen_during_sleep), {"503"})

    def test_after_ending_a_resumed_feed_does_not_come_back_by_itself(self):
        r = on_air(self)
        r.tick(advance=200)
        r.tick()
        self.assertEqual(r.status()["phase"], "ended")
        for _ in range(10):
            r.feed_writes(); r.tick()
        self.assertEqual(r.served(), "standby")
        self.assertEqual(r.status()["phase"], "ended")

    def test_arming_again_after_an_end_starts_over(self):
        r = on_air(self)
        r.tick(advance=200)
        r.tick()
        r.arm(since=r.t)
        r.tick()
        self.assertEqual(r.status()["phase"], "waiting")
        for _ in range(3):
            r.feed_writes(); r.tick()
        self.assertEqual(r.served(), "feed")

    def test_time_limit_returns_to_standby_even_with_a_live_feed(self):
        r = on_air(self, max_hours=1.0)
        r.t = T0 + 3601
        r.feed_writes(); r.tick()
        self.assertEqual(r.served(), "standby")
        self.assertIn("time limit", r.status()["ended_reason"])

    def test_disarming_returns_to_standby_with_the_gap_and_stops_ffmpeg(self):
        r = on_air(self)
        r.disarm()
        r.tick()
        self.assertEqual(r.served(), "standby")
        self.assertEqual(r.seen_during_sleep[-1], "503")
        self.assertFalse(r.puller.alive)
        self.assertEqual(r.status()["phase"], "idle")

    def test_disarming_clears_an_end_so_the_next_event_is_not_blocked(self):
        r = on_air(self)
        r.tick(advance=200); r.tick()
        self.assertTrue(r.s.ended.exists())
        r.disarm(); r.tick()
        self.assertFalse(r.s.ended.exists())

    def test_rearming_with_a_different_entry_goes_through_standby(self):
        r = on_air(self)
        r.arm(entry="1_kt4nchs4", since=r.t)
        r.tick()
        self.assertEqual(r.served(), "standby")
        self.assertEqual(r.status()["phase"], "waiting")
        self.assertIn("1_kt4nchs4", r.puller.starts[-1][r.puller.starts[-1].index("-i") + 1])

    def test_status_keeps_updating_through_the_gap(self):
        r = Rig(self)
        r.arm()
        seen = []
        real_sleep = r._sleep
        def sleep(seconds):
            st = json.loads(r.s.status.read_text())
            seen.append((st["phase"], st["updated"]))
            real_sleep(seconds)
        r.d.sleep = sleep
        for _ in range(4):
            r.feed_writes(); r.tick()
        phases = {p for p, _ in seen}
        self.assertEqual(phases, {"switching-on"})
        self.assertGreaterEqual(len({u for _, u in seen}), 15)   # 30s gap, 2s polls

    def test_shutdown_leaves_no_gap_behind(self):
        r = on_air(self)
        r.d.go_to_standby("stopping (SIGTERM)", gap=False)
        self.assertEqual(r.served(), "standby")
        self.assertFalse(r.s.gap.exists())


class Restarts(unittest.TestCase):
    def test_ffmpeg_that_exits_is_restarted_after_the_backoff_not_before(self):
        r = Rig(self)
        r.arm()
        r.tick(advance=4)
        r.puller.alive = False
        r.tick(advance=4)            # 4s after start: inside the 10s backoff
        self.assertEqual(len(r.puller.starts), 1)
        r.tick(advance=4)            # 8s
        r.tick()                     # 12s
        self.assertEqual(len(r.puller.starts), 2)

    def test_a_restarted_container_does_not_leave_a_stale_feed_on_air(self):
        r = on_air(self)
        fresh = ev.Daemon(r.s, puller=FakePuller(), now=lambda: r.t, sleep=r._sleep,
                          log=r.logs.append)
        fresh.startup()
        self.assertEqual(r.served(), "standby")
        self.assertFalse(r.s.gap.exists())

    def test_a_restarted_container_still_honours_an_end(self):
        r = on_air(self)
        r.tick(advance=200); r.tick()
        fresh_puller = FakePuller()
        fresh = ev.Daemon(r.s, puller=fresh_puller, now=lambda: r.t, sleep=r._sleep,
                          log=r.logs.append)
        fresh.startup()
        fresh.tick()
        self.assertEqual(fresh.phase, "ended")
        self.assertEqual(fresh_puller.starts, [])


class Settings(unittest.TestCase):
    def setUp(self):
        import os
        self._saved = dict(os.environ)
        self.addCleanup(lambda: (os.environ.clear(), os.environ.update(self._saved)))

    def test_refuses_to_start_without_a_partner_id(self):
        import os
        os.environ.pop("KALTURA_PARTNER_ID", None)
        with self.assertRaises(SystemExit):
            ev.Settings.from_env()

    def test_refuses_a_feed_path_that_is_not_a_relay_path(self):
        import os
        os.environ.update(KALTURA_PARTNER_ID="1449362", FEED_PATH="../hls")
        with self.assertRaises(SystemExit):
            ev.Settings.from_env()

    def test_accepts_the_defaults_with_a_partner_id(self):
        import os
        os.environ.update(KALTURA_PARTNER_ID="1449362")
        s = ev.Settings.from_env()
        self.assertEqual(s.feed_path, "live-events-feed")
        self.assertEqual(s.stale_seconds, 120)


class Image(unittest.TestCase):
    def test_uid_matches_what_relay_apply_creates_the_state_dir_for(self):
        dockerfile = (ROOT / "docker" / "event" / "Dockerfile").read_text()
        apply = (ROOT / "host" / "bin" / "relay-apply.sh").read_text()
        uid = re.search(r"adduser -D -u (\d+) event", dockerfile).group(1)
        self.assertTrue(f"EVENT_UID={uid}" in apply, f"relay-apply.sh does not set EVENT_UID={uid}")


if __name__ == "__main__":
    unittest.main(verbosity=1)
