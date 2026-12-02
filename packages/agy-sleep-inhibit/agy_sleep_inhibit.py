#!/usr/bin/env python3
"""Antigravity CLI hook that inhibits idle sleep during active turns."""

from __future__ import annotations

import hashlib
import json
import os
import re
import select
import signal
import subprocess
import sys
from pathlib import Path

SYSTEMCTL = "@systemctl@"
SYSTEMD_INHIBIT = "@systemd_inhibit@"
SYSTEMD_RUN = "@systemd_run@"

UNIT_PREFIX = "agy-sleep-inhibit-"
OWNER_COMMS = frozenset({"agy", "antigravity-cli"})
SAFE_UNIT_CHARS = re.compile(r"[^A-Za-z0-9._-]+")
MAX_ID_LEN = 80
SYSTEMD_TIMEOUT_SECONDS = 5


def unit_name(conversation_id: str) -> str:
    """Return a deterministic systemd unit name for a conversation ID."""
    raw = conversation_id.strip()
    if not raw:
        return f"{UNIT_PREFIX}default.service"
    cleaned = SAFE_UNIT_CHARS.sub("_", raw).strip("._-")
    if not cleaned:
        cleaned = "id"
    if len(cleaned) > MAX_ID_LEN or cleaned != raw:
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
        cleaned = f"{cleaned[: MAX_ID_LEN - 13]}-{digest}"
    return f"{UNIT_PREFIX}{cleaned}.service"


def _read_proc_stat(pid: int, proc_root: Path) -> tuple[str, int] | None:
    try:
        stat_text = (proc_root / str(pid) / "stat").read_text(encoding="utf-8")
    except OSError:
        return None
    open_paren = stat_text.find("(")
    close_paren = stat_text.rfind(")")
    if open_paren == -1 or close_paren == -1 or close_paren <= open_paren:
        return None
    comm = stat_text[open_paren + 1 : close_paren]
    rest = stat_text[close_paren + 2 :].split()
    if len(rest) < 2:
        return None
    try:
        ppid = int(rest[1])
    except ValueError:
        return None
    return comm, ppid


def find_owner_pid(
    start_pid: int | None = None,
    proc_root: Path = Path("/proc"),
) -> int:
    """Walk process ancestors to find the owning agy process PID."""
    env_pid = os.environ.get("AGY_SLEEP_INHIBIT_OWNER_PID")
    if env_pid:
        try:
            parsed = int(env_pid)
            if parsed > 1:
                return parsed
        except ValueError:
            pass

    pid = os.getppid() if start_pid is None else start_pid
    fallback = pid if pid > 1 else os.getpid()
    visited: set[int] = set()
    while pid > 1 and pid not in visited:
        visited.add(pid)
        info = _read_proc_stat(pid, proc_root)
        if info is None:
            break
        comm, ppid = info
        if comm in OWNER_COMMS:
            return pid
        pid = ppid
    return fallback


def read_hook_payload(stdin: object = None) -> dict[str, object]:
    """Parse hook JSON from stdin, returning an empty dict on invalid input."""
    stream = sys.stdin if stdin is None else stdin
    try:
        raw = stream.read()
    except OSError:
        return {}
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _run_quiet(argv: list[str]) -> int:
    try:
        result = subprocess.run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=SYSTEMD_TIMEOUT_SECONDS,
            check=False,
        )
        return result.returncode
    except (OSError, subprocess.SubprocessError):
        return 1


def acquire(
    conversation_id: str,
    *,
    owner_pid: int | None = None,
    self_path: str | None = None,
) -> dict[str, object]:
    """Start a transient idle-inhibitor unit for this conversation if inactive."""
    unit = unit_name(conversation_id)
    if _run_quiet([SYSTEMCTL, "--user", "is-active", "--quiet", unit]) == 0:
        return {}

    pid = find_owner_pid() if owner_pid is None else owner_pid
    exe = os.path.realpath(__file__) if self_path is None else self_path
    label = conversation_id.strip() or "default"
    _run_quiet(
        [
            SYSTEMD_RUN,
            "--user",
            "--quiet",
            "--collect",
            f"--unit={unit}",
            f"--description=Inhibit idle sleep during active agy turn ({label})",
            "--",
            SYSTEMD_INHIBIT,
            "--what=idle",
            "--mode=block",
            "--who=agy",
            f"--why=Active agy turn ({label})",
            exe,
            "watch",
            str(pid),
        ]
    )
    return {}


def should_release_on_stop(payload: dict[str, object]) -> bool:
    """Return True when a Stop payload shows no remaining background tasks."""
    if "fullyIdle" in payload:
        return payload.get("fullyIdle") is True
    # protojson omits false booleans by default on Stop hook payloads.
    if payload.get("hookEventName") == "Stop":
        return False
    return True


def release(
    conversation_id: str,
    *,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    """Stop the transient idle-inhibitor unit when the conversation is fully idle."""
    if payload is not None and not should_release_on_stop(payload):
        return {"decision": "allow"}
    unit = unit_name(conversation_id)
    _run_quiet([SYSTEMCTL, "--user", "stop", unit])
    return {"decision": "allow"}


def _is_zombie(pid: int) -> bool:
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
    except OSError:
        return False
    close_paren = stat_text.rfind(")")
    if close_paren == -1:
        return False
    rest = stat_text[close_paren + 2 :].split()
    return bool(rest) and rest[0] == "Z"


def watch(owner_pid: int) -> int:
    """Block until owner_pid exits or a termination signal arrives."""
    if owner_pid <= 1:
        return 0

    def _handle_signal(_signum: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    pidfd_open = getattr(os, "pidfd_open", None)
    if callable(pidfd_open):
        try:
            pidfd = pidfd_open(owner_pid, 0)
        except ProcessLookupError:
            return 0
        except OSError:
            pidfd = None
        if pidfd is not None:
            try:
                while True:
                    readable, _, _ = select.select([pidfd], [], [])
                    if readable:
                        return 0
            except SystemExit:
                return 0
            finally:
                os.close(pidfd)

    try:
        while True:
            try:
                os.kill(owner_pid, 0)
            except ProcessLookupError:
                return 0
            except PermissionError:
                pass
            if _is_zombie(owner_pid):
                return 0
            select.select([], [], [], 1.0)
    except SystemExit:
        return 0


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if not args:
        return 2

    command = args[0]
    if command == "watch":
        if len(args) != 2:
            return 2
        try:
            owner_pid = int(args[1])
        except ValueError:
            return 2
        return watch(owner_pid)

    payload = read_hook_payload()
    raw_id = payload.get("conversationId", "")
    conversation_id = raw_id if isinstance(raw_id, str) else ""

    if command == "acquire":
        response = acquire(conversation_id)
    elif command == "release":
        response = release(conversation_id, payload=payload)
    else:
        return 2

    sys.stdout.write(json.dumps(response) + "\n")
    sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
