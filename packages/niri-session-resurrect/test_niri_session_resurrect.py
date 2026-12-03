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

    def test_boot_rotation_preserves_previous_boot(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = pathlib.Path(tmp)
            boot_a_snap = {
                "version": 1,
                "boot_id": "boot-A",
                "captured_at": "2026-12-03T15:00:00+00:00",
                "entries": [{"kind": "brave-origin", "title": "Tab"}],
            }
            mod.save_snapshot(boot_a_snap, state_dir)

            # Empty snapshot must not overwrite last.json.
            self.assertIsNone(
                mod.save_snapshot(
                    {
                        "version": 1,
                        "boot_id": "boot-B",
                        "captured_at": "x",
                        "entries": [],
                    },
                    state_dir,
                )
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, False, current_boot_id="boot-B"
                ),
                state_dir / "last.json",
            )

            # First non-empty snapshot on boot-B rotates boot-A into previous-boot.json.
            boot_b_1 = {
                "version": 1,
                "boot_id": "boot-B",
                "captured_at": "2026-12-03T16:20:00+00:00",
                "entries": [{"kind": "shell", "cwd": "/home/john", "title": "zsh"}],
            }
            mod.save_snapshot(boot_b_1, state_dir)
            prev = json.loads(
                (state_dir / "previous-boot.json").read_text(encoding="utf-8")
            )
            self.assertEqual(prev["boot_id"], "boot-A")
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, False, current_boot_id="boot-B"
                ),
                state_dir / "previous-boot.json",
            )
            self.assertEqual(
                mod.select_restore_file(
                    state_dir, None, True, current_boot_id="boot-B"
                ),
                state_dir / "last.json",
            )

            # Second snapshot on boot-B must NOT clobber previous-boot.json.
            boot_b_2 = {
                "version": 1,
                "boot_id": "boot-B",
                "captured_at": "2026-12-03T16:22:00+00:00",
                "entries": [{"kind": "shell", "cwd": "/tmp", "title": "zsh"}],
            }
            mod.save_snapshot(boot_b_2, state_dir)
            prev_after = json.loads(
                (state_dir / "previous-boot.json").read_text(encoding="utf-8")
            )
            self.assertEqual(prev_after["boot_id"], "boot-A")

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


if __name__ == "__main__":
    unittest.main()
