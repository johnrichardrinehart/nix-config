"""Unit tests for agy_sleep_inhibit."""

from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import agy_sleep_inhibit as mod


class TestUnitName(unittest.TestCase):
    def test_uuid_preserved(self) -> None:
        conv = "8c524dfb-c991-4973-9191-da90b2fb72d5"
        self.assertEqual(mod.unit_name(conv), f"agy-sleep-inhibit-{conv}.service")

    def test_empty_uses_default(self) -> None:
        self.assertEqual(mod.unit_name(""), "agy-sleep-inhibit-default.service")
        self.assertEqual(mod.unit_name("   "), "agy-sleep-inhibit-default.service")

    def test_unsafe_chars_sanitized_with_hash(self) -> None:
        a = mod.unit_name("conv/with spaces:1")
        b = mod.unit_name("conv/with spaces:2")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("agy-sleep-inhibit-"))
        self.assertTrue(a.endswith(".service"))
        self.assertNotIn(" ", a)
        self.assertNotIn("/", a)


class TestFindOwnerPid(unittest.TestCase):
    def test_walks_ancestors_to_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "100").mkdir()
            (proc / "100" / "stat").write_text(
                "100 (monstar) S 1 100 100\n", encoding="utf-8"
            )
            (proc / "200").mkdir()
            (proc / "200" / "stat").write_text(
                "200 (agy) S 100 200 100\n", encoding="utf-8"
            )
            (proc / "300").mkdir()
            (proc / "300" / "stat").write_text(
                "300 (sh) S 200 300 100\n", encoding="utf-8"
            )

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_SLEEP_INHIBIT_OWNER_PID", None)
                self.assertEqual(mod.find_owner_pid(start_pid=300, proc_root=proc), 200)

    def test_handles_parens_in_comm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "50").mkdir()
            (proc / "50" / "stat").write_text("50 (agy) S 1 50 50\n", encoding="utf-8")
            (proc / "60").mkdir()
            (proc / "60" / "stat").write_text(
                "60 (weird (sh)) S 50 60 50\n", encoding="utf-8"
            )

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_SLEEP_INHIBIT_OWNER_PID", None)
                self.assertEqual(mod.find_owner_pid(start_pid=60, proc_root=proc), 50)

    def test_falls_back_to_start_pid_when_no_agy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            (proc / "77").mkdir()
            (proc / "77" / "stat").write_text("77 (bash) S 1 77 77\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("AGY_SLEEP_INHIBIT_OWNER_PID", None)
                self.assertEqual(mod.find_owner_pid(start_pid=77, proc_root=proc), 77)


class TestAcquireRelease(unittest.TestCase):
    def test_acquire_skips_when_already_active(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str]) -> int:
            calls.append(argv)
            return 0

        with mock.patch.object(mod, "_run_quiet", side_effect=fake_run):
            result = mod.acquire("conv-1", owner_pid=4242, self_path="/bin/hook")

        self.assertEqual(result, {})
        self.assertEqual(len(calls), 1)
        self.assertEqual(
            calls[0],
            [
                mod.SYSTEMCTL,
                "--user",
                "is-active",
                "--quiet",
                "agy-sleep-inhibit-conv-1.service",
            ],
        )

    def test_acquire_starts_transient_unit_when_inactive(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str]) -> int:
            calls.append(argv)
            return 3 if len(calls) == 1 else 0

        with mock.patch.object(mod, "_run_quiet", side_effect=fake_run):
            result = mod.acquire("conv-2", owner_pid=4242, self_path="/bin/hook")

        self.assertEqual(result, {})
        self.assertEqual(len(calls), 2)
        start_cmd = calls[1]
        self.assertIn("--unit=agy-sleep-inhibit-conv-2.service", start_cmd)
        self.assertIn("--collect", start_cmd)
        self.assertIn("--what=idle", start_cmd)
        self.assertNotIn("--what=sleep", start_cmd)
        self.assertIn("--mode=block", start_cmd)
        self.assertIn("--who=agy", start_cmd)
        self.assertEqual(start_cmd[-3:], ["/bin/hook", "watch", "4242"])

    def test_acquire_fails_open_when_systemd_unavailable(self) -> None:
        with mock.patch.object(mod, "_run_quiet", return_value=1):
            result = mod.acquire("conv-3", owner_pid=4242, self_path="/bin/hook")
        self.assertEqual(result, {})

    def test_release_stops_unit_and_allows_stop(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str]) -> int:
            calls.append(argv)
            return 0

        with mock.patch.object(mod, "_run_quiet", side_effect=fake_run):
            result = mod.release(
                "conv-4",
                payload={"hookEventName": "Stop", "fullyIdle": True},
            )

        self.assertEqual(result, {"decision": "allow"})
        self.assertEqual(
            calls,
            [[mod.SYSTEMCTL, "--user", "stop", "agy-sleep-inhibit-conv-4.service"]],
        )

    def test_release_keeps_unit_when_fully_idle_false(self) -> None:
        calls: list[list[str]] = []

        with mock.patch.object(mod, "_run_quiet", side_effect=calls.append):
            result = mod.release(
                "conv-5",
                payload={"hookEventName": "Stop", "fullyIdle": False},
            )

        self.assertEqual(result, {"decision": "allow"})
        self.assertEqual(calls, [])

    def test_release_keeps_unit_when_stop_omits_fully_idle(self) -> None:
        calls: list[list[str]] = []

        with mock.patch.object(mod, "_run_quiet", side_effect=calls.append):
            result = mod.release(
                "conv-6",
                payload={
                    "hookEventName": "Stop",
                    "terminationReason": "NO_TOOL_CALL",
                },
            )

        self.assertEqual(result, {"decision": "allow"})
        self.assertEqual(calls, [])

    def test_release_stops_unit_for_manual_release_without_stop_event(self) -> None:
        calls: list[list[str]] = []

        def fake_run(argv: list[str]) -> int:
            calls.append(argv)
            return 0

        with mock.patch.object(mod, "_run_quiet", side_effect=fake_run):
            result = mod.release("conv-7", payload={"conversationId": "conv-7"})

        self.assertEqual(result, {"decision": "allow"})
        self.assertEqual(
            calls,
            [[mod.SYSTEMCTL, "--user", "stop", "agy-sleep-inhibit-conv-7.service"]],
        )


class TestWatch(unittest.TestCase):
    def test_watch_exits_when_owner_exits(self) -> None:
        owner = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(0.15)"]
        )
        try:
            rc = mod.watch(owner.pid)
        finally:
            owner.wait(timeout=5)
        self.assertEqual(rc, 0)

    def test_watch_exits_on_sigterm(self) -> None:
        owner = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        watcher = subprocess.Popen(
            [sys.executable, str(Path(mod.__file__).resolve()), "watch", str(owner.pid)]
        )
        try:
            time.sleep(0.2)
            watcher.send_signal(signal.SIGTERM)
            rc = watcher.wait(timeout=5)
        finally:
            owner.terminate()
            owner.wait(timeout=5)
        self.assertEqual(rc, 0)


class TestPayloadParsing(unittest.TestCase):
    def test_invalid_json_returns_empty_dict(self) -> None:
        self.assertEqual(mod.read_hook_payload(io.StringIO("{not-json")), {})
        self.assertEqual(mod.read_hook_payload(io.StringIO("")), {})


if __name__ == "__main__":
    unittest.main()
