"""Unit tests for waybar_slicemk_battery."""

from __future__ import annotations

import io
import json
import unittest
from typing import Any

from dbus_fast import Variant

import waybar_slicemk_battery as mod

DEV_PATH = "/org/bluez/hci0/dev_C5_EA_0A_ED_F6_DD"
LEFT_SVC = f"{DEV_PATH}/service000c"
LEFT_CHAR = f"{LEFT_SVC}/char000d"
LEFT_PRES = f"{LEFT_CHAR}/desc0010"
RIGHT_SVC = f"{DEV_PATH}/service0011"
RIGHT_CHAR = f"{RIGHT_SVC}/char0012"
RIGHT_PRES = f"{RIGHT_CHAR}/desc0015"
RIGHT_USER = f"{RIGHT_CHAR}/desc0016"


def _pres_bytes(description: int) -> bytes:
    return bytes([0x04, 0x00, 0xAD, 0x27, 0x01]) + description.to_bytes(2, "little")


def _make_dongleless_objects(
    *,
    connected: bool = True,
    resolved: bool = True,
    left_cached: bytes = b"",
    right_cached: bytes = b"",
    user_desc_cached: bytes = b"",
    pres_cached: bool = False,
    battery1_pct: int = 45,
) -> dict[str, dict[str, dict[str, Any]]]:
    return {
        "/org/bluez/hci0/dev_EF_80_80_3F_AE_69": {
            mod.DEVICE_IFACE: {
                "Name": Variant("s", "MX Master 3"),
                "Alias": Variant("s", "MX Master 3"),
                "Connected": Variant("b", True),
                "ServicesResolved": Variant("b", True),
            },
        },
        DEV_PATH: {
            mod.DEVICE_IFACE: {
                "Name": Variant("s", "SliceMK Kbd"),
                "Alias": Variant("s", "SliceMK Kbd"),
                "Connected": Variant("b", connected),
                "ServicesResolved": Variant("b", resolved),
            },
            mod.BATTERY_IFACE: {
                "Percentage": Variant("y", battery1_pct),
            },
        },
        LEFT_SVC: {
            mod.GATT_SERVICE_IFACE: {
                "Handle": Variant("q", 12),
                "UUID": Variant("s", mod.BATTERY_SERVICE_UUID),
                "Device": Variant("o", DEV_PATH),
            },
        },
        LEFT_CHAR: {
            mod.GATT_CHAR_IFACE: {
                "Handle": Variant("q", 13),
                "UUID": Variant("s", mod.BATTERY_LEVEL_UUID),
                "Service": Variant("o", LEFT_SVC),
                "Flags": Variant("as", ["read", "notify"]),
                "Value": Variant("ay", left_cached),
            },
        },
        LEFT_PRES: {
            mod.GATT_DESC_IFACE: {
                "Handle": Variant("q", 16),
                "UUID": Variant("s", mod.PRESENTATION_FORMAT_UUID),
                "Characteristic": Variant("o", LEFT_CHAR),
                "Value": Variant(
                    "ay",
                    _pres_bytes(mod.PRESENTATION_MAIN) if pres_cached else b"",
                ),
            },
        },
        RIGHT_SVC: {
            mod.GATT_SERVICE_IFACE: {
                "Handle": Variant("q", 17),
                "UUID": Variant("s", mod.BATTERY_SERVICE_UUID),
                "Device": Variant("o", DEV_PATH),
            },
        },
        RIGHT_CHAR: {
            mod.GATT_CHAR_IFACE: {
                "Handle": Variant("q", 18),
                "UUID": Variant("s", mod.BATTERY_LEVEL_UUID),
                "Service": Variant("o", RIGHT_SVC),
                "Flags": Variant("as", ["read", "notify"]),
                "Value": Variant("ay", right_cached),
            },
        },
        RIGHT_PRES: {
            mod.GATT_DESC_IFACE: {
                "Handle": Variant("q", 21),
                "UUID": Variant("s", mod.PRESENTATION_FORMAT_UUID),
                "Characteristic": Variant("o", RIGHT_CHAR),
                "Value": Variant(
                    "ay",
                    _pres_bytes(mod.PRESENTATION_AUXILIARY) if pres_cached else b"",
                ),
            },
        },
        RIGHT_USER: {
            mod.GATT_DESC_IFACE: {
                "Handle": Variant("q", 22),
                "UUID": Variant("s", mod.USER_DESC_UUID),
                "Characteristic": Variant("o", RIGHT_CHAR),
                "Value": Variant("ay", user_desc_cached),
            },
        },
    }


class FakeTransport:
    """In-memory BlueZ transport for deterministic monitor tests."""

    def __init__(
        self,
        objects: dict[str, dict[str, dict[str, Any]]],
        char_values: dict[str, bytes] | None = None,
        desc_values: dict[str, bytes] | None = None,
    ) -> None:
        self.objects = objects
        self.char_values = dict(char_values or {})
        self.desc_values = dict(desc_values or {})
        self.started_notify: list[str] = []
        self.stopped_notify: list[str] = []
        self.fail_managed_objects = False

    async def get_managed_objects(self) -> dict[str, dict[str, dict[str, Any]]]:
        if self.fail_managed_objects:
            raise RuntimeError("org.freedesktop.DBus.Error.ServiceUnknown")
        return self.objects

    async def read_characteristic(self, path: str) -> bytes | None:
        return self.char_values.get(path)

    async def read_descriptor(self, path: str) -> bytes | None:
        return self.desc_values.get(path)

    async def start_notify(self, path: str) -> bool:
        self.started_notify.append(path)
        return True

    async def stop_notify(self, path: str) -> None:
        self.stopped_notify.append(path)


class ClassificationTests(unittest.TestCase):
    def test_dongleless_left_central_classification(self) -> None:
        chars = [
            mod.BatteryCharInfo(
                path=LEFT_CHAR,
                handle=13,
                flags=("read", "notify"),
                cached_value=b"",
                pres_format_value=_pres_bytes(mod.PRESENTATION_MAIN),
            ),
            mod.BatteryCharInfo(
                path=RIGHT_CHAR,
                handle=18,
                flags=("read", "notify"),
                cached_value=b"",
                user_desc_value=b"Peripheral 0",
                pres_format_value=_pres_bytes(mod.PRESENTATION_AUXILIARY),
            ),
        ]
        self.assertEqual(mod.classify_halves(chars), (LEFT_CHAR, RIGHT_CHAR, True))

    def test_dongle_mode_classification(self) -> None:
        chars = [
            mod.BatteryCharInfo(
                path=f"{DEV_PATH}/service000c/char000d",
                handle=13,
                flags=("read", "notify"),
                cached_value=b"",
                pres_format_value=_pres_bytes(mod.PRESENTATION_MAIN),
            ),
            mod.BatteryCharInfo(
                path=f"{DEV_PATH}/service0011/char0012",
                handle=18,
                flags=("read", "notify"),
                cached_value=b"",
                user_desc_value=b"Peripheral 0",
            ),
            mod.BatteryCharInfo(
                path=f"{DEV_PATH}/service0016/char0017",
                handle=23,
                flags=("read", "notify"),
                cached_value=b"",
                user_desc_value=b"Peripheral 1",
            ),
        ]
        self.assertEqual(
            mod.classify_halves(chars),
            (
                f"{DEV_PATH}/service0011/char0012",
                f"{DEV_PATH}/service0016/char0017",
                False,
            ),
        )

    def test_handle_order_fallback_when_descriptors_empty(self) -> None:
        chars = [
            mod.BatteryCharInfo(
                path=RIGHT_CHAR,
                handle=18,
                flags=("read", "notify"),
                cached_value=b"",
            ),
            mod.BatteryCharInfo(
                path=LEFT_CHAR,
                handle=13,
                flags=("read", "notify"),
                cached_value=b"",
            ),
        ]
        self.assertEqual(mod.classify_halves(chars), (LEFT_CHAR, RIGHT_CHAR, True))


class FormattingTests(unittest.TestCase):
    def test_missing_device_hides_module(self) -> None:
        self.assertEqual(mod.format_waybar_payload(None, None, None), {"text": ""})

    def test_normal_warning_and_critical_classes(self) -> None:
        normal = mod.format_waybar_payload("SliceMK Kbd", 45, 81)
        self.assertEqual(normal["text"], f"L 45% R 81% {mod.KEYBOARD_ICON}")
        self.assertEqual(normal["tooltip"], "SliceMK Kbd\nLeft: 45%\nRight: 81%")
        self.assertEqual(normal["class"], "normal")
        self.assertEqual(normal["percentage"], 45)

        warning = mod.format_waybar_payload("SliceMK Kbd", 80, 30)
        self.assertEqual(warning["class"], "warning")
        self.assertEqual(warning["percentage"], 30)

        critical = mod.format_waybar_payload("SliceMK Kbd", 12, 95)
        self.assertEqual(critical["class"], "critical")
        self.assertEqual(critical["percentage"], 12)

    def test_unknown_half_displays_dashes(self) -> None:
        payload = mod.format_waybar_payload("SliceMK Kbd", 50, None)
        self.assertEqual(payload["text"], f"L 50% R -- {mod.KEYBOARD_ICON}")
        self.assertEqual(payload["tooltip"], "SliceMK Kbd\nLeft: 50%\nRight: --")
        self.assertEqual(payload["class"], "normal")


class MonitorLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_connect_notify_disconnect_and_reconnect(self) -> None:
        objects = _make_dongleless_objects()
        transport = FakeTransport(
            objects,
            char_values={LEFT_CHAR: bytes([45]), RIGHT_CHAR: bytes([81])},
            desc_values={
                LEFT_PRES: _pres_bytes(mod.PRESENTATION_MAIN),
                RIGHT_PRES: _pres_bytes(mod.PRESENTATION_AUXILIARY),
                RIGHT_USER: b"Peripheral 0",
            },
        )
        stream = io.StringIO()
        monitor = mod.SliceMkBatteryMonitor(transport, stream)

        await monitor.sync()
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["text"], f"L 45% R 81% {mod.KEYBOARD_ICON}")
        self.assertEqual(set(transport.started_notify), {LEFT_CHAR, RIGHT_CHAR})

        # GATT notification updates right half immediately.
        needs_sync = monitor.handle_properties_changed(
            RIGHT_CHAR,
            mod.GATT_CHAR_IFACE,
            {"Value": Variant("ay", bytes([79]))},
        )
        self.assertFalse(needs_sync)
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(lines[-1]["text"], f"L 45% R 79% {mod.KEYBOARD_ICON}")

        # Duplicate value is not re-emitted.
        monitor.handle_properties_changed(
            RIGHT_CHAR,
            mod.GATT_CHAR_IFACE,
            {"Value": Variant("ay", bytes([79]))},
        )
        self.assertEqual(len(stream.getvalue().splitlines()), 2)

        # Disconnect hides the Waybar module immediately.
        needs_sync = monitor.handle_properties_changed(
            DEV_PATH,
            mod.DEVICE_IFACE,
            {"Connected": Variant("b", False)},
        )
        self.assertTrue(needs_sync)
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(lines[-1], {"text": ""})

        # Reconnect brings it back with fresh readings.
        transport.char_values[LEFT_CHAR] = bytes([14])
        transport.char_values[RIGHT_CHAR] = bytes([78])
        await monitor.sync()
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(lines[-1]["text"], f"L 14% R 78% {mod.KEYBOARD_ICON}")
        self.assertEqual(lines[-1]["class"], "critical")

        await monitor.shutdown()
        self.assertEqual(set(transport.stopped_notify), {LEFT_CHAR, RIGHT_CHAR})

    async def test_disconnected_device_emits_empty_text(self) -> None:
        transport = FakeTransport(_make_dongleless_objects(connected=False))
        stream = io.StringIO()
        monitor = mod.SliceMkBatteryMonitor(transport, stream)

        await monitor.sync()
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(lines, [{"text": ""}])
        self.assertEqual(transport.started_notify, [])

    async def test_bluez_disappearance_hides_module(self) -> None:
        transport = FakeTransport(
            _make_dongleless_objects(
                pres_cached=True, user_desc_cached=b"Peripheral 0"
            ),
            char_values={LEFT_CHAR: bytes([60]), RIGHT_CHAR: bytes([70])},
        )
        stream = io.StringIO()
        monitor = mod.SliceMkBatteryMonitor(transport, stream)

        await monitor.sync()
        self.assertEqual(
            json.loads(stream.getvalue().splitlines()[-1])["text"],
            f"L 60% R 70% {mod.KEYBOARD_ICON}",
        )

        needs_sync = monitor.handle_name_owner_changed(mod.BLUEZ_SERVICE, "")
        self.assertFalse(needs_sync)
        self.assertEqual(
            json.loads(stream.getvalue().splitlines()[-1]),
            {"text": ""},
        )

        # Service returning triggers a resync.
        self.assertTrue(monitor.handle_name_owner_changed(mod.BLUEZ_SERVICE, ":1.99"))

    async def test_no_partial_emit_when_read_triggers_properties_changed(self) -> None:
        transport = FakeTransport(
            _make_dongleless_objects(
                pres_cached=True, user_desc_cached=b"Peripheral 0"
            ),
            char_values={LEFT_CHAR: bytes([45]), RIGHT_CHAR: bytes([81])},
        )
        stream = io.StringIO()
        monitor = mod.SliceMkBatteryMonitor(transport, stream)
        original_read = transport.read_characteristic

        async def read_with_signal(path: str) -> bytes | None:
            val = await original_read(path)
            if val is not None:
                monitor.handle_properties_changed(
                    path,
                    mod.GATT_CHAR_IFACE,
                    {"Value": Variant("ay", val)},
                )
            return val

        transport.read_characteristic = read_with_signal  # type: ignore[method-assign]

        await monitor.sync()
        lines = [json.loads(line) for line in stream.getvalue().splitlines()]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["text"], f"L 45% R 81% {mod.KEYBOARD_ICON}")


if __name__ == "__main__":
    unittest.main()
