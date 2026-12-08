#!/usr/bin/env python3
"""Put a live event on one channel, and take it off again by itself when the feed stops.

Runs all the time, next to the relay, and does nothing until an operator arms it. The
operator's tool (scripts/live_event.py, run from the live-event workflow) writes one
control file; this daemon owns everything after that:

  armed     The control file names a Kaltura entry. ffmpeg pulls that entry's public HLS
            manifest and pushes it, unchanged (-c copy), into the relay's feed path over
            SRT. MediaMTX admits a publisher on that path from this container's /32 only.

  on air    Once the feed's media sequence has advanced twice, nginx is told to serve the
            feed in place of the channel (the `on-air` file). Never before: a source that
            is not live yet never reaches the wall.

  ended     The feed made no new segment for STALE_SECONDS, or the event passed
            MAX_HOURS: back to the standby, and it STAYS there until the operator arms
            again. A broadcaster who stops and restarts an hour later does not reappear on
            the wall unannounced.

  idle      The control file is gone: back to the standby if on air, ffmpeg stopped.

WHY THE GAP. Both directions are a jump between two MediaMTX media sequences that have
nothing to do with each other, so either can go backwards, which a player is entitled to
reject. As with the maintenance slate, playlists answer 503 for GAP_SECONDS around each
switch: the shape players already survive every time a producer reconnects.

WHY ffmpeg AND NOT MediaMTX's OWN HLS CLIENT. Tried first, against a live Kaltura entry on
2026-12-08: it played, then about a minute in the HLS muxer crashed with "unable to
extract DTS: too many reordered frames (56)" and every viewer's session went with it.
ffmpeg copying the same stream into the path over SRT ran clean.

Exit status is never "done": this runs until stopped. It never raises out of a tick, so a
bad control file or an unreadable playlist is a line in the log and in status.json, not a
restart loop.
"""
from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

# Kaltura entry IDs: a partition digit, an underscore, eight lower-case alphanumerics.
ENTRY_ID = re.compile(r"^[01]_[a-z0-9]{8}$")
PARTNER_ID = re.compile(r"^[0-9]{3,10}$")
MEDIA_SEQUENCE = re.compile(r"^#EXT-X-MEDIA-SEQUENCE:(\d+)\s*$", re.M)
SEGMENT_LINE = re.compile(r"^[^#\s].*$", re.M)


def env(name: str, default: str) -> str:
    return os.environ.get(name, default)


@dataclass
class Settings:
    control: Path
    state_dir: Path
    hls_dir: Path
    feed_path: str
    srt_host: str
    srt_port: int
    partner_id: str
    stale_seconds: float
    gap_seconds: float
    max_hours: float
    poll_seconds: float
    restart_backoff: float

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls(
            control=Path(env("CONTROL_FILE", "/control/event")),
            state_dir=Path(env("STATE_DIR", "/state")),
            hls_dir=Path(env("HLS_DIR", "/hls")),
            feed_path=env("FEED_PATH", "live-events-feed"),
            srt_host=env("SRT_HOST", "stream-relay"),
            srt_port=int(env("SRT_PORT", "8890")),
            partner_id=env("KALTURA_PARTNER_ID", ""),
            stale_seconds=float(env("STALE_SECONDS", "120")),
            gap_seconds=float(env("GAP_SECONDS", "30")),
            max_hours=float(env("MAX_HOURS", "6")),
            poll_seconds=float(env("POLL_SECONDS", "2")),
            restart_backoff=float(env("RESTART_BACKOFF_SECONDS", "10")),
        )
        # Fail at start-up on a bad setting, not mid-event.
        if not PARTNER_ID.match(s.partner_id):
            raise SystemExit(f"event: KALTURA_PARTNER_ID {s.partner_id!r} is not a partner id")
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", s.feed_path):
            raise SystemExit(f"event: FEED_PATH {s.feed_path!r} is not a relay path")
        for name in ("stale_seconds", "max_hours", "poll_seconds"):
            if getattr(s, name) <= 0:
                raise SystemExit(f"event: {name.upper()} must be positive")
        if s.gap_seconds < 0:
            raise SystemExit("event: GAP_SECONDS must not be negative")
        return s

    @property
    def on_air(self) -> Path:
        return self.state_dir / "on-air"

    @property
    def gap(self) -> Path:
        return self.state_dir / "gap"

    @property
    def status(self) -> Path:
        return self.state_dir / "status.json"

    @property
    def ended(self) -> Path:
        return self.state_dir / "ended.json"

    @property
    def feed_playlist(self) -> Path:
        return self.hls_dir / self.feed_path / "main_stream.m3u8"


def manifest_url(partner_id: str, entry: str) -> str:
    """Kaltura's public live HLS manifest. No session: it is what the University's own
    players fetch. Only ever built from a validated entry ID and partner ID."""
    return (f"https://cdnapisec.kaltura.com/p/{partner_id}/sp/{partner_id}00/playManifest/"
            f"entryId/{entry}/format/applehttp/protocol/https/a.m3u8")


def ffmpeg_argv(s: Settings, entry: str) -> list[str]:
    """An argument list, never a shell string: the entry ID is validated, but nothing
    from the control file is ever interpreted by a shell regardless."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "warning", "-nostdin",
        # Give up on a read that stalls for 20s, so a dead source restarts rather than
        # hanging forever with the process still "running".
        "-rw_timeout", "20000000",
        "-re", "-i", manifest_url(s.partner_id, entry),
        "-c", "copy", "-f", "mpegts",
        f"srt://{s.srt_host}:{s.srt_port}?streamid=publish:{s.feed_path}&pkt_size=1316",
    ]


def read_control(path: Path) -> tuple[dict | None, str | None]:
    """(control, error). control is {"entry", "since", ...} or None when disarmed."""
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"cannot read {path}: {exc}"
    try:
        data = json.loads(raw)
    except ValueError:
        return None, f"{path} is not JSON; ignoring it (the event is NOT armed)"
    if not isinstance(data, dict):
        return None, f"{path} is not a JSON object; ignoring it"
    entry = str(data.get("entry", ""))
    if not ENTRY_ID.match(entry):
        return None, f"{path} names entry {entry!r}, which is not a Kaltura entry ID; ignoring it"
    try:
        since = datetime.fromisoformat(str(data.get("since", "")))
    except ValueError:
        return None, f"{path} has no valid 'since'; ignoring it"
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    data["entry"] = entry
    data["since_ts"] = since.timestamp()
    return data, None


def feed_position(playlist: Path) -> int | None:
    """The sequence number of the newest segment in the feed's playlist, or None.

    Media sequence plus segment count, not the playlist's mtime: MediaMTX can rewrite an
    unchanged playlist, and a sequence only moves when a new segment exists."""
    try:
        text = playlist.read_text(encoding="utf-8")
    except OSError:
        return None
    m = MEDIA_SEQUENCE.search(text)
    if not m:
        return None
    return int(m.group(1)) + len(SEGMENT_LINE.findall(text))


def write_atomically(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def unlink(path: Path) -> None:
    try:
        path.unlink()
    except FileNotFoundError:
        pass


def iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, timezone.utc).isoformat()


class Puller:
    """The ffmpeg process. Replaceable in tests."""

    def __init__(self):
        self.proc: subprocess.Popen | None = None
        self.entry: str | None = None

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, argv: list[str], entry: str) -> None:
        self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL)
        self.entry = entry

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self.proc = None
        self.entry = None


class Daemon:
    def __init__(self, s: Settings, puller=None, now=time.time, sleep=time.sleep, log=None):
        self.s = s
        self.puller = puller or Puller()
        self.now = now
        self.sleep = sleep
        self.log = log or (lambda msg: print(f"event: {msg}", flush=True))
        self.key: tuple | None = None        # (entry, since) of the arming being served
        self.position: int | None = None
        self.advances = 0                    # times the feed moved since this arming
        self.last_advance: float | None = None
        self.last_start: float | None = None
        self.error: str | None = None
        self.phase = "idle"

    # --- persistent state -----------------------------------------------------------

    def ended_key(self) -> tuple | None:
        try:
            d = json.loads(self.s.ended.read_text(encoding="utf-8"))
            return (d["entry"], d["since_ts"])
        except (OSError, ValueError, KeyError, TypeError):
            return None

    def mark_ended(self, control: dict, reason: str) -> None:
        write_atomically(self.s.ended, json.dumps({
            "entry": control["entry"], "since_ts": control["since_ts"],
            "reason": reason, "at": iso(self.now()),
        }) + "\n")

    def ended_reason(self) -> str | None:
        try:
            return json.loads(self.s.ended.read_text(encoding="utf-8")).get("reason")
        except (OSError, ValueError, AttributeError):
            return None

    # --- switching ------------------------------------------------------------------

    def go_on_air(self) -> None:
        # Gap first, then the flag: there is no instant at which a player gets the feed's
        # playlist straight after the standby's.
        if self.s.gap_seconds > 0:
            write_atomically(self.s.gap, "switching to the event\n")
        write_atomically(self.s.on_air, json.dumps({"entry": self.key[0], "at": iso(self.now())}) + "\n")
        if self.s.gap_seconds > 0:
            self._wait_out_gap("switching-on")
        unlink(self.s.gap)
        self.log(f"ON AIR: {self.key[0]}")

    def go_to_standby(self, why: str, gap: bool = True) -> None:
        if self.s.on_air.exists():
            gap = gap and self.s.gap_seconds > 0
            if gap:
                write_atomically(self.s.gap, "switching to the standby\n")
            unlink(self.s.on_air)
            if gap:
                self._wait_out_gap("switching-off")
            self.log(f"back to the standby: {why}")
        unlink(self.s.gap)

    def _wait_out_gap(self, phase: str) -> None:
        """Sleep through the gap in poll-sized steps, reporting as it goes: a status
        that stopped updating for the whole gap reads as a stuck container to the
        workflow and to the healthcheck."""
        self.phase = phase
        end = self.now() + self.s.gap_seconds
        while True:
            try:
                self.write_status()
            except OSError as exc:
                self.log(f"cannot write status: {exc}")
            left = end - self.now()
            if left <= 0:
                return
            self.sleep(min(self.s.poll_seconds, left))

    def startup(self) -> None:
        """Whatever was on air before a restart is not known to be live now."""
        self.go_to_standby("the event container restarted")

    # --- one pass -------------------------------------------------------------------

    def tick(self) -> None:
        now = self.now()
        control, self.error = read_control(self.s.control)
        if self.error:
            self.log(self.error)

        if control is None:
            if self.key is not None or self.s.on_air.exists():
                self.go_to_standby("disarmed")
            self.puller.stop()
            unlink(self.s.ended)
            self._reset(None)
            self.phase = "idle"
            return

        key = (control["entry"], control["since_ts"])
        if key != self.key:
            # A new arming, or a different entry: start from nothing. Switching straight
            # from one feed to another without the checks would skip them.
            if self.s.on_air.exists():
                self.go_to_standby("re-armed")
            self.puller.stop()
            self._reset(key)
            self.log(f"armed: entry {control['entry']}")

        if self.ended_key() == key:
            self.puller.stop()
            self.phase = "ended"
            return

        if now - control["since_ts"] > self.s.max_hours * 3600:
            self.go_to_standby(f"past the {self.s.max_hours:g}h time limit")
            self.puller.stop()
            self.mark_ended(control, f"time limit ({self.s.max_hours:g}h)")
            self.phase = "ended"
            return

        backoff_over = self.last_start is None or now - self.last_start >= self.s.restart_backoff
        if not self.puller.running() and backoff_over:
            if self.last_start is not None:
                self.log("ffmpeg is not running; restarting it")
            self.puller.start(ffmpeg_argv(self.s, control["entry"]), control["entry"])
            self.last_start = now

        pos = feed_position(self.s.feed_playlist)
        if pos is not None and pos != self.position:
            if self.position is not None:
                self.advances += 1
                self.last_advance = now
            self.position = pos

        if self.s.on_air.exists():
            quiet = now - (self.last_advance or self.last_start or now)
            if quiet >= self.s.stale_seconds:
                self.go_to_standby(f"no new segment for {quiet:.0f}s")
                self.puller.stop()
                self.mark_ended(control, f"feed stopped ({quiet:.0f}s without a new segment)")
                self.phase = "ended"
                return
            self.phase = "on-air"
            return

        self.phase = "waiting"
        # Two advances: one could be the last segment of a playlist left over from an
        # earlier publisher; two means something is writing it now.
        fresh = self.last_advance is not None and now - self.last_advance < self.s.stale_seconds
        if self.advances >= 2 and fresh:
            self.go_on_air()
            self.phase = "on-air"

    def _reset(self, key: tuple | None) -> None:
        self.key = key
        self.position = None
        self.advances = 0
        self.last_advance = None
        self.last_start = None

    def write_status(self) -> None:
        now = self.now()
        write_atomically(self.s.status, json.dumps({
            "updated": iso(now),
            "phase": self.phase,
            "entry": self.key[0] if self.key else None,
            "armed_since": iso(self.key[1]) if self.key else None,
            "on_air": self.s.on_air.exists(),
            "gap": self.s.gap.exists(),
            "ffmpeg_running": self.puller.running(),
            "feed_advances": self.advances,
            "seconds_since_advance": None if self.last_advance is None
            else round(now - self.last_advance, 1),
            "ended_reason": self.ended_reason() if self.phase == "ended" else None,
            "error": self.error,
            "stale_seconds": self.s.stale_seconds,
            "max_hours": self.s.max_hours,
        }, indent=1) + "\n")

    def run(self) -> None:
        self.startup()
        while True:
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - one bad pass must not end the loop
                self.error = f"tick failed: {exc!r}"
                self.log(self.error)
            try:
                self.write_status()
            except OSError as exc:
                self.log(f"cannot write status: {exc}")
            self.sleep(self.s.poll_seconds)


def main() -> int:
    s = Settings.from_env()
    if not s.state_dir.is_dir() or not os.access(s.state_dir, os.W_OK):
        raise SystemExit(f"event: {s.state_dir} is not a writable directory")
    d = Daemon(s)

    def _stop(signum, _frame):
        # Leave the wall on the standby, not on a feed nobody is watching over. WITHOUT
        # the gap: `docker stop` allows 10s, and a container killed mid-gap would leave
        # the channel's playlists answering 503 until it next starts.
        d.puller.stop()
        d.go_to_standby(f"stopping ({signal.Signals(signum).name})", gap=False)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    d.log(f"watching {s.control}; feed path {s.feed_path}; "
          f"stale after {s.stale_seconds:g}s; time limit {s.max_hours:g}h")
    d.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
