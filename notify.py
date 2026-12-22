#!/usr/bin/env python3
"""notify - messages to Home Assistant through a webhook, shared by convert.py,
the web service and the OnFailure units of the web service and the alignment workers.

Two kinds of message:
  notify_ha(summary, ok)         always sends (the one-off summary of convert.py run)
  notify_once(key, summary)      sends only when `key` is not already "reported";
                                 clear(key) after a recovery re-arms it

The "once" part exists because a worker that is down stays down: one message
per fault is information, one per request is noise that gets muted. State is a
file per key in the state directory, so it survives a restart of the service.
When that directory cannot be written, the failure is logged and a per-process
memory takes over: a broken flag must never break the job that reports, and
must not turn into a message per request either.

As a command (used by the systemd units):
  notify.py once KEY "text"      notify_once
  notify.py clear KEY            clear
  notify.py failed [--user] UNIT the message for a unit that systemd gave up on
                                 (called by subtitle-align-failed@.service, OnFailure=);
                                 --user for a user unit
  notify.py recovered UNIT       the unit started fine again: the next failure is news again
"""

import json
import logging
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

log = logging.getLogger("notify")

_KEY = re.compile(r"^[a-z0-9-]{1,40}$")


def notify_ha(summary: str, ok: bool) -> bool:
    """Sends the line as a POST to Home Assistant, when HA_WEBHOOK_URL is set
    (blueprint §6). Not set means nothing happens and that is not an error: this
    is an optional message, not a requirement. Returns whether it was delivered.

    The webhook URL is a secret (it carries the webhook id): only from the
    environment, never in a log line. When logging, the URL is cut down to
    scheme and host name. urllib from the standard library is enough for one
    simple POST, so no new dependency.
    """
    url = os.environ.get("HA_WEBHOOK_URL", "").strip()
    if not url:
        return False
    parts = urlsplit(url)
    short = f"{parts.scheme}://{parts.hostname}" if parts.hostname else "(unreadable url)"
    body = json.dumps({"summary": summary, "ok": ok}).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST",
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            log.info("message to HA (%s) sent, status %s", short, r.status)
            return True
    except (urllib.error.URLError, OSError, ValueError) as e:
        # The run itself is over by now: a failed message must not change the
        # exit code, that would hide the real outcome (failed files or not)
        # behind a different kind of fault (an unreachable Home Assistant).
        log.error("message to HA (%s) failed: %s", short, e)
        return False


# Keys reported by this process, for when the flag file cannot be written (a
# service whose sandbox has no writable state directory). Lost at restart, which
# at worst gives one repeated message.
_reported_in_memory = set()


def _state_dir(state_dir: Optional[Path] = None) -> Path:
    # STATE_DIRECTORY is set by systemd for a unit with StateDirectory=. The
    # home directory fallback is for a run by hand; under ProtectHome=yes it
    # does not exist, hence the explicit NOTIFY_STATE_DIR in between.
    d = state_dir or Path(os.environ.get("STATE_DIRECTORY", "").split(":")[0] or
                          os.environ.get("NOTIFY_STATE_DIR") or Path.home() / ".local" / "state" / "subtitle-sync")
    d = Path(d)
    d.mkdir(parents=True, exist_ok=True)
    return d


def state_dir() -> Path:
    """The state directory of this service, made if needed; pending.py keeps its queue in it."""
    return _state_dir()


def _flag(key: str, state_dir: Optional[Path]) -> Path:
    if not _KEY.match(key):
        # the key becomes a file name; refuse anything that is not a plain word
        raise ValueError(f"notification key {key!r} must match [a-z0-9-]{{1,40}}")
    return _state_dir(state_dir) / f"notified-{key}"


def notify_once(key: str, summary: str, ok: bool = False, state_dir: Optional[Path] = None) -> bool:
    """True when a message was sent now. Not marked as reported when sending
    failed (HA down), so the next occurrence tries again."""
    try:
        flag = _flag(key, state_dir)
    except OSError as e:
        flag = None
        log.error("cannot use the state directory for %s (%s); remembering it in memory only. "
                  "Fix: give the unit StateDirectory=subtitle-sync or set NOTIFY_STATE_DIR to a writable directory", key, e)
    if key in _reported_in_memory or (flag is not None and flag.exists()):
        log.info("fault %s already reported, no new message", key)
        return False
    if not notify_ha(summary, ok):
        return False
    _reported_in_memory.add(key)
    if flag is not None:
        try:
            flag.write_text("")
            os.chmod(flag, 0o644)
        except OSError as e:
            log.error("message for %s was sent but the flag %s cannot be written (%s); "
                      "this process will not repeat it, a restart might", key, flag, e)
    return True


def is_reported(key: str) -> bool:
    """Whether notify_once would stay silent for this key."""
    try:
        return key in _reported_in_memory or _flag(key, None).exists()
    except OSError:
        return key in _reported_in_memory


def clear(key: str, state_dir: Optional[Path] = None) -> None:
    _reported_in_memory.discard(key)
    try:
        flag = _flag(key, state_dir)
        flag.unlink()
        log.info("fault %s recovered, next fault will be reported again", key)
    except FileNotFoundError:
        pass
    except OSError as e:
        # Called after every successful job: it must not turn a good job into a failed one.
        log.error("cannot clear the flag for %s (%s); the next fault of this kind may stay unreported "
                  "until the state directory is writable", key, e)


# What to do, per worker unit, with the machine named: the message arrives on a
# phone, far from any of the machines involved. The name comes from
# ALIGN_LOCAL_LABEL in the env file of the machine that runs the unit.
UNIT_MESSAGES = {
    "subtitle-align.service":
        "Spraakuitlijning op de GPU staat uit; de CPU-worker neemt het over (trager). Eerst: op {here} "
        "`journalctl --user -u subtitle-align -n 50 --no-pager`",
    "subtitle-sync-align.service":
        "Spraakuitlijning op {here} staat uit na herhaalde fouten. Eerst: op {here} "
        "`journalctl -u subtitle-sync-align -n 50 --no-pager`, daarna "
        "`sudo systemctl reset-failed subtitle-sync-align`",
    "subtitle-sync.service":
        "De sync-pagina op {here} staat stil na herhaalde fouten en start niet meer vanzelf. Eerst: op {here} "
        "`journalctl -u subtitle-sync -n 50 --no-pager`, daarna "
        "`sudo systemctl reset-failed subtitle-sync; sudo systemctl start subtitle-sync`",
}


def unit_message(unit: str) -> str:
    here = os.environ.get("ALIGN_LOCAL_LABEL", "").strip()[:40] or "this machine"
    return UNIT_MESSAGES[unit].format(here=here)


def _unit_key(unit: str) -> str:
    return "unit-" + re.sub(r"[^a-z0-9]+", "-", unit.lower().removesuffix(".service")).strip("-")[:30]


def gave_up(unit: str, user: bool) -> bool:
    """OnFailure= fires on every failed run, also the ones systemd restarts a
    moment later (measured: 4 handler runs for 4 crashes; the first three see
    the unit "activating", only the last one "failed"). A message for a crash
    that heals itself would train the reader to ignore them, so only the last counts."""
    cmd = ["systemctl"] + (["--user"] if user else []) + ["show", "-p", "ActiveState", "--value", unit]
    try:
        state = subprocess.run(cmd, capture_output=True, text=True, timeout=10, check=True).stdout.strip()
    except (subprocess.SubprocessError, OSError) as e:
        # Cannot tell: better one message too many than a silent dead worker.
        log.warning("cannot read the state of %s (%s); reporting it as failed", unit, e)
        return True
    return state == "failed"


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
    try:
        if len(argv) == 3 and argv[0] == "once":
            notify_once(argv[1], argv[2])
        elif len(argv) == 2 and argv[0] == "clear":
            clear(argv[1])
        elif len(argv) in (2, 3) and argv[0] in ("failed", "recovered"):
            user = len(argv) == 3 and argv[1] == "--user"
            if len(argv) == 3 and not user:
                print(__doc__, file=sys.stderr)
                return 2
            unit = argv[-1]
            if unit not in UNIT_MESSAGES:
                print(f"notify.py: unknown unit {unit[:60]!r}; known: {', '.join(UNIT_MESSAGES)}", file=sys.stderr)
                return 2
            if argv[0] == "failed":
                if gave_up(unit, user):
                    notify_once(_unit_key(unit), unit_message(unit))
                else:
                    log.info("%s failed but systemd is restarting it; no message yet", unit)
            else:
                clear(_unit_key(unit))
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except (ValueError, OSError) as e:
        print(f"notify.py: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
