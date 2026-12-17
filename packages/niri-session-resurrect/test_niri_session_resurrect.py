import json
import os
import pathlib
import tempfile
import unittest

import niri_session_resurrect as mod


def make_fake_proc(
    root: pathlib.Path,
    pid: int,
    ppid: int,
    cmdline: list[str],
    cwd: str,
    fds: list[str] | None = None,
) -> None:
    pdir = root / str(pid)
    (pdir / "fd").mkdir(parents=True, exist_ok=True)
    exe_comm = os.path.basename(cmdline[0]) if cmdline else "proc"
    (pdir / "stat").write_text(
        f"{pid} ({exe_comm}) S {ppid} 1 1 0 -1\n", encoding="utf-8"
    )
    (pdir / "cmdline").write_bytes(
        b"\0".join(arg.encode("utf-8") for arg in cmdline) + b"\0"
    )
    os.symlink(cwd, pdir / "cwd")
    for idx, target in enumerate(fds or [], 3):
        os.symlink(target, pdir / "fd" / str(idx))


class NiriSessionResurrectTest(unittest.TestCase):
    def test_capture_classifies_agy_omp_shell_and_brave(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            proc_root = tmp_path / "proc"
            proc_root.mkdir()
            work_dir = tmp_path / "work"
            work_dir.mkdir()

            conv_fd = "7f11581e-69ea-4375-a641-01af642041e0"
            conv_arg = "9f490fc5-46b7-4fd6-af92-8634a4e81296"
            omp_sess = "/home/john/.omp/agent/sessions/-tmp/2026-11-12T15-39-02-464Z_01a1d069.jsonl"

            # Window 1: fresh agy (no --resume flag, detected via open .db FD)
            make_fake_proc(proc_root, 100, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(proc_root, 101, 100, ["/bin/zsh"], str(work_dir))
            make_fake_proc(
                proc_root,
                102,
                101,
                ["/nix/store/x/bin/agy"],
                str(work_dir),
                fds=[
                    f"/home/john/.gemini/antigravity-cli/conversations/{conv_fd}.db",
                    "/home/john/.gemini/antigravity-cli/log/cli-20261203.log",
                ],
            )

            # Window 2: resumed agy (detected via --resume flag when no FD yet)
            make_fake_proc(proc_root, 200, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(
                proc_root,
                201,
                200,
                ["/nix/store/x/bin/agy", "--resume", conv_arg],
                str(work_dir),
            )

            # Window 3: omp (detected via open .jsonl FD, ignoring changes.jsonl)
            make_fake_proc(proc_root, 300, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(
                proc_root,
                301,
                300,
                ["/nix/store/x/lib/omp/omp"],
                str(work_dir),
                fds=[
                    "/home/john/.omp/agent/sessions/-tmp/sub/changes.jsonl",
                    omp_sess,
                ],
            )

            # Window 4: plain shell
            make_fake_proc(proc_root, 400, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(proc_root, 401, 400, ["/bin/zsh"], str(work_dir))

            windows = [
                {
                    "id": 20,
                    "app_id": "brave-origin",
                    "title": "Example - Brave Origin",
                    "pid": 900,
                    "workspace_id": 1,
                    "layout": {"pos_in_scrolling_layout": [5, 1]},
                },
                {
                    "id": 12,
                    "app_id": "dev.rockorager.monstar",
                    "title": "π > JAMF: Hide jamf",
                    "pid": 300,
                    "workspace_id": 1,
                    "layout": {"pos_in_scrolling_layout": [3, 1]},
                },
                {
                    "id": 10,
                    "app_id": "dev.rockorager.monstar",
                    "title": "agy: Feedback Panel",
                    "pid": 100,
                    "workspace_id": 1,
                    "layout": {"pos_in_scrolling_layout": [1, 1]},
                },
                {
                    "id": 11,
                    "app_id": "dev.rockorager.monstar",
                    "title": "agy: Tool Iteration",
                    "pid": 200,
                    "workspace_id": 1,
                    "layout": {"pos_in_scrolling_layout": [2, 1]},
                },
                {
                    "id": 13,
                    "app_id": "dev.rockorager.monstar",
                    "title": "zsh",
                    "pid": 400,
                    "workspace_id": 1,
                    "layout": {"pos_in_scrolling_layout": [4, 1]},
                },
            ]

            snap = mod.capture_snapshot(
                windows=windows, proc_root=proc_root, boot_id="boot-A"
            )
            entries = snap["entries"]
            self.assertEqual(
                [e["kind"] for e in entries],
                ["agy", "agy", "omp", "shell", "brave-origin"],
            )
            self.assertEqual(entries[0]["conversation_id"], conv_fd)
            self.assertEqual(entries[0]["title"], "Feedback Panel")
            self.assertEqual(entries[1]["conversation_id"], conv_arg)
            self.assertEqual(entries[2]["session"], omp_sess)
            self.assertEqual(entries[2]["title"], "JAMF: Hide jamf")
            self.assertEqual(entries[3]["cwd"], str(work_dir))

    def test_per_session_history_preserves_previous_boot_and_skips_recovery_shells(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            boot_a_snap = {
                "version": 2,
                "boot_id": "boot-A",
                "niri_socket": "/run/user/1000/niri.wayland-1.100.sock",
                "captured_at": "2026-12-03T15:00:00+00:00",
                "entries": [{"kind": "brave-origin", "title": "Tab"}],
            }
            path_a = mod.save_snapshot(boot_a_snap, state_dir)
            self.assertIsNotNone(path_a)

            # Identical content (even with newer captured_at) must not rewrite.
            boot_a_dup = dict(boot_a_snap, captured_at="2026-12-03T15:05:00+00:00")
            self.assertIsNone(mod.save_snapshot(boot_a_dup, state_dir))

            # Empty snapshot must not be saved.
            self.assertIsNone(
                mod.save_snapshot(
                    {
                        "version": 2,
                        "boot_id": "boot-B",
                        "captured_at": "2026-12-03T16:10:00+00:00",
                        "entries": [],
                    },
                    state_dir,
                )
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, False, current_boot_id="boot-B"
                ),
                path_a,
            )

            # Watcher ignores shell-only recovery sessions.
            boot_b_shell = {
                "version": 2,
                "boot_id": "boot-B",
                "niri_socket": "/run/user/1000/niri.wayland-1.200.sock",
                "captured_at": "2026-12-03T16:20:00+00:00",
                "entries": [{"kind": "shell", "cwd": "/home/john", "title": "zsh"}],
            }
            self.assertIsNone(
                mod.save_snapshot(
                    boot_b_shell, state_dir, require_app_entries=True
                )
            )

            # Even if manually saved, a shell-only session on boot-B never clobbers
            # boot-A, and a third boot still picks boot-A by default.
            path_b = mod.save_snapshot(boot_b_shell, state_dir)
            self.assertIsNotNone(path_b)
            self.assertNotEqual(path_a, path_b)
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, False, current_boot_id="boot-B"
                ),
                path_a,
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, True, current_boot_id="boot-B"
                ),
                path_b,
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, False, current_boot_id="boot-C"
                ),
                path_a,
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir,
                    None,
                    False,
                    current_boot_id="boot-C",
                    include_shells=True,
                ),
                path_b,
            )

    def test_legacy_state_files_still_work_when_sessions_dir_absent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            mod.write_json_atomic(
                state_dir / "previous-boot.json",
                {
                    "version": 1,
                    "boot_id": "boot-old",
                    "captured_at": "2026-12-16T20:00:00+00:00",
                    "entries": [{"kind": "brave-origin", "title": "Old"}],
                },
            )
            mod.write_json_atomic(
                state_dir / "last.json",
                {
                    "version": 1,
                    "boot_id": "boot-cur",
                    "captured_at": "2026-12-17T10:00:00+00:00",
                    "entries": [{"kind": "shell", "cwd": "/tmp", "title": "zsh"}],
                },
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, False, current_boot_id="boot-cur"
                ),
                state_dir / "previous-boot.json",
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, True, current_boot_id="boot-cur"
                ),
                state_dir / "last.json",
            )

    def test_plan_restore_is_idempotent_and_staggered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            snap = {
                "entries": [
                    {"kind": "brave-origin", "title": "Win 1"},
                    {"kind": "brave-origin", "title": "Win 2"},
                    {
                        "kind": "omp",
                        "session": "/s/one.jsonl",
                        "cwd": tmp,
                        "title": "One",
                    },
                    {
                        "kind": "omp",
                        "session": "/s/two.jsonl",
                        "cwd": tmp,
                        "title": "Two",
                    },
                    {
                        "kind": "agy",
                        "conversation_id": "11111111-1111-1111-1111-111111111111",
                        "cwd": tmp,
                        "title": "A1",
                    },
                    {
                        "kind": "agy",
                        "conversation_id": "22222222-2222-2222-2222-222222222222",
                        "cwd": tmp,
                        "title": "A2",
                    },
                    {"kind": "shell", "cwd": tmp, "title": "zsh"},
                ]
            }
            actions = mod.plan_restore_actions(
                snap,
                brave_open=False,
                open_agy={"11111111-1111-1111-1111-111111111111"},
                open_omp={"/s/one.jsonl"},
                include_shells=False,
                monstar_bin="/bin/monstar",
                brave_bin="/bin/brave-origin",
                zsh_bin="/bin/zsh",
            )
            self.assertEqual(
                [a["kind"] for a in actions], ["brave-origin", "omp", "agy"]
            )
            self.assertEqual(
                actions[0]["command"], ["/bin/brave-origin", "--restore-last-session"]
            )
            self.assertEqual(actions[1]["delay"], 0.7)
            self.assertEqual(actions[2]["delay"], 1.2)
            self.assertIn(
                "22222222-2222-2222-2222-222222222222", actions[2]["command"][-1]
            )

    def test_backup_brave_sessions_prunes_old_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            state_dir = tmp_path / "state"
            profile = tmp_path / "Default"
            (profile / "Sessions").mkdir(parents=True)
            (profile / "Sessions" / "Session_1").write_text("data", encoding="utf-8")
            (profile / "Preferences").write_text("{}", encoding="utf-8")

            backups_root = state_dir / "brave-backups"
            for i in range(6):
                (backups_root / f"backup-2026010{i}T000000Z-1").mkdir(parents=True)

            created = mod.backup_brave_sessions(state_dir, brave_profile_dir=profile)
            self.assertIsNotNone(created)
            self.assertTrue((created / "Sessions" / "Session_1").exists())
            self.assertTrue((created / "Preferences").exists())
            remaining = [p for p in backups_root.iterdir() if p.is_dir()]
            self.assertEqual(len(remaining), mod.MAX_BRAVE_BACKUPS)

    def test_build_systemd_run_command_forwards_wayland_env(self) -> None:
        cmd = mod.build_systemd_run_command(
            "resurrect-1",
            "/home/john",
            ["/bin/monstar"],
            env={
                "WAYLAND_DISPLAY": "wayland-1",
                "NIRI_SOCKET": "/run/user/1000/niri.sock",
                "OTHER": "no",
            },
        )
        self.assertIn("--collect", cmd)
        self.assertIn("--unit=resurrect-1", cmd)
        self.assertIn("--working-directory=/home/john", cmd)
        self.assertIn("--setenv=WAYLAND_DISPLAY=wayland-1", cmd)
        self.assertIn("--setenv=NIRI_SOCKET=/run/user/1000/niri.sock", cmd)
        self.assertFalse(any("OTHER=" in arg for arg in cmd))

    def test_capture_records_placement_and_sorts_by_output_workspace_col_row(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            proc_root = tmp_path / "proc"
            proc_root.mkdir()
            work_dir = tmp_path / "work"
            work_dir.mkdir()

            make_fake_proc(proc_root, 100, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(
                proc_root,
                101,
                100,
                ["/nix/store/x/lib/omp/omp", "--resume", "/s/a.jsonl"],
                str(work_dir),
            )
            make_fake_proc(proc_root, 200, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(
                proc_root,
                201,
                200,
                ["/nix/store/x/lib/omp/omp", "--resume", "/s/b.jsonl"],
                str(work_dir),
            )
            make_fake_proc(proc_root, 300, 1, ["/bin/monstar"], str(work_dir))
            make_fake_proc(
                proc_root,
                301,
                300,
                ["/nix/store/x/lib/omp/omp", "--resume", "/s/float.jsonl"],
                str(work_dir),
            )

            workspaces = [
                {
                    "id": 10,
                    "idx": 2,
                    "name": "comms",
                    "output": "eDP-1",
                    "is_active": False,
                    "is_focused": False,
                },
                {
                    "id": 20,
                    "idx": 1,
                    "name": None,
                    "output": "DP-9",
                    "is_active": True,
                    "is_focused": True,
                },
            ]
            windows = [
                {
                    "id": 3,
                    "app_id": "dev.rockorager.monstar",
                    "title": "π > Float",
                    "pid": 300,
                    "workspace_id": 20,
                    "is_floating": True,
                    "layout": {
                        "pos_in_scrolling_layout": None,
                        "window_size": [800, 600],
                        "tile_pos_in_workspace_view": [120.4, 80.6],
                    },
                },
                {
                    "id": 2,
                    "app_id": "dev.rockorager.monstar",
                    "title": "π > Comms",
                    "pid": 200,
                    "workspace_id": 10,
                    "is_floating": False,
                    "layout": {
                        "pos_in_scrolling_layout": [1, 1],
                        "window_size": [936, 1193],
                    },
                },
                {
                    "id": 1,
                    "app_id": "dev.rockorager.monstar",
                    "title": "π > Main",
                    "pid": 100,
                    "workspace_id": 20,
                    "is_floating": False,
                    "layout": {
                        "pos_in_scrolling_layout": [2, 1],
                        "window_size": [1896, 2073],
                    },
                },
            ]

            snap = mod.capture_snapshot(
                windows=windows,
                workspaces=workspaces,
                proc_root=proc_root,
                boot_id="boot-1",
                niri_socket="/run/user/1000/niri.wayland-1.100.sock",
            )
            self.assertEqual(snap["version"], 2)
            self.assertEqual(
                snap["niri_socket"], "/run/user/1000/niri.wayland-1.100.sock"
            )
            self.assertEqual(len(snap["workspaces"]), 2)
            # Sorted: DP-9 ws1 tiled -> DP-9 ws1 floating -> eDP-1 ws2 tiled
            self.assertEqual(
                [e["title"] for e in snap["entries"]], ["Main", "Float", "Comms"]
            )
            self.assertEqual(
                snap["entries"][0]["placement"],
                {
                    "output": "DP-9",
                    "workspace_idx": 1,
                    "workspace_name": None,
                    "is_floating": False,
                    "col": 2,
                    "row": 1,
                    "width": 1896,
                    "height": 2073,
                    "floating_pos": None,
                },
            )
            self.assertEqual(
                snap["entries"][1]["placement"],
                {
                    "output": "DP-9",
                    "workspace_idx": 1,
                    "workspace_name": None,
                    "is_floating": True,
                    "col": None,
                    "row": None,
                    "width": 800,
                    "height": 600,
                    "floating_pos": [120, 81],
                },
            )
            self.assertEqual(snap["entries"][2]["placement"]["workspace_name"], "comms")

    def test_same_boot_niri_restart_keeps_separate_session_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            niri_1 = {
                "version": 2,
                "boot_id": "boot-A",
                "niri_socket": "/run/user/1000/niri.wayland-1.100.sock",
                "captured_at": "2026-12-17T22:05:00+00:00",
                "entries": [{"kind": "omp", "session": "/s/cedar.jsonl"}],
            }
            path_1 = mod.save_snapshot(niri_1, state_dir)
            self.assertIsNotNone(path_1)

            # Before any snapshot in restarted Niri, restore picks niri_1's file.
            self.assertEqual(
                mod.select_restore_file(
                    state_dir,
                    None,
                    False,
                    current_boot_id="boot-A",
                    current_niri_socket="/run/user/1000/niri.wayland-1.200.sock",
                ),
                path_1,
            )

            # Snapshot in restarted Niri writes a new file; niri_1 stays intact.
            niri_2 = {
                "version": 2,
                "boot_id": "boot-A",
                "niri_socket": "/run/user/1000/niri.wayland-1.200.sock",
                "captured_at": "2026-12-17T22:09:00+00:00",
                "entries": [{"kind": "omp", "session": "/s/debug.jsonl"}],
            }
            path_2 = mod.save_snapshot(niri_2, state_dir)
            self.assertIsNotNone(path_2)
            self.assertNotEqual(path_1, path_2)
            self.assertEqual(
                mod.select_restore_file(
                    state_dir,
                    None,
                    False,
                    current_boot_id="boot-A",
                    current_niri_socket="/run/user/1000/niri.wayland-1.200.sock",
                ),
                path_1,
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir,
                    None,
                    True,
                    current_boot_id="boot-A",
                    current_niri_socket="/run/user/1000/niri.wayland-1.200.sock",
                ),
                path_2,
            )

    def test_snapshot_event_filter_and_spinner_dedup(self) -> None:
        self.assertTrue(
            mod.is_snapshot_event_line('{"WindowOpenedOrChanged":{"window":{}}}')
        )
        self.assertTrue(
            mod.is_snapshot_event_line('{"WindowLayoutsChanged":{"changes":[]}}')
        )
        self.assertFalse(
            mod.is_snapshot_event_line('{"WindowFocusChanged":{"id":1}}')
        )
        self.assertFalse(mod.is_snapshot_event_line('{"ConfigLoaded":{"failed":false}}'))
        self.assertFalse(mod.is_snapshot_event_line("not json"))

        s1 = {
            "boot_id": "boot-A",
            "niri_socket": "/run/user/1000/niri.wayland-1.100.sock",
            "workspaces": [],
            "entries": [
                {
                    "kind": "omp",
                    "session": "/s/a.jsonl",
                    "cwd": "/tmp",
                    "title": "π ⠇ AUTHZ: Busy",
                    "placement": {"output": "DP-9", "workspace_idx": 1, "col": 1},
                }
            ],
        }
        s2 = {
            **s1,
            "entries": [{**s1["entries"][0], "title": "π ⠙ AUTHZ: Busy"}],
        }
        self.assertEqual(mod.snapshot_fingerprint(s1), mod.snapshot_fingerprint(s2))

    def test_apply_window_placement_moves_sizes_stacks_and_handles_floating(
        self,
    ) -> None:
        calls: list[tuple[str, ...]] = []
        windows_state = [
            {
                "id": 50,
                "workspace_id": 1,
                "is_floating": False,
                "layout": {"pos_in_scrolling_layout": [1, 1]},
            },
            {
                "id": 51,
                "workspace_id": 3,
                "is_floating": False,
                "layout": {"pos_in_scrolling_layout": [4, 1]},
            },
            {
                "id": 52,
                "workspace_id": 1,
                "is_floating": False,
                "layout": {"pos_in_scrolling_layout": [2, 1]},
            },
        ]
        workspaces_state = [
            {"id": 1, "idx": 1, "name": None, "output": "eDP-1"},
            {"id": 2, "idx": 2, "name": None, "output": "DP-9"},
            {"id": 3, "idx": 1, "name": None, "output": "DP-9"},
        ]

        def fake_run(*args: str) -> bool:
            calls.append(args)
            if args[0] == "move-window-to-monitor":
                wid = int(args[2])
                for w in windows_state:
                    if w["id"] == wid:
                        w["workspace_id"] = 3
            return True

        anchors: dict[tuple[str, int, int], int] = {}
        multi_row = {("DP-9", 1, 2)}

        # Row 1 of stacked column (DP-9, ws 1, col 2)
        mod.apply_window_placement(
            50,
            {
                "output": "DP-9",
                "workspace_idx": 1,
                "workspace_name": None,
                "is_floating": False,
                "col": 2,
                "row": 1,
                "width": 1896,
                "height": 1000,
                "floating_pos": None,
            },
            live_outputs={"eDP-1", "DP-9"},
            column_anchors=anchors,
            multi_row_cols=multi_row,
            run_action=fake_run,
            get_windows=lambda: windows_state,
            get_workspaces=lambda: workspaces_state,
        )
        self.assertIn(("move-window-to-monitor", "--id", "50", "DP-9"), calls)
        self.assertIn(("move-column-to-index", "2"), calls)
        self.assertIn(("set-window-width", "--id", "50", "1896"), calls)
        self.assertIn(("set-window-height", "--id", "50", "1000"), calls)

        # Simulate window 50 now sitting at col 2 on workspace 3
        windows_state[0]["layout"]["pos_in_scrolling_layout"] = [2, 1]
        calls.clear()

        # Row 2 of same column (currently at col 4 -> moves to col 3 -> consumes left)
        mod.apply_window_placement(
            51,
            {
                "output": "DP-9",
                "workspace_idx": 1,
                "workspace_name": None,
                "is_floating": False,
                "col": 2,
                "row": 2,
                "width": 1896,
                "height": 1073,
                "floating_pos": None,
            },
            live_outputs={"eDP-1", "DP-9"},
            column_anchors=anchors,
            multi_row_cols=multi_row,
            run_action=fake_run,
            get_windows=lambda: windows_state,
            get_workspaces=lambda: workspaces_state,
        )
        self.assertIn(("move-column-to-index", "3"), calls)
        self.assertIn(("consume-or-expel-window-left", "--id", "51"), calls)
        self.assertIn(("set-window-height", "--id", "51", "1073"), calls)

        # Floating window with disconnected output skips monitor move and pixel sizing
        calls.clear()
        mod.apply_window_placement(
            52,
            {
                "output": "DP-MISSING",
                "workspace_idx": 2,
                "workspace_name": None,
                "is_floating": True,
                "col": None,
                "row": None,
                "width": 900,
                "height": 700,
                "floating_pos": [50, 60],
            },
            live_outputs={"eDP-1", "DP-9"},
            column_anchors=anchors,
            multi_row_cols=multi_row,
            run_action=fake_run,
            get_windows=lambda: windows_state,
            get_workspaces=lambda: workspaces_state,
        )
        self.assertFalse(any(c[0] == "move-window-to-monitor" for c in calls))
        self.assertIn(
            ("move-window-to-workspace", "--window-id", "52", "--focus", "false", "2"),
            calls,
        )
        self.assertIn(("move-window-to-floating", "--id", "52"), calls)
        self.assertFalse(any(c[0] == "set-window-width" for c in calls))

    def test_match_brave_windows_prefers_exact_title_then_order(self) -> None:
        live = [
            {"id": 101, "title": "Cedar Language - Brave Origin"},
            {"id": 102, "title": "Updated Tab - Brave Origin"},
        ]
        entries = [
            {
                "kind": "brave-origin",
                "title": "Old Tab - Brave Origin",
                "placement": {"output": "DP-9", "workspace_idx": 1, "col": 2, "row": 1},
            },
            {
                "kind": "brave-origin",
                "title": "Cedar Language - Brave Origin",
                "placement": {"output": "DP-9", "workspace_idx": 1, "col": 3, "row": 1},
            },
        ]
        pairs = mod.match_brave_windows(live, entries)
        self.assertEqual([(w["id"], e["placement"]["col"]) for w, e in pairs], [(102, 2), (101, 3)])


if __name__ == "__main__":
    unittest.main()
