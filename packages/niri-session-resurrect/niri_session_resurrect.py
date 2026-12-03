#!/usr/bin/env python3
"""Snapshot and resurrect Niri desktop sessions (Brave Origin, omp, agy, shells)."""

from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

NIRI = "@niri@"
SYSTEMD_RUN = "@systemd_run@"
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


def window_sort_key(window: dict[str, Any]) -> tuple[int, int, int, int]:
    layout = window.get("layout") or {}
    pos = layout.get("pos_in_scrolling_layout")
    if isinstance(pos, list) and len(pos) >= 2:
        col, row = int(pos[0]), int(pos[1])
    else:
        col, row = 0, 0
    return (
        int(window.get("workspace_id") or 0),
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


def capture_snapshot(
    windows: list[dict[str, Any]] | None = None,
    proc_root: pathlib.Path = pathlib.Path("/proc"),
    boot_id: str | None = None,
) -> dict[str, Any]:
    if windows is None:
        windows = query_niri_windows()
    children, info = read_proc_tree(proc_root)
    entries: list[dict[str, Any]] = []
    seen_agy: set[str] = set()
    seen_omp: set[str] = set()

    for win in sorted(windows, key=window_sort_key):
        app_id = str(win.get("app_id") or "")
        if app_id == "brave-origin":
            entries.append(
                {
                    "kind": "brave-origin",
                    "title": str(win.get("title") or ""),
                    "workspace_id": win.get("workspace_id"),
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
            entries.append(item)

    now_utc = datetime.datetime.now(datetime.timezone.utc).isoformat()
    return {
        "version": 1,
        "boot_id": boot_id if boot_id is not None else read_boot_id(),
        "captured_at": now_utc,
        "entries": entries,
    }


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


def save_snapshot(
    snapshot: dict[str, Any], state_dir: pathlib.Path
) -> pathlib.Path | None:
    entries = snapshot.get("entries") or []
    if not entries:
        return None

    last_path = state_dir / "last.json"
    prev_boot_path = state_dir / "previous-boot.json"
    existing = load_json_safe(last_path)

    if (
        existing
        and existing.get("entries")
        and existing.get("boot_id")
        and snapshot.get("boot_id")
        and existing["boot_id"] != snapshot["boot_id"]
    ):
        write_json_atomic(prev_boot_path, existing)

    write_json_atomic(last_path, snapshot)
    return last_path


def select_restore_file(
    state_dir: pathlib.Path,
    explicit_file: pathlib.Path | None,
    use_current: bool,
    current_boot_id: str | None = None,
) -> pathlib.Path | None:
    if explicit_file is not None:
        return explicit_file if explicit_file.exists() else None

    last_path = state_dir / "last.json"
    prev_boot_path = state_dir / "previous-boot.json"
    if use_current:
        return last_path if last_path.exists() else None

    boot_id = current_boot_id if current_boot_id is not None else read_boot_id()
    last_data = load_json_safe(last_path)
    if prev_boot_path.exists() and (
        last_data is None or (boot_id and last_data.get("boot_id") == boot_id)
    ):
        return prev_boot_path
    if last_path.exists():
        return last_path
    if prev_boot_path.exists():
        return prev_boot_path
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
    has_brave = any(item.get("kind") == "brave-origin" for item in entries)
    if has_brave and not brave_open:
        actions.append(
            {
                "kind": "brave-origin",
                "label": "Brave Origin (--restore-last-session)",
                "cwd": None,
                "command": [brave_bin, "--restore-last-session"],
                "delay": 0.0,
            }
        )

    for item in entries:
        kind = item.get("kind")
        cwd = str(item.get("cwd") or pathlib.Path.home())
        if not os.path.isdir(cwd):
            cwd = str(pathlib.Path.home())
        title = str(item.get("title") or "")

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
                }
            )

    return actions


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
            print("No tracked windows open; kept existing snapshot.")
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
    entries = data.get("entries") or []
    print(f"Entries:     {len(entries)}")
    for idx, item in enumerate(entries, 1):
        kind = item.get("kind")
        if kind == "brave-origin":
            print(f"  {idx:2d}. [brave] {item.get('title', '')}")
        elif kind == "agy":
            print(
                f"  {idx:2d}. [agy]   {item.get('conversation_id')}  "
                f"cwd={item.get('cwd')}  {item.get('title', '')}"
            )
        elif kind == "omp":
            print(
                f"  {idx:2d}. [omp]   {item.get('session')}  "
                f"cwd={item.get('cwd')}  {item.get('title', '')}"
            )
        elif kind == "shell":
            print(f"  {idx:2d}. [shell] cwd={item.get('cwd')}  {item.get('title', '')}")
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    state_dir = pathlib.Path(args.state_dir)
    explicit = pathlib.Path(args.file) if args.file else None
    target = select_restore_file(state_dir, explicit, use_current=args.current)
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
    stamp = int(time.time())
    for idx, action in enumerate(actions, 1):
        unit = f"niri-resurrect-{stamp}-{idx}-{action['kind']}"
        run_cmd = build_systemd_run_command(unit, action["cwd"], action["command"])
        if args.dry_run:
            print(f"  [dry-run] {action['label']} (cwd={action['cwd']})")
            continue

        if action["kind"] == "brave-origin":
            backup = backup_brave_sessions(state_dir)
            if backup:
                print(f"  Backed up Brave Origin sessions to {backup}")

        subprocess.run(run_cmd, check=True)
        print(f"  Started {action['label']}")
        delay = action["delay"]
        if action["kind"] == "agy" and args.agy_delay is not None:
            delay = args.agy_delay
        elif action["kind"] == "omp" and args.omp_delay is not None:
            delay = args.omp_delay
        if delay > 0 and idx < len(actions):
            time.sleep(delay)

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

    p_show = sub.add_parser("show", help="Show the snapshot that restore would use.")
    p_show.add_argument("--file", help="Explicit snapshot JSON path.")
    p_show.add_argument(
        "--current",
        action="store_true",
        help="Inspect last.json instead of previous-boot.json.",
    )
    p_show.set_defaults(func=cmd_show)

    p_rest = sub.add_parser("restore", help="Resurrect sessions from a saved snapshot.")
    p_rest.add_argument("--file", help="Explicit snapshot JSON path.")
    p_rest.add_argument(
        "--current",
        action="store_true",
        help="Restore last.json instead of previous-boot.json.",
    )
    p_rest.add_argument(
        "--dry-run", action="store_true", help="Print actions without spawning."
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
