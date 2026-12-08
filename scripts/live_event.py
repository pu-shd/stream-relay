#!/usr/bin/env python3
"""Arm a live event on the event channel, disarm it, or say what it is doing.

    live_event.py on     --env <deploy.env> --entry <kaltura entry id> [--reason TEXT] [--wait SECONDS]
    live_event.py off    --env <deploy.env>
    live_event.py status --env <deploy.env>

Runs ON the relay host, as the Actions runner's account, from the live-event workflow.
Like maintenance.py it needs no sudo: it writes one control file in the directory
relay-apply.sh gave that account. The relay-event container does the rest - pulls the
entry, puts it on air once it is advancing, and returns to the standby by itself when
the feed stops or the time limit passes (docker/event/event.py).

  on      Arms the entry, then waits up to --wait seconds for it to go on air and checks
          through nginx that viewers are being served the feed. If the broadcast has not
          started yet that is NOT a failure: the event stays armed and goes on air by
          itself once the feed is advancing. Run it as early as you like.

  off     Disarms. The container switches back to the standby (with the same 503 gap
          the maintenance slate uses) and stops pulling. Waits until that is done.

  status  What the container reports, and what viewers are being served.

Exit: 0 done (or armed and waiting), 1 refused or failed (and why), 2 misconfigured.

The entry ID is validated here AND in the container. It never reaches a shell in either.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ENTRY_ID = re.compile(r"^[01]_[a-z0-9]{8}$")
SEGMENT = re.compile(r"^[^#\s]\S*$", re.M)


class Refused(Exception):
    pass


class Misconfigured(Exception):
    pass


def read_env(path: str) -> dict:
    env: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError as exc:
        raise Misconfigured(f"cannot read {path}: {exc}") from exc
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k] = v
    return env


class Config:
    def __init__(self, env: dict):
        def need(key: str) -> str:
            v = env.get(key, "")
            if not v:
                raise Misconfigured(
                    f"{key} is not in deploy.env. The config repo predates live events, "
                    "or render-relay.py was not re-run."
                )
            return v

        self.maintenance_dir = Path(need("RELAY_MAINTENANCE_DIR"))
        self.event_dir = Path(need("RELAY_EVENT_DIR"))
        self.channel = need("RELAY_EVENT_CHANNEL")
        self.feed = need("RELAY_EVENT_FEED")
        self.host = need("RELAY_HOST")
        self.http_path = env.get("RELAY_HTTP_PATH", "/hls/")
        self.gap_seconds = int(env.get("EVENT_GAP_SECONDS", "30"))

    @property
    def control(self) -> Path:
        return self.maintenance_dir / "event"

    @property
    def status_file(self) -> Path:
        return self.event_dir / "status.json"


# --- the outside world, replaceable in tests --------------------------------------------

def fetch_through_nginx(cfg: Config, path: str) -> tuple[int, str]:
    """GET through nginx as a viewer would; see maintenance.py for why --resolve."""
    r = subprocess.run(
        ["curl", "-s", "--max-time", "10", "--resolve", f"{cfg.host}:443:127.0.0.1",
         "-w", "\n%{http_code}", f"https://{cfg.host}{path}"],
        capture_output=True, text=True, timeout=20, check=False,
    )
    body, _, code = r.stdout.rpartition("\n")
    try:
        return int(code), body
    except ValueError:
        return 0, r.stderr.strip()


# --- pieces -----------------------------------------------------------------------------

def write_atomically(path: Path, text: str) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def read_status(cfg: Config, now: float) -> dict:
    """The container's own report. Refuses if it is missing or not being updated: an
    armed event with nobody watching it is worse than no event."""
    try:
        st = json.loads(cfg.status_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise Refused(
            f"{cfg.status_file} does not exist: the relay-event container is not running, "
            "or the deploy that adds it has not run. docker logs relay-event --tail 30"
        ) from None
    except (OSError, ValueError) as exc:
        raise Refused(f"cannot read {cfg.status_file}: {exc}") from exc
    try:
        age = now - datetime.fromisoformat(st["updated"]).timestamp()
    except (KeyError, ValueError, TypeError):
        raise Refused(f"{cfg.status_file} has no valid 'updated' time") from None
    if age > 30:
        raise Refused(
            f"the relay-event container last reported {age:.0f}s ago; it is stuck or "
            "stopped. docker logs relay-event --tail 30"
        )
    return st


def serving(cfg: Config, fetch) -> tuple[int, str]:
    """(status, "feed" | "standby" | "?"): what viewers of the event channel get.

    The feed's own playlist is read through /hls-live/, which bypasses the switch; if the
    channel's playlist names the same segments, viewers are on the feed."""
    code, body = fetch(cfg, f"{cfg.http_path}{cfg.channel}/main_stream.m3u8")
    if code != 200:
        return code, "?"
    fcode, fbody = fetch(cfg, f"/hls-live/{cfg.feed}/main_stream.m3u8")
    channel_segs = set(SEGMENT.findall(body))
    if fcode == 200 and channel_segs and channel_segs & set(SEGMENT.findall(fbody)):
        return code, "feed"
    return code, "standby"


def describe(st: dict) -> list[str]:
    phase = st.get("phase")
    lines = [f"Event container: {phase}"
             + (f", entry {st['entry']}" if st.get("entry") else "")
             + (f", armed since {st['armed_since']}" if st.get("armed_since") else "")]
    if st.get("ffmpeg_running") is not None and phase != "idle":
        lines.append(f"  pulling: {'yes' if st['ffmpeg_running'] else 'no'}; "
                     f"feed advanced {st.get('feed_advances', 0)} times"
                     + (f", last {st['seconds_since_advance']}s ago"
                        if st.get("seconds_since_advance") is not None else ""))
    if st.get("ended_reason"):
        lines.append(f"  ended: {st['ended_reason']}")
    if st.get("error"):
        lines.append(f"  error: {st['error']}")
    return lines


# --- actions ----------------------------------------------------------------------------

def do_on(cfg, fetch, now, sleep, entry, by, reason, run, wait, out) -> list[str]:
    if not ENTRY_ID.match(entry):
        raise Refused(f"{entry!r} is not a Kaltura entry ID (like 1_abcd1234). Ask AV "
                      "Services for the entry ID behind the Media Central link.")
    read_status(cfg, now())   # refuse up front if nothing would act on the arming

    write_atomically(cfg.control, json.dumps({
        "entry": entry,
        "since": datetime.fromtimestamp(now(), timezone.utc).isoformat(),
        "by": by, "reason": reason, "run": run,
    }) + "\n")
    out.append(f"ARMED: entry {entry}.")

    deadline = now() + wait
    st: dict = {}
    while True:
        st = read_status(cfg, now())
        if st.get("entry") == entry and st.get("phase") == "on-air" and not st.get("gap"):
            break
        if st.get("entry") == entry and st.get("phase") == "ended":
            out += describe(st)
            raise Refused("the event ended before this run finished; arm it again once the "
                          "broadcast is running")
        if now() >= deadline:
            out += describe(st)
            out.append(
                f"Not on air after {wait}s. The event STAYS ARMED and goes on air by itself "
                "once the broadcast is advancing; check with action=status. If the "
                "broadcast is already running, the entry ID may be wrong, or the stream "
                "may need more than the Media Central password.")
            return out
        sleep(5)

    code, what = serving(cfg, fetch)
    out += describe(st)
    if (code, what) != (200, "feed"):
        raise Refused(f"the container reports on air, but viewers of {cfg.channel} are "
                      f"served: {what} (HTTP {code}). Has the deploy that adds live events "
                      "reached nginx?")
    out.append(f"ON AIR: {cfg.channel} is showing entry {entry}.")
    out.append("  Back to standby with: gh workflow run live-event.yml -f action=off "
               "(or it returns by itself once the feed stops).")
    return out


def do_off(cfg, fetch, now, sleep, out) -> list[str]:
    try:
        cfg.control.unlink()
        out.append("DISARMED.")
    except FileNotFoundError:
        out.append("Nothing was armed.")
    deadline = now() + cfg.gap_seconds + 30
    while True:
        st = read_status(cfg, now())
        if st.get("phase") == "idle" and not st.get("on_air") and not st.get("gap"):
            break
        if now() >= deadline:
            out += describe(st)
            raise Refused("the event container has not returned to the standby. "
                          "docker logs relay-event --tail 30")
        sleep(2)
    code, what = serving(cfg, fetch)
    if (code, what) != (200, "standby"):
        raise Refused(f"disarmed, but viewers of {cfg.channel} are served: {what} "
                      f"(HTTP {code})")
    out.append(f"STANDBY: {cfg.channel} is back on its standby.")
    return out


def do_status(cfg, fetch, now, out) -> list[str]:
    try:
        armed = json.loads(cfg.control.read_text(encoding="utf-8"))
        out.append(f"Armed: entry {armed.get('entry')} since {armed.get('since')}"
                   + (f" by {armed['by']}" if armed.get("by") else "")
                   + (f" ({armed['reason']})" if armed.get("reason") else ""))
    except FileNotFoundError:
        out.append("Armed: no")
    except (OSError, ValueError) as exc:
        out.append(f"Armed: control file unreadable ({exc})")
    try:
        out += describe(read_status(cfg, now()))
    except Refused as exc:
        out.append(f"Event container: cannot tell: {exc}")
    code, what = serving(cfg, fetch)
    out.append(f"Viewers of {cfg.channel} are being served: {what} (HTTP {code})")
    return out


def main(argv=None, *, fetch=fetch_through_nginx, sleep=time.sleep, now=time.time) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("action", choices=["on", "off", "status"])
    ap.add_argument("--env", required=True, help="the department's deploy.env")
    ap.add_argument("--entry", default="")
    ap.add_argument("--reason", default="")
    ap.add_argument("--wait", type=int, default=240)
    args = ap.parse_args(argv)

    lines: list[str] = []
    try:
        cfg = Config(read_env(args.env))
        if not cfg.maintenance_dir.is_dir():
            raise Misconfigured(f"{cfg.maintenance_dir} does not exist; relay-apply.sh creates it")
        by = os.environ.get("GITHUB_ACTOR") or os.environ.get("USER") or "unknown"
        run = ""
        if os.environ.get("GITHUB_RUN_ID"):
            run = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                   f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/"
                   f"{os.environ['GITHUB_RUN_ID']}")
        if args.action == "on":
            do_on(cfg, fetch, now, sleep, args.entry, by, args.reason, run, args.wait, lines)
        elif args.action == "off":
            do_off(cfg, fetch, now, sleep, lines)
        else:
            do_status(cfg, fetch, now, lines)
    except Misconfigured as exc:
        print(f"MISCONFIGURED: {exc}")
        return 2
    except Refused as exc:
        if lines:
            print("\n".join(lines))
        print(f"REFUSED: {exc}")
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    sys.exit(main())
