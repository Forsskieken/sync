"""gpu_claim - client for ga-gate, the program that shares the GPU of the
desktop between the transcriber, the assistant's LLM and this worker.

A claim is POST /claim {"holder", "job"} on a Unix socket (mode 600, so only the
owner of the desktop session can use it); the same call renews it, POST /release
gives the card back. ga-gate checks with SO_PEERCRED that the call comes from the
holder's own systemd unit, so this only works inside subtitle-align.service.
"""

import http.client
import json
import os
import socket
from typing import Optional


class GateBusy(Exception):
    """409: another holder (or a foreign process) has the card. `holder`/`since`/
    `pid` come from ga-gate; the page shows "GPU bezet: <holder>"."""

    def __init__(self, holder: str = "", since: str = "", pid: Optional[int] = None, reason: str = ""):
        self.holder, self.since, self.pid, self.reason = holder, since, pid, reason
        super().__init__(reason or f"gpu busy: {holder or ('pid %s' % pid if pid else 'unknown')}")


class GateError(Exception):
    """Anything else that is not a 200: 400/403 (a bug or a wrong unit), 503
    (ga-llm does not stop, or nvidia-smi does not answer), or no socket."""


def socket_path() -> str:
    explicit = os.environ.get("GA_GATE_SOCKET")
    if explicit:
        return explicit
    runtime = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime:
        raise GateError("XDG_RUNTIME_DIR is not set; ga-gate.sock cannot be found")
    return os.path.join(runtime, "ga-gate.sock")


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float):
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._path)


def _post(endpoint: str, holder: str, job: str, timeout: float) -> dict:
    conn = _UnixConnection(socket_path(), timeout)
    try:
        conn.request("POST", endpoint, body=json.dumps({"holder": holder, "job": job}),
                     headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        raw = resp.read()
    except (OSError, http.client.HTTPException) as e:
        raise GateError(f"ga-gate {endpoint}: {type(e).__name__}: {e}") from e
    finally:
        conn.close()
    try:
        body = json.loads(raw or b"{}")
    except ValueError:
        body = {}
    if resp.status == 200:
        return body
    detail = body.get("reason") or body.get("error") or raw[:200].decode(errors="replace")
    if resp.status == 409:
        raise GateBusy(body.get("holder", ""), body.get("since", ""), body.get("pid"), str(detail))
    raise GateError(f"ga-gate {endpoint}: HTTP {resp.status}: {detail}")


def claim(holder: str, job: str, timeout: float = 60.0) -> dict:
    """Takes the card; blocks while ga-gate stops ga-llm (hence the long time-out).
    Also used to renew: the same call from the same holder."""
    return _post("/claim", holder, job, timeout)


def renew(holder: str, job: str, timeout: float = 10.0) -> dict:
    return _post("/claim", holder, job, timeout)


def release(holder: str, job: str, timeout: float = 10.0) -> dict:
    return _post("/release", holder, job, timeout)
