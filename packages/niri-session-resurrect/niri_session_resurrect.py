#!/usr/bin/env python3
"""Snapshot and resurrect Niri desktop sessions (Brave Origin, omp, agy, shells)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import selectors
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Any

NIRI = "@niri@"
SYSTEMD_RUN = "@systemd_run@"
SYSTEMCTL = (
    str(pathlib.Path(SYSTEMD_RUN).with_name("systemctl"))
    if "/" in SYSTEMD_RUN
    else "systemctl"
)
ZSH = "@zsh@"

UUID_RE = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
AGY_CONV_FD_RE = re.compile(
    rf"/antigravity-cli/(?:conversations/({UUID_RE})\.db|presence/({UUID_RE})\.lock)$"
)
OMP_SESSION_FD_RE = re.compile(r"/\.omp/agent/sessions/.+/([^/]+\.jsonl)$")
SHELL_NAMES = frozenset({"zsh", "bash", "fish", "sh", "dash"})
WAYLAND_ENV_KEYS = (
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "NIXOS_OZONE_WL",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
    "NIRI_SOCKET",
)
MAX_BRAVE_BACKUPS = 5
MAX_SAVED_SESSIONS = 20
WINDOW_APPEAR_TIMEOUT = 8.0
BRAVE_APPEAR_TIMEOUT = 6.0
POLL_INTERVAL = 0.1
WATCH_DEBOUNCE = 3.0
WATCH_MAX_DELAY = 60.0
APP_KINDS = frozenset({"brave-origin", "omp", "agy"})
SNAPSHOT_EVENTS = frozenset(
    {
        "WorkspacesChanged",
        "WorkspaceActivated",
        "WindowsChanged",
        "WindowOpenedOrChanged",
        "WindowClosed",
        "WindowLayoutsChanged",
    }
)
NIRI_SOCKET_PID_RE = re.compile(r"\.(\d+)\.sock$")


def read_niri_socket() -> str:
    return os.environ.get("NIRI_SOCKET", "").strip()


def default_state_dir() -> pathlib.Path:
    base = os.environ.get("XDG_STATE_HOME")
    if base:
        return pathlib.Path(base) / "niri-session"
    return pathlib.Path.home() / ".local" / "state" / "niri-session"


def read_boot_id(
    path: pathlib.Path = pathlib.Path("/proc/sys/kernel/random/boot_id"),
) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def read_proc_tree(
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> tuple[dict[int, list[int]], dict[int, dict[str, Any]]]:
    children: dict[int, list[int]] = {}
    info: dict[int, dict[str, Any]] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return children, info

    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        try:
            stat = (entry / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat.rfind(")")
            if rparen == -1:
                continue
            fields = stat[rparen + 2 :].split()
            if len(fields) < 2:
                continue
            ppid = int(fields[1])
            raw_cmd = (entry / "cmdline").read_bytes()
            cmdline = [
                part.decode("utf-8", "replace") for part in raw_cmd.split(b"\0") if part
            ]
            try:
                cwd = os.readlink(entry / "cwd")
            except OSError:
                cwd = ""
            info[pid] = {"ppid": ppid, "cmdline": cmdline, "cwd": cwd}
            children.setdefault(ppid, []).append(pid)
        except OSError:
            continue

    for kids in children.values():
        kids.sort()
    return children, info


def read_open_fds(
    pid: int, proc_root: pathlib.Path = pathlib.Path("/proc")
) -> list[str]:
    targets: list[str] = []
    fd_dir = proc_root / str(pid) / "fd"
    try:
        for fd in fd_dir.iterdir():
            try:
                targets.append(os.readlink(fd))
            except OSError:
                continue
    except OSError:
        return []
    return targets


def parse_flag_value(cmdline: list[str], flags: tuple[str, ...]) -> str | None:
    for idx, arg in enumerate(cmdline):
        for flag in flags:
            if arg == flag and idx + 1 < len(cmdline):
                return cmdline[idx + 1]
            prefix = f"{flag}="
            if arg.startswith(prefix):
                return arg[len(prefix) :]
    return None


def extract_agy_conversation(
    pid: int, cmdline: list[str], proc_root: pathlib.Path
) -> str | None:
    for target in read_open_fds(pid, proc_root):
        match = AGY_CONV_FD_RE.search(target)
        if match:
            return match.group(1) or match.group(2)
    return parse_flag_value(cmdline, ("--resume", "--conversation", "-r"))


def extract_omp_session(
    pid: int, cmdline: list[str], proc_root: pathlib.Path
) -> str | None:
    candidates: list[str] = []
    for target in read_open_fds(pid, proc_root):
        match = OMP_SESSION_FD_RE.search(target)
        if not match:
            continue
        name = match.group(1)
        if name == "changes.jsonl" or name.startswith("."):
            continue
        candidates.append(target)
    if candidates:
        candidates.sort(key=lambda p: (p.count("/"), p))
        return candidates[0]
    return parse_flag_value(cmdline, ("--resume", "--session"))


def strip_title_prefix(title: str, prefixes: tuple[str, ...]) -> str:
    text = title.strip()
    for prefix in prefixes:
        if text.startswith(prefix):
            return text[len(prefix) :].strip()
    return text


def classify_monstar_window(
    window: dict[str, Any],
    children: dict[int, list[int]],
    info: dict[int, dict[str, Any]],
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> dict[str, Any] | None:
    root_pid = window.get("pid")
    if not isinstance(root_pid, int):
        return None

    queue = [root_pid]
    visited: set[int] = set()
    descendants: list[int] = []
    while queue:
        pid = queue.pop(0)
        if pid in visited:
            continue
        visited.add(pid)
        descendants.append(pid)
        queue.extend(children.get(pid, []))

    title = str(window.get("title") or "")
    workspace_id = window.get("workspace_id")
    shell_cwd = ""

    for pid in descendants:
        proc = info.get(pid)
        if not proc:
            continue
        cmdline = proc["cmdline"]
        if not cmdline:
            continue
        exe_name = os.path.basename(cmdline[0])
        cwd = proc["cwd"] or shell_cwd or str(pathlib.Path.home())

        if exe_name in ("agy", "antigravity"):
            conv_id = extract_agy_conversation(pid, cmdline, proc_root)
            if conv_id:
                return {
                    "kind": "agy",
                    "conversation_id": conv_id,
                    "cwd": cwd,
                    "title": strip_title_prefix(title, ("agy:",)),
                    "workspace_id": workspace_id,
                }

        if exe_name == "omp":
            session_path = extract_omp_session(pid, cmdline, proc_root)
            if session_path:
                return {
                    "kind": "omp",
                    "session": session_path,
                    "cwd": cwd,
                    "title": strip_title_prefix(title, ("omp:", "π >")),
                    "workspace_id": workspace_id,
                }

        if exe_name in SHELL_NAMES and not shell_cwd and proc["cwd"]:
            shell_cwd = proc["cwd"]

    if shell_cwd:
        return {
            "kind": "shell",
            "cwd": shell_cwd,
            "title": title,
            "workspace_id": workspace_id,
        }
    return None


def extract_window_placement(
    window: dict[str, Any],
    workspaces_by_id: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    ws_id = window.get("workspace_id")
    ws = (
        workspaces_by_id.get(ws_id)
        if workspaces_by_id and isinstance(ws_id, int)
        else None
    )
    output = str(ws["output"]) if ws and ws.get("output") else None
    ws_idx = ws.get("idx") if ws and isinstance(ws.get("idx"), int) else None
    ws_name = (
        str(ws["name"])
        if ws and isinstance(ws.get("name"), str) and ws["name"]
        else None
    )

    is_floating = bool(window.get("is_floating", False))
    layout = window.get("layout") or {}
    pos = layout.get("pos_in_scrolling_layout")
    col: int | None = None
    row: int | None = None
    if (
        not is_floating
        and isinstance(pos, list)
        and len(pos) >= 2
        and isinstance(pos[0], int)
        and isinstance(pos[1], int)
    ):
        col, row = pos[0], pos[1]

    size = layout.get("window_size")
    if not (isinstance(size, list) and len(size) >= 2):
        size = layout.get("tile_size")
    width: int | None = None
    height: int | None = None
    if isinstance(size, list) and len(size) >= 2:
        if isinstance(size[0], (int, float)) and size[0] > 0:
            width = int(round(size[0]))
        if isinstance(size[1], (int, float)) and size[1] > 0:
            height = int(round(size[1]))

    floating_pos: list[int] | None = None
    if is_floating:
        fpos = layout.get("tile_pos_in_workspace_view")
        if (
            isinstance(fpos, list)
            and len(fpos) >= 2
            and isinstance(fpos[0], (int, float))
            and isinstance(fpos[1], (int, float))
        ):
            floating_pos = [int(round(fpos[0])), int(round(fpos[1]))]

    return {
        "output": output,
        "workspace_idx": ws_idx,
        "workspace_name": ws_name,
        "is_floating": is_floating,
        "col": col,
        "row": row,
        "width": width,
        "height": height,
        "floating_pos": floating_pos,
    }


def format_placement(placement: dict[str, Any] | None) -> str:
    if not isinstance(placement, dict):
        return ""
    parts: list[str] = []
    output = placement.get("output")
    ws_name = placement.get("workspace_name")
    ws_idx = placement.get("workspace_idx")
    if output and ws_name:
        parts.append(f"{output}:ws:{ws_name}")
    elif output and ws_idx is not None:
        parts.append(f"{output}:ws{ws_idx}")
    elif output:
        parts.append(str(output))
    elif ws_name:
        parts.append(f"ws:{ws_name}")
    elif ws_idx is not None:
        parts.append(f"ws{ws_idx}")

    if placement.get("is_floating"):
        fpos = placement.get("floating_pos")
        if isinstance(fpos, list) and len(fpos) >= 2:
            parts.append(f"float@{fpos[0]},{fpos[1]}")
        else:
            parts.append("float")
    else:
        col = placement.get("col")
        row = placement.get("row")
        if col is not None and row is not None:
            parts.append(f"col={col},{row}")

    width = placement.get("width")
    height = placement.get("height")
    if width and height:
        parts.append(f"{width}x{height}")
    elif width:
        parts.append(f"w={width}")

    return " ".join(parts)


def window_sort_key(
    window: dict[str, Any],
    workspaces_by_id: dict[int, dict[str, Any]] | None = None,
) -> tuple[str, int, int, int, int, int, int]:
    ws_id = window.get("workspace_id")
    ws = (
        workspaces_by_id.get(ws_id)
        if workspaces_by_id and isinstance(ws_id, int)
        else None
    )
    output = str(ws.get("output") or "") if ws else ""
    ws_idx = int(ws.get("idx") or 0) if ws else 0
    is_floating = 1 if window.get("is_floating") else 0
    layout = window.get("layout") or {}
    pos = layout.get("pos_in_scrolling_layout")
    if (
        isinstance(pos, list)
        and len(pos) >= 2
        and isinstance(pos[0], int)
        and isinstance(pos[1], int)
    ):
        col, row = pos[0], pos[1]
    else:
        col, row = 0, 0
    return (
        output,
        ws_idx,
        int(ws_id or 0),
        is_floating,
        col,
        row,
        int(window.get("id") or 0),
    )


def query_niri_windows() -> list[dict[str, Any]]:
    proc = subprocess.run(
        [NIRI, "msg", "-j", "windows"],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    if not isinstance(data, list):
        return []
    return data


def query_niri_workspaces() -> list[dict[str, Any]]:
    proc = subprocess.run(
        [NIRI, "msg", "-j", "workspaces"],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    if not isinstance(data, list):
        return []
    return data


def query_niri_outputs() -> dict[str, Any]:
    proc = subprocess.run(
        [NIRI, "msg", "-j", "outputs"],
        check=True,
        capture_output=True,
        text=True,
    )
    data = json.loads(proc.stdout)
    if not isinstance(data, dict):
        return {}
    return data


def run_niri_action(*args: str) -> bool:
    try:
        subprocess.run(
            [NIRI, "msg", "action", *args],
            check=True,
            capture_output=True,
            text=True,
        )
        return True
    except (subprocess.CalledProcessError, OSError) as exc:
        print(
            f"niri-session-resurrect: warning: niri action {' '.join(args)} failed: {exc}",
            file=sys.stderr,
        )
        return False


def capture_snapshot(
    windows: list[dict[str, Any]] | None = None,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
    boot_id: str | None = None,
    workspaces: list[dict[str, Any]] | None = None,
    niri_socket: str | None = None,
) -> dict[str, Any]:
    live_query = windows is None
    if windows is None:
        windows = query_niri_windows()
    if workspaces is None:
        if live_query:
            try:
                workspaces = query_niri_workspaces()
            except (subprocess.CalledProcessError, OSError):
                workspaces = []
        else:
            workspaces = []

    workspaces_by_id = {
        ws["id"]: ws for ws in workspaces if isinstance(ws.get("id"), int)
    }
    children, info = read_proc_tree(proc_root)
    entries: list[dict[str, Any]] = []
    seen_agy: set[str] = set()
    seen_omp: set[str] = set()

    for win in sorted(windows, key=lambda w: window_sort_key(w, workspaces_by_id)):
        app_id = str(win.get("app_id") or "")
        placement = extract_window_placement(win, workspaces_by_id)
        if app_id == "brave-origin":
            entries.append(
                {
                    "kind": "brave-origin",
                    "title": str(win.get("title") or ""),
                    "workspace_id": win.get("workspace_id"),
                    "placement": placement,
                }
            )
        elif app_id == "dev.rockorager.monstar":
            item = classify_monstar_window(win, children, info, proc_root)
            if not item:
                continue
            if item["kind"] == "agy":
                if item["conversation_id"] in seen_agy:
                    continue
                seen_agy.add(item["conversation_id"])
            elif item["kind"] == "omp":
                if item["session"] in seen_omp:
                    continue
                seen_omp.add(item["session"])
            item["placement"] = placement
            entries.append(item)

    workspace_records = [
        {
            "id": ws.get("id"),
            "idx": ws.get("idx"),
            "name": ws.get("name"),
            "output": ws.get("output"),
            "is_active": bool(ws.get("is_active", False)),
            "is_focused": bool(ws.get("is_focused", False)),
        }
        for ws in workspaces
        if ws.get("output") is not None and isinstance(ws.get("idx"), int)
    ]

    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return {
        "version": 2,
        "boot_id": boot_id if boot_id is not None else read_boot_id(),
        "niri_socket": niri_socket if niri_socket is not None else read_niri_socket(),
        "captured_at": now_utc,
        "workspaces": workspace_records,
        "entries": entries,
    }


def is_same_niri_session(
    snapshot: dict[str, Any], boot_id: str, niri_socket: str
) -> bool:
    if not boot_id or snapshot.get("boot_id") != boot_id:
        return False
    snap_sock = str(snapshot.get("niri_socket") or "")
    if snap_sock and niri_socket and snap_sock != niri_socket:
        return False
    return True


def session_id_for(boot_id: str, niri_socket: str) -> str:
    clean_boot = re.sub(r"[^A-Za-z0-9._-]", "", boot_id or "")
    match = NIRI_SOCKET_PID_RE.search(niri_socket or "")
    if clean_boot and match:
        return f"{clean_boot[:8]}-{match.group(1)}"
    if clean_boot:
        return clean_boot[:16]
    if match:
        return f"niri-{match.group(1)}"
    return "unknown"


def has_app_entries(snapshot: dict[str, Any]) -> bool:
    return any(
        item.get("kind") in APP_KINDS for item in (snapshot.get("entries") or [])
    )


def snapshot_fingerprint(snapshot: dict[str, Any]) -> str:
    normalized_entries: list[dict[str, Any]] = []
    for item in snapshot.get("entries") or []:
        kind = item.get("kind")
        rec: dict[str, Any] = {
            "kind": kind,
            "placement": item.get("placement"),
        }
        if kind == "omp":
            rec["session"] = item.get("session")
            rec["cwd"] = item.get("cwd")
        elif kind == "agy":
            rec["conversation_id"] = item.get("conversation_id")
            rec["cwd"] = item.get("cwd")
        elif kind == "brave-origin":
            rec["title"] = item.get("title")
        else:
            rec["cwd"] = item.get("cwd")
        normalized_entries.append(rec)

    payload = {
        "boot_id": snapshot.get("boot_id"),
        "niri_socket": snapshot.get("niri_socket"),
        "workspaces": snapshot.get("workspaces"),
        "entries": normalized_entries,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def write_json_atomic(path: pathlib.Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def load_json_safe(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def list_saved_sessions(
    state_dir: pathlib.Path,
) -> list[tuple[pathlib.Path, dict[str, Any]]]:
    sessions_dir = state_dir / "sessions"
    if not sessions_dir.is_dir():
        return []
    items: list[tuple[pathlib.Path, dict[str, Any], float]] = []
    for path in sessions_dir.glob("*.json"):
        data = load_json_safe(path)
        if not data or not (data.get("entries") or []):
            continue
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        items.append((path, data, mtime))
    items.sort(
        key=lambda row: (str(row[1].get("captured_at") or ""), row[2]),
        reverse=True,
    )
    return [(path, data) for path, data, _ in items]


def prune_saved_sessions(
    state_dir: pathlib.Path,
    *,
    keep: int = MAX_SAVED_SESSIONS,
    protect: pathlib.Path | None = None,
) -> None:
    saved = list_saved_sessions(state_dir)
    for path, _ in saved[keep:]:
        if protect is not None and path == protect:
            continue
        try:
            path.unlink()
        except OSError:
            continue


def save_snapshot(
    snapshot: dict[str, Any],
    state_dir: pathlib.Path,
    *,
    require_app_entries: bool = False,
) -> pathlib.Path | None:
    entries = snapshot.get("entries") or []
    if not entries:
        return None
    if require_app_entries and not has_app_entries(snapshot):
        return None

    snap_boot = str(snapshot.get("boot_id") or "")
    snap_sock = str(snapshot.get("niri_socket") or "")
    sid = session_id_for(snap_boot, snap_sock)
    target = state_dir / "sessions" / f"{sid}.json"

    existing = load_json_safe(target)
    if existing and snapshot_fingerprint(existing) == snapshot_fingerprint(snapshot):
        return None

    write_json_atomic(target, snapshot)
    prune_saved_sessions(state_dir, protect=target)
    return target


def select_restore_file(
    state_dir: pathlib.Path,
    explicit_file: pathlib.Path | None,
    use_current: bool,
    current_boot_id: str | None = None,
    current_niri_socket: str | None = None,
    include_shells: bool = False,
) -> pathlib.Path | None:
    if explicit_file is not None:
        return explicit_file if explicit_file.exists() else None

    boot_id = current_boot_id if current_boot_id is not None else read_boot_id()
    niri_socket = (
        current_niri_socket
        if current_niri_socket is not None
        else read_niri_socket()
    )
    saved = list_saved_sessions(state_dir)
    last_path = state_dir / "last.json"
    prev_boot_path = state_dir / "previous-boot.json"

    if use_current:
        for path, data in saved:
            if is_same_niri_session(data, boot_id, niri_socket):
                return path
        if saved:
            return saved[0][0]
        return last_path if last_path.exists() else None

    prior = [
        (path, data)
        for path, data in saved
        if not is_same_niri_session(data, boot_id, niri_socket)
    ]
    if prior:
        if not include_shells:
            for path, data in prior:
                if has_app_entries(data):
                    return path
        return prior[0][0]

    # Legacy fallback for pre-history state directories (last.json / previous-boot.json).
    last_data = load_json_safe(last_path)
    if prev_boot_path.exists() and (
        last_data is None or is_same_niri_session(last_data, boot_id, niri_socket)
    ):
        return prev_boot_path
    if last_path.exists():
        return last_path
    if prev_boot_path.exists():
        return prev_boot_path
    if saved:
        return saved[0][0]
    return None


def resolve_binary(name: str) -> str:
    found = shutil.which(name)
    if found:
        return found
    fallback = f"/run/current-system/sw/bin/{name}"
    if os.path.exists(fallback):
        return fallback
    return name


def backup_brave_sessions(
    state_dir: pathlib.Path,
    brave_profile_dir: pathlib.Path | None = None,
) -> pathlib.Path | None:
    profile = brave_profile_dir or (
        pathlib.Path.home() / ".config" / "BraveSoftware" / "Brave-Origin" / "Default"
    )
    sessions_dir = profile / "Sessions"
    prefs_file = profile / "Preferences"
    if not sessions_dir.exists() and not prefs_file.exists():
        return None

    backups_root = state_dir / "brave-backups"
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    dest = backups_root / f"backup-{stamp}-{os.getpid()}"
    dest.mkdir(parents=True, exist_ok=True)
    if sessions_dir.exists():
        shutil.copytree(sessions_dir, dest / "Sessions")
    if prefs_file.exists():
        shutil.copy2(prefs_file, dest / "Preferences")

    existing = sorted(
        (
            p
            for p in backups_root.iterdir()
            if p.is_dir() and p.name.startswith("backup-")
        ),
        key=lambda p: p.name,
    )
    for stale in existing[:-MAX_BRAVE_BACKUPS]:
        shutil.rmtree(stale, ignore_errors=True)
    return dest


def build_systemd_run_command(
    unit_name: str,
    cwd: str | None,
    command: list[str],
    env: dict[str, str] | None = None,
) -> list[str]:
    source_env = os.environ if env is None else env
    args = [SYSTEMD_RUN, "--user", "--collect", f"--unit={unit_name}"]
    if cwd:
        args.append(f"--working-directory={cwd}")
    for key in WAYLAND_ENV_KEYS:
        val = source_env.get(key)
        if val:
            args.append(f"--setenv={key}={val}")
    args.append("--")
    args.extend(command)
    return args


def live_open_sets(
    proc_root: pathlib.Path = pathlib.Path("/proc"),
) -> tuple[bool, set[str], set[str]]:
    try:
        current = capture_snapshot(proc_root=proc_root)
    except Exception:
        return False, set(), set()

    brave_open = False
    open_agy: set[str] = set()
    open_omp: set[str] = set()
    for item in current.get("entries") or []:
        kind = item.get("kind")
        if kind == "brave-origin":
            brave_open = True
        elif kind == "agy" and item.get("conversation_id"):
            open_agy.add(str(item["conversation_id"]))
        elif kind == "omp" and item.get("session"):
            open_omp.add(str(item["session"]))
    return brave_open, open_agy, open_omp


def plan_restore_actions(
    snapshot: dict[str, Any],
    *,
    brave_open: bool,
    open_agy: set[str],
    open_omp: set[str],
    include_shells: bool,
    monstar_bin: str,
    brave_bin: str,
    zsh_bin: str = ZSH,
) -> list[dict[str, Any]]:
    actions: list[dict[str, Any]] = []
    entries = snapshot.get("entries") or []
    brave_entries = [item for item in entries if item.get("kind") == "brave-origin"]
    if brave_entries and not brave_open:
        actions.append(
            {
                "kind": "brave-origin",
                "label": "Brave Origin (--restore-last-session)",
                "cwd": None,
                "command": [brave_bin, "--restore-last-session"],
                "delay": 0.0,
                "brave_entries": brave_entries,
            }
        )

    for item in entries:
        kind = item.get("kind")
        cwd = str(item.get("cwd") or pathlib.Path.home())
        if not os.path.isdir(cwd):
            cwd = str(pathlib.Path.home())
        title = str(item.get("title") or "")
        placement = item.get("placement")

        if kind == "omp":
            session = str(item.get("session") or "")
            if not session or session in open_omp:
                continue
            label = f"omp: {title}" if title else f"omp: {os.path.basename(session)}"
            shell_cmd = f"omp --resume {shlex.quote(session)}; exec zsh"
            actions.append(
                {
                    "kind": "omp",
                    "label": label,
                    "cwd": cwd,
                    "command": [
                        monstar_bin,
                        "--working-directory",
                        cwd,
                        "--title",
                        label,
                        "-e",
                        zsh_bin,
                        "-ilc",
                        shell_cmd,
                    ],
                    "delay": 0.7,
                    "placement": placement,
                }
            )
        elif kind == "agy":
            conv_id = str(item.get("conversation_id") or "")
            if not conv_id or conv_id in open_agy:
                continue
            label = f"agy: {title}" if title else f"agy: {conv_id[:8]}"
            shell_cmd = f"agy --resume {shlex.quote(conv_id)}; exec zsh"
            actions.append(
                {
                    "kind": "agy",
                    "label": label,
                    "cwd": cwd,
                    "command": [
                        monstar_bin,
                        "--working-directory",
                        cwd,
                        "--title",
                        label,
                        "-e",
                        zsh_bin,
                        "-ilc",
                        shell_cmd,
                    ],
                    "delay": 1.2,
                    "placement": placement,
                }
            )
        elif kind == "shell" and include_shells:
            label = title or f"shell: {os.path.basename(cwd)}"
            actions.append(
                {
                    "kind": "shell",
                    "label": label,
                    "cwd": cwd,
                    "command": [monstar_bin, "--working-directory", cwd],
                    "delay": 0.4,
                    "placement": placement,
                }
            )

    return actions


def column_group_key(
    placement: dict[str, Any] | None,
) -> tuple[str, int, int] | None:
    if not isinstance(placement, dict) or placement.get("is_floating"):
        return None
    col = placement.get("col")
    if not isinstance(col, int) or col < 1:
        return None
    output = str(placement.get("output") or "")
    ws_idx = (
        placement["workspace_idx"]
        if isinstance(placement.get("workspace_idx"), int)
        else 0
    )
    return (output, ws_idx, col)


def compute_multi_row_columns(
    entries: list[dict[str, Any]],
) -> set[tuple[str, int, int]]:
    counts: dict[tuple[str, int, int], int] = {}
    for item in entries:
        key = column_group_key(item.get("placement"))
        if key is not None:
            counts[key] = counts.get(key, 0) + 1
    return {k for k, v in counts.items() if v > 1}


def placement_sort_key(
    placement: dict[str, Any] | None,
) -> tuple[str, int, int, int, int]:
    if not isinstance(placement, dict):
        return ("", 0, 0, 0, 0)
    output = str(placement.get("output") or "")
    ws_idx = (
        placement["workspace_idx"]
        if isinstance(placement.get("workspace_idx"), int)
        else 0
    )
    is_floating = 1 if placement.get("is_floating") else 0
    col = placement["col"] if isinstance(placement.get("col"), int) else 0
    row = placement["row"] if isinstance(placement.get("row"), int) else 0
    return (output, ws_idx, is_floating, col, row)


def query_unit_main_pid(unit_name: str) -> int | None:
    try:
        proc = subprocess.run(
            [SYSTEMCTL, "--user", "show", "-p", "MainPID", "--value", unit_name],
            check=True,
            capture_output=True,
            text=True,
        )
        pid = int(proc.stdout.strip())
        return pid if pid > 0 else None
    except (subprocess.CalledProcessError, OSError, ValueError):
        return None


def wait_for_monstar_window(
    known_ids: set[int],
    *,
    main_pid: int | None = None,
    timeout: float = WINDOW_APPEAR_TIMEOUT,
    get_windows=query_niri_windows,
) -> dict[str, Any] | None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            windows = get_windows()
        except (subprocess.CalledProcessError, OSError):
            windows = []

        if main_pid is not None:
            for win in windows:
                if win.get("pid") == main_pid and isinstance(win.get("id"), int):
                    return win
        for win in windows:
            wid = win.get("id")
            if (
                isinstance(wid, int)
                and wid not in known_ids
                and win.get("app_id") == "dev.rockorager.monstar"
            ):
                return win

        if time.monotonic() >= deadline:
            return None
        time.sleep(POLL_INTERVAL)


def wait_for_brave_windows(
    pre_existing_ids: set[int],
    *,
    expected_count: int,
    timeout: float = BRAVE_APPEAR_TIMEOUT,
    get_windows=query_niri_windows,
) -> list[dict[str, Any]]:
    deadline = time.monotonic() + timeout
    new_windows: list[dict[str, Any]] = []
    reached_at: float | None = None
    while True:
        try:
            windows = get_windows()
        except (subprocess.CalledProcessError, OSError):
            windows = []
        new_windows = [
            w
            for w in windows
            if w.get("app_id") == "brave-origin"
            and isinstance(w.get("id"), int)
            and w["id"] not in pre_existing_ids
        ]
        now = time.monotonic()
        if len(new_windows) >= expected_count:
            if reached_at is None:
                reached_at = now
            elif now - reached_at >= 0.5:
                return new_windows
        if now >= deadline:
            return new_windows
        time.sleep(POLL_INTERVAL)


def match_brave_windows(
    live_windows: list[dict[str, Any]],
    brave_entries: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    entries = [e for e in brave_entries if isinstance(e.get("placement"), dict)]
    used_win_ids: set[int] = set()
    used_entry_idxs: set[int] = set()
    pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []

    # Pass 1: exact title match.
    for e_idx, entry in enumerate(entries):
        title = str(entry.get("title") or "")
        if not title:
            continue
        for win in live_windows:
            wid = win.get("id")
            if not isinstance(wid, int) or wid in used_win_ids:
                continue
            if str(win.get("title") or "") == title:
                pairs.append((win, entry))
                used_win_ids.add(wid)
                used_entry_idxs.add(e_idx)
                break

    # Pass 2: positional fallback for remaining windows/entries.
    rem_wins = [
        w
        for w in live_windows
        if isinstance(w.get("id"), int) and w["id"] not in used_win_ids
    ]
    rem_entries = [
        e for idx, e in enumerate(entries) if idx not in used_entry_idxs
    ]
    for win, entry in zip(rem_wins, rem_entries):
        pairs.append((win, entry))

    pairs.sort(key=lambda pair: placement_sort_key(pair[1].get("placement")))
    return pairs


def _window_col_index(window: dict[str, Any]) -> int | None:
    pos = (window.get("layout") or {}).get("pos_in_scrolling_layout")
    if isinstance(pos, list) and len(pos) >= 1 and isinstance(pos[0], int):
        return pos[0]
    return None


def apply_window_placement(
    win_id: int,
    placement: dict[str, Any] | None,
    *,
    live_outputs: set[str],
    column_anchors: dict[tuple[str, int, int], int],
    multi_row_cols: set[tuple[str, int, int]],
    run_action=run_niri_action,
    get_windows=query_niri_windows,
    get_workspaces=query_niri_workspaces,
) -> None:
    if not isinstance(placement, dict):
        return

    try:
        windows = get_windows()
        workspaces = get_workspaces()
    except (subprocess.CalledProcessError, OSError):
        return

    win = next((w for w in windows if w.get("id") == win_id), None)
    if win is None:
        return

    ws_by_id = {
        ws["id"]: ws for ws in workspaces if isinstance(ws.get("id"), int)
    }
    cur_ws = ws_by_id.get(win.get("workspace_id"))
    cur_output = str(cur_ws["output"]) if cur_ws and cur_ws.get("output") else None
    cur_ws_idx = cur_ws.get("idx") if cur_ws else None

    target_output = placement.get("output")
    target_ws_idx = placement.get("workspace_idx")
    target_ws_name = placement.get("workspace_name")
    on_target_output = (not target_output) or (target_output in live_outputs)

    named_ws = (
        next((w for w in workspaces if w.get("name") == target_ws_name), None)
        if target_ws_name
        else None
    )
    if named_ws is not None:
        if win.get("workspace_id") != named_ws.get("id"):
            run_action(
                "move-window-to-workspace",
                "--window-id",
                str(win_id),
                "--focus",
                "false",
                str(target_ws_name),
            )
        if target_output:
            on_target_output = named_ws.get("output") == target_output
    else:
        moved_monitor = False
        if (
            target_output
            and target_output in live_outputs
            and cur_output != target_output
        ):
            moved_monitor = run_action(
                "move-window-to-monitor", "--id", str(win_id), str(target_output)
            )
        if isinstance(target_ws_idx, int) and target_ws_idx >= 1:
            if moved_monitor or cur_ws_idx != target_ws_idx:
                run_action(
                    "move-window-to-workspace",
                    "--window-id",
                    str(win_id),
                    "--focus",
                    "false",
                    str(target_ws_idx),
                )

    is_floating = bool(placement.get("is_floating", False))
    cur_floating = bool(win.get("is_floating", False))
    width = placement.get("width")
    height = placement.get("height")

    if is_floating:
        if not cur_floating:
            run_action("move-window-to-floating", "--id", str(win_id))
        if on_target_output:
            if isinstance(width, int) and width > 0:
                run_action("set-window-width", "--id", str(win_id), str(width))
            if isinstance(height, int) and height > 0:
                run_action("set-window-height", "--id", str(win_id), str(height))
            fpos = placement.get("floating_pos")
            if (
                isinstance(fpos, list)
                and len(fpos) >= 2
                and isinstance(fpos[0], (int, float))
                and isinstance(fpos[1], (int, float))
            ):
                x = max(0, int(round(fpos[0])))
                y = max(0, int(round(fpos[1])))
                run_action(
                    "move-floating-window",
                    "--id",
                    str(win_id),
                    "-x",
                    str(x),
                    "-y",
                    str(y),
                )
        return

    if cur_floating:
        run_action("move-window-to-tiling", "--id", str(win_id))

    col_key = column_group_key(placement)
    col = placement.get("col")
    row = placement.get("row")

    if (
        col_key is not None
        and col_key in column_anchors
        and isinstance(row, int)
        and row > 1
    ):
        anchor_id = column_anchors[col_key]
        try:
            refreshed = get_windows()
        except (subprocess.CalledProcessError, OSError):
            refreshed = []
        anchor_win = next((w for w in refreshed if w.get("id") == anchor_id), None)
        cur_win = next((w for w in refreshed if w.get("id") == win_id), None)
        if (
            anchor_win is not None
            and cur_win is not None
            and anchor_win.get("workspace_id") == cur_win.get("workspace_id")
        ):
            anchor_col = _window_col_index(anchor_win)
            win_col = _window_col_index(cur_win)
            if (
                anchor_col is not None
                and win_col is not None
                and win_col != anchor_col
            ):
                if win_col != anchor_col + 1:
                    target_idx = (
                        anchor_col if win_col < anchor_col else anchor_col + 1
                    )
                    run_action("focus-window", "--id", str(win_id))
                    run_action("move-column-to-index", str(target_idx))
                run_action("consume-or-expel-window-left", "--id", str(win_id))
        if on_target_output and isinstance(height, int) and height > 0:
            run_action("set-window-height", "--id", str(win_id), str(height))
        return

    if col_key is not None and col_key not in column_anchors:
        column_anchors[col_key] = win_id

    if isinstance(col, int) and col >= 1:
        run_action("focus-window", "--id", str(win_id))
        run_action("move-column-to-index", str(col))

    if on_target_output:
        if isinstance(width, int) and width > 0:
            run_action("set-window-width", "--id", str(win_id), str(width))
        if col_key in multi_row_cols and isinstance(height, int) and height > 0:
            run_action("set-window-height", "--id", str(win_id), str(height))


def restore_active_workspaces(
    saved_workspaces: list[dict[str, Any]],
    *,
    live_outputs: set[str],
    run_action=run_niri_action,
) -> None:
    for ws in saved_workspaces:
        if not ws.get("is_active"):
            continue
        output = ws.get("output")
        if not output or output not in live_outputs:
            continue
        ws_ref = ws.get("name") or ws.get("idx")
        if ws_ref is None:
            continue
        run_action("focus-monitor", str(output))
        run_action("focus-workspace", str(ws_ref))


def is_snapshot_event_line(line: str) -> bool:
    try:
        payload = json.loads(line)
    except json.JSONDecodeError:
        return False
    return isinstance(payload, dict) and any(
        key in SNAPSHOT_EVENTS for key in payload
    )


def cmd_snapshot(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    try:
        snapshot = capture_snapshot()
    except subprocess.CalledProcessError as exc:
        print(f"niri-session-resurrect: failed to query niri: {exc}", file=sys.stderr)
        return 1

    saved = save_snapshot(snapshot, state_dir)
    if args.verbose:
        count = len(snapshot.get("entries") or [])
        if saved:
            print(f"Saved {count} entries to {saved}")
        else:
            print("No changes to save; kept existing snapshot.")
    return 0


class _StopWatch(BaseException):
    pass


def cmd_watch(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    debounce = max(0.1, float(args.debounce))
    max_delay = max(debounce, float(args.max_delay))
    require_app = not args.include_shells

    sock_path = read_niri_socket()
    if not sock_path:
        print(
            "niri-session-resurrect: NIRI_SOCKET is not set.",
            file=sys.stderr,
        )
        return 1

    def handle_signal(_signum: int, _frame: Any) -> None:
        raise _StopWatch()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.connect(sock_path)
        sock.sendall(b'"EventStream"\n')
        sock.setblocking(False)
    except OSError as exc:
        sock.close()
        print(
            f"niri-session-resurrect: failed to connect to {sock_path}: {exc}",
            file=sys.stderr,
        )
        return 1

    sel = selectors.DefaultSelector()
    sel.register(sock, selectors.EVENT_READ)

    buf = b""
    dirty = False
    first_dirty_at = 0.0
    last_event_at = 0.0

    try:
        while True:
            now = time.monotonic()
            timeout: float | None = None
            if dirty:
                due = min(last_event_at + debounce, first_dirty_at + max_delay)
                timeout = max(0.0, due - now)

            ready = sel.select(timeout)
            now = time.monotonic()

            if ready:
                try:
                    chunk = sock.recv(65536)
                except BlockingIOError:
                    chunk = None
                if chunk == b"":
                    # Compositor closed event-stream (exit/crash); do NOT flush
                    # pending teardown events over the last stable snapshot.
                    break
                if chunk:
                    buf += chunk
                    while b"\n" in buf:
                        raw_line, buf = buf.split(b"\n", 1)
                        if is_snapshot_event_line(
                            raw_line.decode("utf-8", "replace")
                        ):
                            if not dirty:
                                first_dirty_at = now
                            dirty = True
                            last_event_at = now

            if dirty and (
                now >= last_event_at + debounce
                or now >= first_dirty_at + max_delay
            ):
                dirty = False
                try:
                    snapshot = capture_snapshot()
                except (subprocess.CalledProcessError, OSError) as exc:
                    print(
                        f"niri-session-resurrect: snapshot failed: {exc}",
                        file=sys.stderr,
                    )
                    continue
                saved = save_snapshot(
                    snapshot, state_dir, require_app_entries=require_app
                )
                if saved and args.verbose:
                    count = len(snapshot.get("entries") or [])
                    print(f"Saved {count} entries to {saved}", flush=True)
    except _StopWatch:
        pass
    finally:
        sel.close()
        sock.close()

    return 0


def cmd_list(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    boot_id = read_boot_id()
    niri_socket = read_niri_socket()
    default_target = select_restore_file(
        state_dir,
        None,
        use_current=False,
        current_boot_id=boot_id,
        current_niri_socket=niri_socket,
    )

    items = list_saved_sessions(state_dir)
    for legacy_name in ("previous-boot.json", "last.json"):
        legacy_path = state_dir / legacy_name
        legacy_data = load_json_safe(legacy_path)
        if legacy_data and (legacy_data.get("entries") or []):
            items.append((legacy_path, legacy_data))

    if not items:
        print("No saved session snapshots found.")
        return 0

    for path, data in items:
        entries = data.get("entries") or []
        counts = {k: 0 for k in ("omp", "agy", "brave-origin", "shell")}
        for item in entries:
            kind = str(item.get("kind") or "")
            if kind in counts:
                counts[kind] += 1
        marker = "*" if path == default_target else " "
        current_tag = (
            " (current)"
            if is_same_niri_session(data, boot_id, niri_socket)
            else ""
        )
        summary = (
            f"omp={counts['omp']} agy={counts['agy']} "
            f"brave={counts['brave-origin']} shell={counts['shell']}"
        )
        print(
            f"{marker} {data.get('captured_at', 'unknown')}  "
            f"[{summary}]  {path}{current_tag}"
        )
    return 0


def cmd_show(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    explicit = pathlib.Path(args.file) if args.file else None
    target = select_restore_file(state_dir, explicit, use_current=args.current)
    if not target:
        print("No saved session snapshot found.", file=sys.stderr)
        return 1

    data = load_json_safe(target)
    if not data:
        print(f"Snapshot unreadable: {target}", file=sys.stderr)
        return 1

    print(f"File:        {target}")
    print(f"Captured at: {data.get('captured_at', 'unknown')}")
    print(f"Boot ID:     {data.get('boot_id', 'unknown')}")
    if data.get("niri_socket"):
        print(f"Niri socket: {data.get('niri_socket')}")
    entries = data.get("entries") or []
    print(f"Entries:     {len(entries)}")
    for idx, item in enumerate(entries, 1):
        kind = item.get("kind")
        pos_str = format_placement(item.get("placement"))
        pos_suffix = f"  [{pos_str}]" if pos_str else ""
        if kind == "brave-origin":
            print(f"  {idx:2d}. [brave] {item.get('title', '')}{pos_suffix}")
        elif kind == "agy":
            print(
                f"  {idx:2d}. [agy]   {item.get('conversation_id')}  "
                f"cwd={item.get('cwd')}  {item.get('title', '')}{pos_suffix}"
            )
        elif kind == "omp":
            print(
                f"  {idx:2d}. [omp]   {item.get('session')}  "
                f"cwd={item.get('cwd')}  {item.get('title', '')}{pos_suffix}"
            )
        elif kind == "shell":
            print(
                f"  {idx:2d}. [shell] cwd={item.get('cwd')}  "
                f"{item.get('title', '')}{pos_suffix}"
            )
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    explicit = pathlib.Path(args.file) if args.file else None
    target = select_restore_file(
        state_dir,
        explicit,
        use_current=args.current,
        include_shells=args.include_shells,
    )
    if not target:
        print("No saved session snapshot found.", file=sys.stderr)
        return 1

    snapshot = load_json_safe(target)
    if not snapshot:
        print(f"Snapshot unreadable: {target}", file=sys.stderr)
        return 1

    brave_open, open_agy, open_omp = live_open_sets()
    actions = plan_restore_actions(
        snapshot,
        brave_open=brave_open,
        open_agy=open_agy,
        open_omp=open_omp,
        include_shells=args.include_shells,
        monstar_bin=resolve_binary("monstar"),
        brave_bin=resolve_binary("brave-origin"),
    )

    if not actions:
        print(
            f"Nothing to restore from {target} (all tracked sessions are already open)."
        )
        return 0

    print(
        f"Restoring {len(actions)} item(s) from {target} (captured {snapshot.get('captured_at')}):"
    )

    restore_layout = not args.no_layout and not args.dry_run
    initial_windows: list[dict[str, Any]] = []
    live_outputs: set[str] = set()
    initial_focused_id: int | None = None
    if restore_layout:
        try:
            initial_windows = query_niri_windows()
            live_outputs = set(query_niri_outputs().keys())
            initial_focused_id = next(
                (
                    w["id"]
                    for w in initial_windows
                    if w.get("is_focused") and isinstance(w.get("id"), int)
                ),
                None,
            )
        except (subprocess.CalledProcessError, OSError):
            restore_layout = False

    known_win_ids = {
        w["id"] for w in initial_windows if isinstance(w.get("id"), int)
    }
    pre_brave_ids = {
        w["id"]
        for w in initial_windows
        if w.get("app_id") == "brave-origin" and isinstance(w.get("id"), int)
    }
    multi_row_cols = compute_multi_row_columns(snapshot.get("entries") or [])
    column_anchors: dict[tuple[str, int, int], int] = {}
    brave_entries_to_place: list[dict[str, Any]] = []
    placed_any = False

    stamp = int(time.time())
    for idx, action in enumerate(actions, 1):
        unit = f"niri-resurrect-{stamp}-{idx}-{action['kind']}"
        run_cmd = build_systemd_run_command(unit, action["cwd"], action["command"])
        if args.dry_run:
            pos_str = format_placement(action.get("placement"))
            pos_part = f", placement={pos_str}" if pos_str else ""
            print(f"  [dry-run] {action['label']} (cwd={action['cwd']}{pos_part})")
            continue

        if action["kind"] == "brave-origin":
            backup = backup_brave_sessions(state_dir)
            if backup:
                print(f"  Backed up Brave Origin sessions to {backup}")
            brave_entries_to_place = [
                e
                for e in (action.get("brave_entries") or [])
                if isinstance(e.get("placement"), dict)
            ]

        started_at = time.monotonic()
        subprocess.run(run_cmd, check=True)
        print(f"  Started {action['label']}")

        if (
            restore_layout
            and action["kind"] != "brave-origin"
            and isinstance(action.get("placement"), dict)
        ):
            main_pid = query_unit_main_pid(unit)
            win = wait_for_monstar_window(known_win_ids, main_pid=main_pid)
            if win is not None and isinstance(win.get("id"), int):
                known_win_ids.add(win["id"])
                apply_window_placement(
                    win["id"],
                    action["placement"],
                    live_outputs=live_outputs,
                    column_anchors=column_anchors,
                    multi_row_cols=multi_row_cols,
                )
                placed_any = True

        delay = action["delay"]
        if action["kind"] == "agy" and args.agy_delay is not None:
            delay = args.agy_delay
        elif action["kind"] == "omp" and args.omp_delay is not None:
            delay = args.omp_delay
        elapsed = time.monotonic() - started_at
        remaining_delay = delay - elapsed
        if remaining_delay > 0 and idx < len(actions):
            time.sleep(remaining_delay)

    if restore_layout and brave_entries_to_place:
        new_brave = wait_for_brave_windows(
            pre_brave_ids, expected_count=len(brave_entries_to_place)
        )
        for win, entry in match_brave_windows(new_brave, brave_entries_to_place):
            apply_window_placement(
                win["id"],
                entry.get("placement"),
                live_outputs=live_outputs,
                column_anchors=column_anchors,
                multi_row_cols=multi_row_cols,
            )
            placed_any = True

    if restore_layout and placed_any:
        saved_workspaces = snapshot.get("workspaces") or []
        if saved_workspaces:
            restore_active_workspaces(saved_workspaces, live_outputs=live_outputs)
        if initial_focused_id is not None:
            run_niri_action("focus-window", "--id", str(initial_focused_id))

    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="niri-session-resurrect",
        description="Snapshot and resurrect Niri desktop sessions.",
    )
    parser.add_argument(
        "--state-dir",
        default=str(default_state_dir()),
        help="Directory for saved session snapshots.",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_snap = sub.add_parser("snapshot", help="Capture the current Niri session.")
    p_snap.add_argument("-v", "--verbose", action="store_true")
    p_snap.set_defaults(func=cmd_snapshot)

    p_watch = sub.add_parser(
        "watch",
        help="Watch Niri event-stream and snapshot on window/workspace changes.",
    )
    p_watch.add_argument(
        "--debounce",
        type=float,
        default=WATCH_DEBOUNCE,
        help=f"Seconds to wait after last event before snapshotting (default {WATCH_DEBOUNCE}).",
    )
    p_watch.add_argument(
        "--max-delay",
        type=float,
        default=WATCH_MAX_DELAY,
        help=f"Max seconds to defer a snapshot under continuous events (default {WATCH_MAX_DELAY}).",
    )
    p_watch.add_argument(
        "--include-shells",
        action="store_true",
        help="Also save sessions that contain only plain shells.",
    )
    p_watch.add_argument("-v", "--verbose", action="store_true")
    p_watch.set_defaults(func=cmd_watch)

    p_list = sub.add_parser("list", help="List saved session snapshots.")
    p_list.set_defaults(func=cmd_list)

    p_show = sub.add_parser("show", help="Show the snapshot that restore would use.")
    p_show.add_argument("--file", help="Explicit snapshot JSON path.")
    p_show.add_argument(
        "--current",
        action="store_true",
        help="Inspect the current session's snapshot instead of the previous session.",
    )
    p_show.set_defaults(func=cmd_show)

    p_rest = sub.add_parser("restore", help="Resurrect sessions from a saved snapshot.")
    p_rest.add_argument("--file", help="Explicit snapshot JSON path.")
    p_rest.add_argument(
        "--current",
        action="store_true",
        help="Restore the current session's snapshot instead of the previous session.",
    )
    p_rest.add_argument(
        "--dry-run", action="store_true", help="Print actions without spawning."
    )
    p_rest.add_argument(
        "--no-layout",
        action="store_true",
        help="Do not move or resize restored windows to their saved placement.",
    )
    p_rest.add_argument(
        "--include-shells",
        action="store_true",
        help="Also reopen plain monstar shells.",
    )
    p_rest.add_argument(
        "--agy-delay",
        type=float,
        default=None,
        help="Seconds between agy spawns (default 1.2).",
    )
    p_rest.add_argument(
        "--omp-delay",
        type=float,
        default=None,
        help="Seconds between omp spawns (default 0.7).",
    )
    p_rest.set_defaults(func=cmd_restore)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
