"""GitHub runner entry point. Commit the state and journal together to two refs."""
import argparse
import json
import os
import subprocess
import tempfile
import time
from pathlib import Path
from urllib.request import Request, urlopen

from engine import (TERMINAL, advance, arm, new_state, queue_signals, record, refresh_quotes,
                    restore, save)
from market import STEP, SYMBOLS, market_snapshot

REPO = "farham2021/ATLAS-Trading-Lab"
DASH = "https://alijafarital-atlas-trading-lab.static.hf.space/index.html"
RAW = "https://raw.githubusercontent.com/" + REPO + "/main/data/state.json"
DATA = Path("data")
BACKUP = "refs/heads/journal-backup"
FILES = ("state.json", "journal.jsonl")


def git(*args):
    return subprocess.check_output(["git", *args])


def remote_backup():
    if not git("ls-remote", "--heads", "origin", BACKUP).strip():
        return None
    git("fetch", "--quiet", "origin", BACKUP)
    with tempfile.TemporaryDirectory() as temp:
        for name in FILES:
            (Path(temp) / name).write_bytes(git("show", "FETCH_HEAD:data/" + name))
        return restore(temp)


def load_state(backup):
    if not any((DATA / name).exists() for name in FILES) and not backup:
        # A previously published experiment may never be silently reinitialized.
        if git("log", "-1", "--format=%H", "--", "data/state.json").strip():
            raise ValueError("Both primary and backup are missing")
        return new_state(), []
    try:
        current = restore(DATA)
    except (OSError, KeyError, ValueError):
        if not backup:
            raise
        state, events = backup
        save(DATA, state, events)
        print("Recovered primary journal from verified GitHub backup", flush=True)
        return state, events
    if backup and current[0]["sha256"] != backup[0]["sha256"]:
        raise ValueError("Primary/backup journal disagreement")
    return current


def fetch_public(url):
    request = Request(url, headers={"User-Agent": "ATLAS-paper-lab-check/1.0", "Cache-Control": "no-cache"})
    with urlopen(request, timeout=20) as response:
        if response.status != 200:
            raise ValueError(f"{url} returned {response.status}")
        return response.read()


def check_dashboard():
    html = fetch_public(DASH + "?check=" + str(time.time_ns()))
    if b'content="atlas-paper-lab-v1"' not in html or RAW.encode() not in html:
        raise ValueError("Deployed dashboard identity or public data URL mismatch")


def public_state_matches(state):
    for delay in (0, 3, 8, 15):
        if delay:
            time.sleep(delay)
        public = json.loads(fetch_public(RAW + "?check=" + str(time.time_ns())))
        if public.get("sha256") == state["sha256"]:
            return
    raise ValueError("Public state does not match the verified journal")


def publish(state, events):
    save(DATA, state, events)
    local, rows = restore(DATA)
    if local["sha256"] != state["sha256"] or rows != events:
        raise ValueError("Journal round trip failed")
    git("add", "--", "data/state.json", "data/journal.jsonl")
    if git("diff", "--cached", "--name-only").strip():
        git("commit", "-q", "-m", "Record paper laboratory " + state["status"].lower())
    git("push", "--atomic", "origin", "HEAD:refs/heads/main", "HEAD:" + BACKUP)
    other = remote_backup()
    if not other or other[0]["sha256"] != state["sha256"] or other[1] != events:
        raise ValueError("Remote backup readback failed")


def run(mode):
    backup = remote_backup()
    state, events = load_state(backup)
    if state["status"] in TERMINAL:
        return state
    if mode == "tick" and state["status"] == "READY":
        # Observe two distinct scheduler invocations before arming the clock.
        if os.environ.get("GITHUB_EVENT_NAME") != "schedule":
            return state
        now = int(time.time())
        previous = state.get("scheduled_probe")
        state["scheduled_probe"] = now
        gap = now - previous if previous else None
        record(events, "SCHEDULER_PROBE", now, interval_seconds=gap)
        mode = "start" if gap and 0 < gap <= 1800 and backup and state["validation"].get("ok") else "validate"
    if mode == "start" and state["status"] == "ACTIVE":
        return state
    if mode in {"validate", "start"}:
        check_dashboard()
    if mode == "start":
        if not backup or not state["validation"].get("ok"):
            raise ValueError("An independent validated GitHub backup is required")
        public_state_matches(state)
    now = int(time.time())
    expired = state["end"] is not None and (now - 20) // STEP * STEP >= state["end"]
    cutoff, data, decisions = market_snapshot(now, cutoff=state["end"] if expired else None,
                                             want_signals=not expired)
    if len(data) != len(SYMBOLS) or len(SYMBOLS) != 24:
        raise ValueError("24 live instruments required")
    if not expired and int(time.time()) - cutoff > STEP + 150:
        raise ValueError("Data became stale during fetch")
    if state["status"] == "ACTIVE":
        advance(state, events, data, cutoff)
    quote_cutoff = min(cutoff, state["cursor"]) if state["status"] in TERMINAL else cutoff
    if state["status"] in TERMINAL and quote_cutoff < cutoff:
        decisions = {}
    refresh_quotes(state, data, decisions, quote_cutoff)
    now = int(time.time())
    if mode in {"validate", "start"}:
        state["validation"] = {"ok": True, "at": now, "assets": len(data), "bars_at": cutoff,
                               "backup_read": bool(backup), "dashboard": DASH,
                               "run": os.environ.get("GITHUB_RUN_ID")}
        if state["status"] == "READY":
            record(events, "VALIDATE", now, assets=len(data), bars_at=cutoff,
                   run=state["validation"]["run"], backup_read=bool(backup))
    if mode == "start":
        arm(state, events, now)
    if state["status"] == "ACTIVE" and not expired:
        queue_signals(state, events, decisions, now)
    state["observed"] = now
    publish(state, events)
    print(json.dumps({k: state[k] for k in ("status", "start", "end", "cursor", "equity", "journal_count", "sha256")}), flush=True)
    return state


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("mode", choices=("validate", "start", "tick"))
    args = parser.parse_args()
    state = run(args.mode)
    if output := os.environ.get("GITHUB_OUTPUT"):
        with open(output, "a") as stream:
            print("finished=" + str(state["status"] in TERMINAL).lower(), file=stream)
