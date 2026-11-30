#!/usr/bin/env python3
"""Stream SliceMK left and right battery percentages for Waybar."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import signal
import sys
from dataclasses import dataclass
from typing import Any, Protocol, TextIO

from dbus_fast import BusType, Message, MessageType, Variant
from dbus_fast.aio import MessageBus

BLUEZ_SERVICE = "org.bluez"
DBUS_SERVICE = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
DBUS_IFACE = "org.freedesktop.DBus"
OBJECT_MANAGER_IFACE = "org.freedesktop.DBus.ObjectManager"
PROPERTIES_IFACE = "org.freedesktop.DBus.Properties"

DEVICE_IFACE = "org.bluez.Device1"
BATTERY_IFACE = "org.bluez.Battery1"
GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHAR_IFACE = "org.bluez.GattCharacteristic1"
GATT_DESC_IFACE = "org.bluez.GattDescriptor1"

BATTERY_SERVICE_UUID = "0000180f-0000-1000-8000-00805f9b34fb"
BATTERY_LEVEL_UUID = "00002a19-0000-1000-8000-00805f9b34fb"
USER_DESC_UUID = "00002901-0000-1000-8000-00805f9b34fb"
PRESENTATION_FORMAT_UUID = "00002904-0000-1000-8000-00805f9b34fb"

PRESENTATION_MAIN = 0x0106
PRESENTATION_AUXILIARY = 0x0108

KEYBOARD_ICON = "\uf11c"
WARNING_THRESHOLD = 30
CRITICAL_THRESHOLD = 15
DEFAULT_REFRESH_INTERVAL = 60.0
SYNC_DEBOUNCE_SECONDS = 0.15


@dataclass
class BatteryCharInfo:
    """Metadata for a GATT Battery Level characteristic on a device."""

    path: str
    handle: int
    flags: tuple[str, ...]
    cached_value: bytes
    user_desc_path: str | None = None
    user_desc_value: bytes = b""
    pres_format_path: str | None = None
    pres_format_value: bytes = b""


@dataclass
class SliceMkDevice:
    """Resolved BlueZ SliceMK device and its GATT Battery Level characteristics."""

    path: str
    name: str
    battery_percentage: int | None
    battery_chars: list[BatteryCharInfo]


class BluezTransport(Protocol):
    """Minimal BlueZ D-Bus operations needed by the battery monitor."""

    async def get_managed_objects(self) -> dict[str, dict[str, dict[str, Any]]]: ...

    async def read_characteristic(self, path: str) -> bytes | None: ...

    async def read_descriptor(self, path: str) -> bytes | None: ...

    async def start_notify(self, path: str) -> bool: ...

    async def stop_notify(self, path: str) -> None: ...


def unwrap_variant(value: Any) -> Any:
    """Return the underlying Python value for a D-Bus Variant."""
    while isinstance(value, Variant):
        value = value.value
    return value


def unwrap_props(props: dict[str, Any]) -> dict[str, Any]:
    """Unwrap all Variant values in a D-Bus properties dictionary."""
    return {key: unwrap_variant(val) for key, val in props.items()}


def is_slicemk_name(name: str | None, alias: str | None) -> bool:
    """Return True when a BlueZ device Name or Alias identifies a SliceMK."""
    for candidate in (name, alias):
        if candidate and "slicemk" in candidate.lower():
            return True
    return False


def parse_battery_level(data: bytes | bytearray | list[int] | None) -> int | None:
    """Decode a single-byte GATT Battery Level percentage."""
    if not data:
        return None
    level = int(data[0])
    if 0 <= level <= 100:
        return level
    return None


def parse_user_description(data: bytes | bytearray | None) -> str | None:
    """Decode a GATT Characteristic User Description (0x2901) byte string."""
    if not data:
        return None
    text = bytes(data).decode("utf-8", errors="ignore").strip("\x00").strip()
    return text or None


def parse_presentation_description(data: bytes | bytearray | None) -> int | None:
    """Extract the 16-bit Bluetooth SIG description from a 0x2904 descriptor."""
    if not data or len(data) < 7:
        return None
    return int.from_bytes(bytes(data)[5:7], byteorder="little")


def find_connected_slicemk(
    objects: dict[str, dict[str, dict[str, Any]]],
) -> SliceMkDevice | None:
    """Find the active connected SliceMK device and its Battery Level entries."""
    candidates: list[SliceMkDevice] = []

    for path in sorted(objects):
        interfaces = objects[path]
        raw_device = interfaces.get(DEVICE_IFACE)
        if raw_device is None:
            continue
        device_props = unwrap_props(raw_device)
        name = device_props.get("Name")
        alias = device_props.get("Alias")
        if not is_slicemk_name(name, alias):
            continue
        if not device_props.get("Connected", False):
            continue
        if not device_props.get("ServicesResolved", False):
            continue

        battery_service_paths: set[str] = set()
        for obj_path, obj_ifaces in objects.items():
            raw_service = obj_ifaces.get(GATT_SERVICE_IFACE)
            if raw_service is None:
                continue
            service_props = unwrap_props(raw_service)
            if (
                service_props.get("Device") == path
                and str(service_props.get("UUID", "")).lower() == BATTERY_SERVICE_UUID
            ):
                battery_service_paths.add(obj_path)

        chars_by_path: dict[str, BatteryCharInfo] = {}
        for obj_path in sorted(objects):
            raw_char = objects[obj_path].get(GATT_CHAR_IFACE)
            if raw_char is None:
                continue
            char_props = unwrap_props(raw_char)
            if (
                char_props.get("Service") in battery_service_paths
                and str(char_props.get("UUID", "")).lower() == BATTERY_LEVEL_UUID
            ):
                raw_value = char_props.get("Value", b"")
                chars_by_path[obj_path] = BatteryCharInfo(
                    path=obj_path,
                    handle=int(char_props.get("Handle", 0)),
                    flags=tuple(char_props.get("Flags", ())),
                    cached_value=bytes(raw_value) if raw_value else b"",
                )

        for obj_path in sorted(objects):
            raw_desc = objects[obj_path].get(GATT_DESC_IFACE)
            if raw_desc is None:
                continue
            desc_props = unwrap_props(raw_desc)
            char_info = chars_by_path.get(str(desc_props.get("Characteristic", "")))
            if char_info is None:
                continue
            desc_uuid = str(desc_props.get("UUID", "")).lower()
            desc_val = desc_props.get("Value", b"")
            desc_bytes = bytes(desc_val) if desc_val else b""
            if desc_uuid == USER_DESC_UUID:
                char_info.user_desc_path = obj_path
                char_info.user_desc_value = desc_bytes
            elif desc_uuid == PRESENTATION_FORMAT_UUID:
                char_info.pres_format_path = obj_path
                char_info.pres_format_value = desc_bytes

        battery_pct: int | None = None
        raw_battery = interfaces.get(BATTERY_IFACE)
        if raw_battery is not None:
            pct = unwrap_props(raw_battery).get("Percentage")
            if isinstance(pct, int) and 0 <= pct <= 100:
                battery_pct = pct

        display_name = str(name or alias or "SliceMK")
        battery_chars = sorted(
            chars_by_path.values(),
            key=lambda item: (item.handle, item.path),
        )
        candidates.append(
            SliceMkDevice(
                path=path,
                name=display_name,
                battery_percentage=battery_pct,
                battery_chars=battery_chars,
            )
        )

    if not candidates:
        return None
    # Prefer a candidate whose GATT Battery Services are populated.
    candidates.sort(key=lambda dev: (len(dev.battery_chars) == 0, dev.path))
    return candidates[0]


def classify_halves(
    chars: list[BatteryCharInfo],
) -> tuple[str | None, str | None, bool]:
    """Map Battery Level characteristics to (left_path, right_path, left_is_central).

    SliceMK ErgoDox firmware exposes two configurations:
    - Dongleless left-central: central (no User Description, Presentation
      Format 0x0106 Main) is Left; "Peripheral 0" (0x0108 Auxiliary) is Right.
    - Dongle central: "Peripheral 0" is Left; "Peripheral 1" is Right.
    """
    if not chars:
        return (None, None, False)

    ordered = sorted(chars, key=lambda item: (item.handle, item.path))
    descriptions = {
        item.path: (parse_user_description(item.user_desc_value) or "").lower()
        for item in ordered
    }
    presentations = {
        item.path: parse_presentation_description(item.pres_format_value)
        for item in ordered
    }

    explicit_left = next(
        (item.path for item in ordered if "left" in descriptions[item.path]),
        None,
    )
    explicit_right = next(
        (item.path for item in ordered if "right" in descriptions[item.path]),
        None,
    )
    if explicit_left or explicit_right:
        return (explicit_left, explicit_right, False)

    peripheral_0 = next(
        (item.path for item in ordered if descriptions[item.path] == "peripheral 0"),
        None,
    )
    peripheral_1 = next(
        (item.path for item in ordered if descriptions[item.path] == "peripheral 1"),
        None,
    )
    if peripheral_0 and peripheral_1:
        return (peripheral_0, peripheral_1, False)

    if peripheral_0:
        left_candidate = next(
            (
                item.path
                for item in ordered
                if item.path != peripheral_0
                and presentations[item.path] == PRESENTATION_MAIN
            ),
            None,
        ) or next(
            (item.path for item in ordered if item.path != peripheral_0),
            None,
        )
        return (left_candidate, peripheral_0, left_candidate is not None)

    main_char = next(
        (
            item.path
            for item in ordered
            if presentations[item.path] == PRESENTATION_MAIN
        ),
        None,
    )
    aux_char = next(
        (
            item.path
            for item in ordered
            if presentations[item.path] == PRESENTATION_AUXILIARY
        ),
        None,
    )
    if main_char and aux_char and main_char != aux_char:
        return (main_char, aux_char, True)

    if len(ordered) >= 2:
        return (ordered[0].path, ordered[1].path, True)
    return (ordered[0].path, None, True)


def format_waybar_payload(
    device_name: str | None,
    left: int | None,
    right: int | None,
) -> dict[str, Any]:
    """Build the JSON object consumed by Waybar's custom module."""
    if device_name is None:
        return {"text": ""}

    left_str = f"{left}%" if left is not None else "--"
    right_str = f"{right}%" if right is not None else "--"
    text = f"L {left_str} R {right_str} {KEYBOARD_ICON}"
    tooltip = f"{device_name}\nLeft: {left_str}\nRight: {right_str}"

    known = [level for level in (left, right) if level is not None]
    if not known:
        return {"text": text, "tooltip": tooltip, "class": "normal"}

    lowest = min(known)
    if lowest <= CRITICAL_THRESHOLD:
        css_class = "critical"
    elif lowest <= WARNING_THRESHOLD:
        css_class = "warning"
    else:
        css_class = "normal"

    return {
        "text": text,
        "tooltip": tooltip,
        "class": css_class,
        "percentage": lowest,
    }


class DbusFastTransport:
    """BlueZ system-bus transport backed by dbus-fast."""

    def __init__(self, bus: MessageBus) -> None:
        self._bus = bus

    async def get_managed_objects(self) -> dict[str, dict[str, dict[str, Any]]]:
        reply = await self._bus.call(
            Message(
                destination=BLUEZ_SERVICE,
                path="/",
                interface=OBJECT_MANAGER_IFACE,
                member="GetManagedObjects",
            )
        )
        if reply.message_type == MessageType.ERROR:
            raise RuntimeError(f"GetManagedObjects failed: {reply.error_name}")
        return reply.body[0]

    async def read_characteristic(self, path: str) -> bytes | None:
        reply = await self._bus.call(
            Message(
                destination=BLUEZ_SERVICE,
                path=path,
                interface=GATT_CHAR_IFACE,
                member="ReadValue",
                signature="a{sv}",
                body=[{}],
            )
        )
        if reply.message_type == MessageType.ERROR or not reply.body:
            return None
        return bytes(reply.body[0])

    async def read_descriptor(self, path: str) -> bytes | None:
        reply = await self._bus.call(
            Message(
                destination=BLUEZ_SERVICE,
                path=path,
                interface=GATT_DESC_IFACE,
                member="ReadValue",
                signature="a{sv}",
                body=[{}],
            )
        )
        if reply.message_type == MessageType.ERROR or not reply.body:
            return None
        return bytes(reply.body[0])

    async def start_notify(self, path: str) -> bool:
        reply = await self._bus.call(
            Message(
                destination=BLUEZ_SERVICE,
                path=path,
                interface=GATT_CHAR_IFACE,
                member="StartNotify",
            )
        )
        return reply.message_type != MessageType.ERROR

    async def stop_notify(self, path: str) -> None:
        with contextlib.suppress(Exception):
            await self._bus.call(
                Message(
                    destination=BLUEZ_SERVICE,
                    path=path,
                    interface=GATT_CHAR_IFACE,
                    member="StopNotify",
                )
            )


class SliceMkBatteryMonitor:
    """Track SliceMK GATT Battery Services and emit Waybar JSON updates."""

    def __init__(
        self,
        transport: BluezTransport,
        stream: TextIO,
        *,
        subscribe: bool = True,
    ) -> None:
        self._transport = transport
        self._stream = stream
        self._subscribe = subscribe

        self.active_device_path: str | None = None
        self.active_device_name: str | None = None
        self.left_char_path: str | None = None
        self.right_char_path: str | None = None
        self.left_is_central: bool = False
        self.left_level: int | None = None
        self.right_level: int | None = None
        self._notifying_paths: set[str] = set()
        self._last_line: str | None = None
        self._sync_lock = asyncio.Lock()

    def _emit(self) -> None:
        payload = format_waybar_payload(
            self.active_device_name,
            self.left_level,
            self.right_level,
        )
        line = json.dumps(payload, ensure_ascii=False)
        if line == self._last_line:
            return
        self._last_line = line
        self._stream.write(f"{line}\n")
        self._stream.flush()

    def _reset_state(self) -> list[str]:
        old_notifying = list(self._notifying_paths)
        self._notifying_paths.clear()
        self.active_device_path = None
        self.active_device_name = None
        self.left_char_path = None
        self.right_char_path = None
        self.left_is_central = False
        self.left_level = None
        self.right_level = None
        self._emit()
        return old_notifying

    async def _clear_active(self, *, stop_remote: bool = True) -> None:
        old_notifying = self._reset_state()
        if stop_remote:
            for path in old_notifying:
                await self._transport.stop_notify(path)

    async def _ensure_descriptors(self, chars: list[BatteryCharInfo]) -> None:
        for char in chars:
            if char.user_desc_path and not char.user_desc_value:
                data = await self._transport.read_descriptor(char.user_desc_path)
                if data:
                    char.user_desc_value = data
            if char.pres_format_path and not char.pres_format_value:
                data = await self._transport.read_descriptor(char.pres_format_path)
                if data:
                    char.pres_format_value = data

    async def _read_level(
        self,
        char_path: str | None,
        chars_by_path: dict[str, BatteryCharInfo],
        fallback: int | None,
    ) -> int | None:
        if char_path is None:
            return fallback
        data = await self._transport.read_characteristic(char_path)
        level = parse_battery_level(data)
        if level is not None:
            return level
        char = chars_by_path.get(char_path)
        if char is not None:
            cached = parse_battery_level(char.cached_value)
            if cached is not None:
                return cached
        return fallback

    async def sync(self) -> None:
        """Reconcile tracked state against BlueZ and emit any change."""
        async with self._sync_lock:
            try:
                objects = await self._transport.get_managed_objects()
            except Exception:
                await self._clear_active(stop_remote=False)
                return

            device = find_connected_slicemk(objects)
            if device is None:
                await self._clear_active(stop_remote=False)
                return

            await self._ensure_descriptors(device.battery_chars)
            left_path, right_path, left_is_central = classify_halves(
                device.battery_chars
            )

            if left_path is None and right_path is None:
                if device.battery_percentage is None:
                    await self._clear_active(stop_remote=False)
                    return

            chars_by_path = {item.path: item for item in device.battery_chars}
            target_paths = {p for p in (left_path, right_path) if p is not None}

            stale_notifying = self._notifying_paths - target_paths
            for path in list(stale_notifying):
                self._notifying_paths.discard(path)
                await self._transport.stop_notify(path)

            left_fallback = device.battery_percentage if left_is_central else None
            if left_path is None and right_path is None:
                left_fallback = device.battery_percentage

            # Read both halves before updating tracked fields so the
            # PropertiesChanged signal BlueZ emits during ReadValue cannot
            # flush a partial "L 45% R --" line before the right read returns.
            left_level = await self._read_level(left_path, chars_by_path, left_fallback)
            right_level = await self._read_level(right_path, chars_by_path, None)

            self.active_device_path = device.path
            self.active_device_name = device.name
            self.left_char_path = left_path
            self.right_char_path = right_path
            self.left_is_central = left_is_central
            self.left_level = left_level
            self.right_level = right_level
            self._emit()

            if self._subscribe:
                for path in sorted(target_paths):
                    if path in self._notifying_paths:
                        continue
                    char = chars_by_path.get(path)
                    if char is None or "notify" not in char.flags:
                        continue
                    if await self._transport.start_notify(path):
                        self._notifying_paths.add(path)

    async def refresh_levels(self) -> None:
        """Read current battery values for the active keyboard, if connected."""
        async with self._sync_lock:
            if self.active_device_path is None:
                return
            changed = False
            if self.left_char_path is not None:
                level = parse_battery_level(
                    await self._transport.read_characteristic(self.left_char_path)
                )
                if level is not None and level != self.left_level:
                    self.left_level = level
                    changed = True
            if self.right_char_path is not None:
                level = parse_battery_level(
                    await self._transport.read_characteristic(self.right_char_path)
                )
                if level is not None and level != self.right_level:
                    self.right_level = level
                    changed = True
            if changed:
                self._emit()

    async def shutdown(self) -> None:
        """Stop active GATT notifications cleanly on exit."""
        for path in list(self._notifying_paths):
            self._notifying_paths.discard(path)
            with contextlib.suppress(asyncio.TimeoutError, Exception):
                await asyncio.wait_for(self._transport.stop_notify(path), timeout=1.0)

    def handle_properties_changed(
        self,
        path: str,
        interface: str,
        changed: dict[str, Any],
    ) -> bool:
        """Apply a PropertiesChanged signal. Return True when a full sync is needed."""
        props = unwrap_props(changed)
        if interface == GATT_CHAR_IFACE and "Value" in props:
            level = parse_battery_level(props["Value"])
            if path == self.left_char_path:
                if level is not None:
                    self.left_level = level
                    self._emit()
                return False
            if path == self.right_char_path:
                if level is not None:
                    self.right_level = level
                    self._emit()
                return False
            return False

        if interface == BATTERY_IFACE:
            if (
                path == self.active_device_path
                and self.left_is_central
                and "Percentage" in props
            ):
                pct = props["Percentage"]
                if isinstance(pct, int) and 0 <= pct <= 100:
                    self.left_level = pct
                    self._emit()
            return False

        if interface == DEVICE_IFACE:
            if path == self.active_device_path and (
                props.get("Connected") is False
                or props.get("ServicesResolved") is False
            ):
                self._reset_state()
                return True
            if any(
                key in props
                for key in ("Connected", "ServicesResolved", "Name", "Alias")
            ):
                return True

        return False

    def handle_interfaces_added(
        self,
        path: str,
        interfaces: dict[str, dict[str, Any]],
    ) -> bool:
        """Return True when an InterfacesAdded signal warrants a resync."""
        raw_device = interfaces.get(DEVICE_IFACE)
        if raw_device is not None:
            props = unwrap_props(raw_device)
            if is_slicemk_name(props.get("Name"), props.get("Alias")):
                return True
        if self.active_device_path and (
            path == self.active_device_path
            or path.startswith(f"{self.active_device_path}/")
        ):
            return True
        if GATT_SERVICE_IFACE in interfaces or GATT_CHAR_IFACE in interfaces:
            return True
        return False

    def handle_interfaces_removed(
        self,
        path: str,
        interfaces: list[str],
    ) -> bool:
        """Handle InterfacesRemoved; immediately hide if the active device vanished."""
        if self.active_device_path is None:
            return False
        if path == self.active_device_path and DEVICE_IFACE in interfaces:
            self._reset_state()
            return True
        if (
            path == self.active_device_path
            or path.startswith(f"{self.active_device_path}/")
            or self.active_device_path.startswith(f"{path}/")
        ):
            return True
        return False

    def handle_name_owner_changed(
        self,
        name: str,
        new_owner: str,
    ) -> bool:
        """Handle bluetoothd stopping or starting on the system bus."""
        if name != BLUEZ_SERVICE:
            return False
        if not new_owner:
            self._reset_state()
            return False
        return True


async def _add_match(bus: MessageBus, rule: str) -> None:
    reply = await bus.call(
        Message(
            destination=DBUS_SERVICE,
            path=DBUS_PATH,
            interface=DBUS_IFACE,
            member="AddMatch",
            signature="s",
            body=[rule],
        )
    )
    if reply.message_type == MessageType.ERROR:
        raise RuntimeError(f"AddMatch failed for {rule!r}: {reply.error_name}")


async def run_monitor(*, once: bool, refresh_interval: float) -> int:
    """Connect to the system D-Bus and stream SliceMK battery state."""
    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    transport = DbusFastTransport(bus)
    monitor = SliceMkBatteryMonitor(transport, sys.stdout, subscribe=not once)

    if once:
        try:
            await monitor.sync()
        finally:
            bus.disconnect()
        return 0

    stop_event = asyncio.Event()
    sync_needed = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop_event.set)

    pending_sync: asyncio.TimerHandle | None = None

    def schedule_sync() -> None:
        nonlocal pending_sync
        if stop_event.is_set():
            return
        if pending_sync is not None:
            pending_sync.cancel()
        pending_sync = loop.call_later(SYNC_DEBOUNCE_SECONDS, sync_needed.set)

    async def sync_worker() -> None:
        while not stop_event.is_set():
            await sync_needed.wait()
            sync_needed.clear()
            if stop_event.is_set():
                return
            await monitor.sync()

    async def watch_disconnect() -> None:
        with contextlib.suppress(Exception):
            await bus.wait_for_disconnect()
        stop_event.set()

    def on_message(msg: Message) -> None:
        if msg.message_type != MessageType.SIGNAL:
            return
        needs_sync = False
        if msg.interface == PROPERTIES_IFACE and msg.member == "PropertiesChanged":
            if len(msg.body) >= 2 and msg.path:
                needs_sync = monitor.handle_properties_changed(
                    msg.path,
                    str(msg.body[0]),
                    msg.body[1],
                )
        elif msg.interface == OBJECT_MANAGER_IFACE and msg.member == "InterfacesAdded":
            if len(msg.body) >= 2:
                needs_sync = monitor.handle_interfaces_added(
                    str(msg.body[0]),
                    msg.body[1],
                )
        elif (
            msg.interface == OBJECT_MANAGER_IFACE and msg.member == "InterfacesRemoved"
        ):
            if len(msg.body) >= 2:
                needs_sync = monitor.handle_interfaces_removed(
                    str(msg.body[0]),
                    list(msg.body[1]),
                )
        elif msg.interface == DBUS_IFACE and msg.member == "NameOwnerChanged":
            if len(msg.body) >= 3:
                needs_sync = monitor.handle_name_owner_changed(
                    str(msg.body[0]),
                    str(msg.body[2]),
                )
        if needs_sync:
            schedule_sync()

    bus.add_message_handler(on_message)
    await _add_match(
        bus,
        f"type='signal',sender='{BLUEZ_SERVICE}',interface='{OBJECT_MANAGER_IFACE}'",
    )
    await _add_match(
        bus,
        f"type='signal',sender='{BLUEZ_SERVICE}',interface='{PROPERTIES_IFACE}',member='PropertiesChanged'",
    )
    await _add_match(
        bus,
        f"type='signal',sender='{DBUS_SERVICE}',interface='{DBUS_IFACE}',member='NameOwnerChanged',arg0='{BLUEZ_SERVICE}'",
    )

    await monitor.sync()
    worker_task = loop.create_task(sync_worker())
    disconnect_task = loop.create_task(watch_disconnect())

    try:
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=refresh_interval)
            except asyncio.TimeoutError:
                await monitor.refresh_levels()
    finally:
        if pending_sync is not None:
            pending_sync.cancel()
        for task in (worker_task, disconnect_task):
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        await monitor.shutdown()
        bus.disconnect()

    return 0


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Watch SliceMK split battery levels on BlueZ for Waybar."
    )
    parser.add_argument(
        "--once",
        action="store_true",
        help="Read the current SliceMK battery state once, print JSON, and exit.",
    )
    parser.add_argument(
        "--refresh-interval",
        type=float,
        default=DEFAULT_REFRESH_INTERVAL,
        help="Fallback poll interval in seconds while connected (default: 60).",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Entry point."""
    args = parse_args(argv)
    try:
        return asyncio.run(
            run_monitor(once=args.once, refresh_interval=args.refresh_interval)
        )
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
