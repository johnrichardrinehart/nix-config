"""Unit tests for the adaptive battery profiler daemon and physical model."""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import tempfile
import time
import unittest
from unittest import mock

import battery_profiler as mod


def make_sample(
    *,
    ts: float = 1_797_000_000.0,
    boot_id: str = "boot-1",
    battery_id: str = "NVT-Framewo-0196",
    status: str = "Discharging",
    energy_wh: float = 20.0,
    full_wh: float = 38.0,
    voltage_v: float = 14.5,
    voltage_design_v: float = 15.4,
    current_a: float | None = None,
    power_w: float = 25.0,
    raw_pct: float | None = None,
    cpu_util: float | None = 30.0,
    load_1m: float | None = 1.5,
    mains_online: bool = False,
    psys_power_w: float | None = None,
) -> mod.RawBatterySample:
    if current_a is None:
        current_a = power_w / voltage_v if voltage_v > 0 else 0.0
    if raw_pct is None:
        raw_pct = max(0.0, min(100.0, 100.0 * energy_wh / full_wh))
    return mod.RawBatterySample(
        ts=ts,
        boot_id=boot_id,
        battery_id=battery_id,
        device_name="BAT1",
        manufacturer="NVT",
        model_name="Framewo",
        serial_number="0196",
        status=status,
        capacity_level="Normal",
        energy_wh=energy_wh,
        full_wh=full_wh,
        design_wh=55.0,
        voltage_v=voltage_v,
        voltage_design_v=voltage_design_v,
        current_a=current_a,
        power_w=power_w,
        raw_pct=raw_pct,
        cycle_count=1225,
        cpu_util=cpu_util,
        load_1m=load_1m,
        temp_c=32.0,
        mains_online=mains_online,
        psys_power_w=psys_power_w,
    )


class BatteryProfilerModelTest(unittest.TestCase):
    def test_cell_count_detection(self) -> None:
        self.assertEqual(mod.infer_cell_count(15.4), 4)
        self.assertEqual(mod.infer_cell_count(11.55), 3)
        self.assertEqual(mod.infer_cell_count(7.7), 2)
        self.assertEqual(mod.infer_cell_count(None, 17.3), 4)

    def test_learns_r_int_and_ocv_and_maps_sag_to_zero_at_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                true_r = 0.60
                # Populate synthetic 4S worn pack discharge history across SoC and load.
                ocv_table = {
                    0.25: 14.90,
                    0.45: 15.20,
                    0.65: 15.70,
                    0.85: 16.40,
                }
                idx = 0
                for q, ocv in ocv_table.items():
                    for cur_i in (0.6, 1.2, 2.0, 2.8, 3.5):
                        for rep in range(3):
                            v = ocv - true_r * cur_i
                            p = v * cur_i
                            store.insert_sample(
                                make_sample(
                                    ts=now - 3600 + idx * 10,
                                    energy_wh=q * 38.0,
                                    full_wh=38.0,
                                    voltage_v=v,
                                    current_a=cur_i,
                                    power_w=p,
                                    cpu_util=min(100.0, cur_i * 25.0),
                                )
                            )
                            idx += 1

                probe = make_sample(
                    ts=now, energy_wh=11.4, full_wh=38.0, voltage_v=11.98, power_w=43.7
                )
                model = mod.fit_battery_model(store, probe, now=now)
                self.assertEqual(model.cell_count, 4)
                self.assertAlmostEqual(model.r_int_ohm, true_r, delta=0.05)
                self.assertEqual(model.confidence, "high")
                self.assertIsNotNone(model.load_power_cpu_slope_w)
                assert model.load_power_cpu_slope_w is not None
                self.assertGreater(model.load_power_cpu_slope_w, 20.0)

                ev = mod.BatteryStateEvaluator()
                # At 11.98 V under 43.7 W (below 12.0 V cutoff), effective % must be 0%.
                state_cut = ev.evaluate(probe, model)
                self.assertEqual(state_cut["effective_percent_int"], 0)
                self.assertEqual(state_cut["time_to_empty_s"], 0.0)

                # At 12.25 V under 42 W, effective % should be low (< 10%, well below hibernateLevel=10).
                ev2 = mod.BatteryStateEvaluator()
                state_low = ev2.evaluate(
                    make_sample(
                        ts=now,
                        energy_wh=12.4,
                        full_wh=38.0,
                        voltage_v=12.25,
                        power_w=42.0,
                    ),
                    model,
                )
                self.assertGreater(state_low["effective_percent"], 0.0)
                self.assertLess(state_low["effective_percent"], 10.0)

                # Under light idle load (8 W, 14.9 V), same 32% raw has ample headroom (> 20%).
                ev3 = mod.BatteryStateEvaluator()
                state_idle = ev3.evaluate(
                    make_sample(
                        ts=now,
                        energy_wh=12.4,
                        full_wh=38.0,
                        voltage_v=14.9,
                        power_w=8.0,
                    ),
                    model,
                )
                self.assertGreater(state_idle["effective_percent"], 20.0)
            finally:
                store.close()

    def test_100_percent_when_charging_current_terminates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                # Record a prior charge termination at 26.9 Wh (even if sysfs later says 35 Wh).
                store.insert_event(
                    ts=now - 1000,
                    boot_id="boot-1",
                    battery_id="NVT-Framewo-0196",
                    kind="charge_complete",
                    energy_wh=26.9,
                    full_wh=26.9,
                    voltage_v=17.38,
                    current_a=0.12,
                    power_w=2.1,
                )
                # Still delivering 0.19 A (3.3 W) at 98% raw: must NOT snap to 100% yet.
                still_charging = make_sample(
                    ts=now,
                    status="Charging",
                    energy_wh=26.47,
                    full_wh=26.92,
                    voltage_v=17.38,
                    current_a=0.19,
                    power_w=3.3,
                )
                model = mod.fit_battery_model(store, still_charging, now=now)
                ev = mod.BatteryStateEvaluator()
                st_mid = ev.evaluate(still_charging, model)
                self.assertLess(st_mid["effective_percent_int"], 100)
                self.assertGreater(st_mid["time_to_full_s"] or 0.0, 0.0)

                # Once charging current drops to <= 0.05 A, effective % snaps to 100%.
                done = make_sample(
                    ts=now + 60,
                    status="Charging",
                    energy_wh=26.9,
                    full_wh=35.0,
                    voltage_v=17.38,
                    current_a=0.04,
                    power_w=0.7,
                )
                state = ev.evaluate(done, model)
                self.assertEqual(state["effective_percent_int"], 100)
                self.assertEqual(state["time_to_full_s"], 0.0)
            finally:
                store.close()

    def test_framework_ac_online_100pct_discharging_quirk_normalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ps = pathlib.Path(tmp)
            ac = ps / "ACAD"
            ac.mkdir()
            (ac / "type").write_text("Mains\n", encoding="utf-8")
            (ac / "online").write_text("1\n", encoding="utf-8")
            bat = ps / "BAT1"
            bat.mkdir()
            for k, v in {
                "type": "Battery",
                "present": "1",
                "status": "Discharging",
                "voltage_min_design": "15400000",
                "voltage_now": "17385000",
                "charge_full": "1748000",
                "charge_now": "1748000",
                "current_now": "155000",
                "capacity": "100",
            }.items():
                (bat / k).write_text(f"{v}\n", encoding="utf-8")

            s_trickle = mod.read_raw_sample(bat, now=1000.0, boot_id="b1")
            assert s_trickle is not None
            self.assertEqual(s_trickle.status, "Charging")

            (bat / "current_now").write_text("20000\n", encoding="utf-8")
            s_done = mod.read_raw_sample(bat, now=1060.0, boot_id="b1")
            assert s_done is not None
            self.assertEqual(s_done.status, "Full")
            self.assertTrue(s_done.mains_online)

    def test_mains_online_published_during_hybrid_discharge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ps = pathlib.Path(tmp) / "ps"
            ps.mkdir()
            ac = ps / "ACAD"
            ac.mkdir()
            (ac / "type").write_text("Mains\n", encoding="utf-8")
            (ac / "online").write_text("1\n", encoding="utf-8")
            bat = ps / "BAT1"
            bat.mkdir()
            for k, v in {
                "type": "Battery",
                "present": "1",
                "status": "Discharging",
                "voltage_min_design": "15400000",
                "voltage_now": "15180000",
                "charge_full": "2371000",
                "charge_now": "1048000",
                "current_now": "253000",
                "capacity": "44",
            }.items():
                (bat / k).write_text(f"{v}\n", encoding="utf-8")

            sample = mod.read_raw_sample(bat, now=1000.0, boot_id="b1")
            assert sample is not None
            self.assertEqual(sample.status, "Discharging")
            self.assertTrue(sample.mains_online)

            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                model = mod.fit_battery_model(store, sample, now=1000.0)
                ev = mod.BatteryStateEvaluator()
                state = ev.evaluate(sample, model)
                self.assertEqual(state["status"], "Discharging")
                self.assertTrue(state["mains_online"])
                self.assertIsNotNone(state["time_to_empty_s"])
            finally:
                store.close()

            (ac / "online").write_text("0\n", encoding="utf-8")
            unplugged = mod.read_raw_sample(bat, now=1010.0, boot_id="b1")
            assert unplugged is not None
            self.assertFalse(unplugged.mains_online)

    def test_unclean_cutoff_detection_lifts_v_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                store.set_meta("last_boot_id:NVT-Framewo-0196", "boot-old")
                store.insert_sample(
                    make_sample(
                        ts=now - 600,
                        boot_id="boot-old",
                        status="Discharging",
                        energy_wh=10.5,
                        full_wh=38.0,
                        voltage_v=12.18,
                        power_w=42.0,
                    )
                )
                detected = store.detect_previous_boot_cutoff(
                    "NVT-Framewo-0196", "boot-new"
                )
                self.assertTrue(detected)

                model = mod.fit_battery_model(
                    store, make_sample(ts=now, boot_id="boot-new"), now=now
                )
                self.assertEqual(model.cutoff_events, 1)
                self.assertGreater(model.v_cutoff_v, 12.18)
            finally:
                store.close()

    def test_cc_cv_charging_eta_counts_down_during_taper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                # Populate realistic exponential CV taper from 50% -> 98% over ~90 minutes.
                full_wh = 26.9
                for step in range(48):
                    q = 0.50 + step * 0.01
                    rem = max(0.02, 1.0 - q)
                    # Exponentially tapering charging power proportional to remaining Wh
                    p_w = max(2.5, rem * 48.0)
                    v_v = 17.20 + 0.18 * (q - 0.50) / 0.50
                    i_a = p_w / v_v
                    for rep in range(2):
                        store.insert_sample(
                            make_sample(
                                ts=now - 7200 + step * 90 + rep * 10,
                                status="Charging",
                                energy_wh=q * full_wh,
                                full_wh=full_wh,
                                voltage_v=v_v,
                                current_a=i_a,
                                power_w=p_w,
                            )
                        )

                probe = make_sample(
                    ts=now,
                    status="Charging",
                    energy_wh=0.55 * full_wh,
                    full_wh=full_wh,
                    voltage_v=17.25,
                    power_w=21.6,
                )
                model = mod.fit_battery_model(store, probe, now=now)
                eta_55 = mod.estimate_charging_eta_seconds(
                    energy_wh=0.55 * full_wh,
                    full_wh=full_wh,
                    power_w=21.6,
                    current_a=21.6 / 17.25,
                    voltage_v=17.25,
                    model=model,
                )
                eta_75 = mod.estimate_charging_eta_seconds(
                    energy_wh=0.75 * full_wh,
                    full_wh=full_wh,
                    power_w=12.0,
                    current_a=12.0 / 17.30,
                    voltage_v=17.30,
                    model=model,
                )
                assert eta_55 is not None and eta_75 is not None
                # Naive linear would say ~33m at BOTH 55% and 75%; CC-CV must be much longer at 55% and decrease substantially by 75%.
                self.assertGreater(eta_55 / 60.0, 45.0)
                self.assertLess(eta_75, eta_55 - 900.0)
                # Transient re-plug power inrush during CV taper must not slash ETA.
                eta_75_inrush = mod.estimate_charging_eta_seconds(
                    energy_wh=0.75 * full_wh,
                    full_wh=full_wh,
                    power_w=19.0,
                    current_a=19.0 / 17.30,
                    voltage_v=17.30,
                    model=model,
                )
                assert eta_75_inrush is not None
                self.assertAlmostEqual(eta_75_inrush, eta_75, delta=30.0)
                # Above cutoff knee (12.95 V > 12.60 V) at 44% raw under load ramp,
                # mid-plateau voltage must not cause a false <=10% dip.
                ev_mid = mod.BatteryStateEvaluator()
                s_mid = ev_mid.evaluate(
                    make_sample(
                        ts=now,
                        status="Discharging",
                        energy_wh=0.44 * 38.0,
                        full_wh=38.0,
                        voltage_v=12.95,
                        current_a=3.2,
                        power_w=41.5,
                    ),
                    model,
                )
                self.assertGreater(s_mid["effective_percent"], 20.0)
            finally:
                store.close()

    def test_upower_bootstrap_and_daemon_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ps_root = root / "power_supply"
            bat = ps_root / "BAT1"
            bat.mkdir(parents=True)
            for k, v in {
                "type": "Battery",
                "present": "1",
                "manufacturer": "NVT",
                "model_name": "Framewo",
                "serial_number": "0196",
                "status": "Charging",
                "voltage_min_design": "15400000",
                "voltage_now": "17300000",
                "charge_full": "1748000",
                "charge_full_design": "3572000",
                "charge_now": "1000000",
                "current_now": "1200000",
                "capacity": "57",
            }.items():
                (bat / k).write_text(f"{v}\n", encoding="utf-8")

            upower = root / "upower"
            upower.mkdir()
            ts_base = int(1_797_080_000)
            c_lines, r_lines, v_lines = [], [], []
            for i in range(30):
                t = ts_base + i * 30
                c_lines.append(f"{t}\t{60 - i}\tdischarging\n")
                r_lines.append(f"{t}\t{15.0 + (i % 5) * 6.0:.2f}\tdischarging\n")
                v_lines.append(f"{t}\t{15.5 - (i % 5) * 0.25:.3f}\tdischarging\n")
            (upower / "history-charge-Framewo-55-0196.dat").write_text("".join(c_lines))
            (upower / "history-rate-Framewo-55-0196.dat").write_text("".join(r_lines))
            (upower / "history-voltage-Framewo-55-0196.dat").write_text(
                "".join(v_lines)
            )

            state_dir = root / "state"
            runtime_dir = root / "runtime"
            rc = mod.main(
                [
                    "daemon",
                    "--once",
                    "--state-dir",
                    str(state_dir),
                    "--runtime-dir",
                    str(runtime_dir),
                    "--power-supply-root",
                    str(ps_root),
                    "--upower-dir",
                    str(upower),
                ]
            )
            self.assertEqual(rc, 0)
            out = json.loads((runtime_dir / "state.json").read_text(encoding="utf-8"))
            self.assertEqual(out["status"], "Charging")
            self.assertGreaterEqual(out["model"]["sample_count"], 30)
            self.assertGreater(out["effective_percent"], 0.0)

    def test_monotonic_unplug_and_load_burst_no_rebound(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                for q, ocv in (
                    (0.25, 14.90),
                    (0.45, 15.20),
                    (0.65, 15.70),
                    (0.85, 16.40),
                ):
                    for cur_i in (0.6, 1.5, 2.5, 3.5):
                        for rep in range(3):
                            v = ocv - 0.60 * cur_i
                            store.insert_sample(
                                make_sample(
                                    ts=now - 3600 + rep * 10,
                                    energy_wh=q * 26.9,
                                    full_wh=26.9,
                                    voltage_v=v,
                                    current_a=cur_i,
                                    power_w=v * cur_i,
                                )
                            )
                model = mod.fit_battery_model(
                    store, make_sample(ts=now, energy_wh=23.9, full_wh=26.9), now=now
                )
                ev = mod.BatteryStateEvaluator()
                # Charging just before unplug
                s_chg = ev.evaluate(
                    make_sample(
                        ts=now,
                        status="Charging",
                        energy_wh=23.95,
                        full_wh=26.92,
                        voltage_v=17.36,
                        current_a=0.45,
                        power_w=7.8,
                    ),
                    model,
                )
                # Unplug at idle: must never jump up above charging percentage.
                s_unplug = ev.evaluate(
                    make_sample(
                        ts=now + 5,
                        status="Discharging",
                        energy_wh=23.95,
                        full_wh=26.92,
                        voltage_v=16.44,
                        current_a=0.75,
                        power_w=12.3,
                    ),
                    model,
                )
                self.assertLessEqual(
                    s_unplug["effective_percent"], s_chg["effective_percent"]
                )

                # 12s CPU burst with lagged current & instant V drop, then 10s idle rebound:
                # must stay strictly non-increasing and never drop ~10% and bounce back.
                prev = s_unplug["effective_percent"]
                for k in range(1, 13):
                    cur_i = 0.75 + (1.37 - 0.75) * (k / 12.0)
                    e_wh = 23.95 - (35.0 * k / 3600.0)
                    cur = ev.evaluate(
                        make_sample(
                            ts=now + 5 + k,
                            status="Discharging",
                            energy_wh=e_wh,
                            full_wh=26.92,
                            voltage_v=15.29,
                            current_a=cur_i,
                            power_w=15.29 * cur_i,
                        ),
                        model,
                    )["effective_percent"]
                    self.assertLessEqual(cur, prev)
                    prev = cur
                after_load = prev
                # No fake ~10% drop on a 12s burst at 89% SoC.
                self.assertGreater(after_load, s_unplug["effective_percent"] - 2.0)

                for k in range(1, 11):
                    cur_i = 1.37 - (1.37 - 0.75) * (k / 10.0)
                    e_wh = 23.95 - (35.0 * 12 / 3600.0) - (12.0 * k / 3600.0)
                    cur = ev.evaluate(
                        make_sample(
                            ts=now + 17 + k,
                            status="Discharging",
                            energy_wh=e_wh,
                            full_wh=26.92,
                            voltage_v=16.35,
                            current_a=cur_i,
                            power_w=16.35 * cur_i,
                        ),
                        model,
                    )["effective_percent"]
                    self.assertLessEqual(cur, prev)
                    prev = cur

                # Plugging back in must never drop percentage.
                s_plug = ev.evaluate(
                    make_sample(
                        ts=now + 30,
                        status="Charging",
                        energy_wh=23.75,
                        full_wh=26.92,
                        voltage_v=17.34,
                        current_a=0.50,
                        power_w=8.7,
                    ),
                    model,
                )
                self.assertGreaterEqual(s_plug["effective_percent"], prev)
            finally:
                store.close()

    def test_fast_gauge_loss_limits_eta_without_changing_charge_or_power(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            self.addCleanup(store.close)
            model = mod.fit_battery_model(store, make_sample())

            # The pack supplies 36 W but reports 1.8 gauge Wh lost per electrical Wh.
            def discharge(ev):
                for t in range(0, 121, 2):
                    sample = make_sample(
                        ts=1000 + t,
                        energy_wh=14.3 - 0.018 * t,
                        power_w=36.0,
                        voltage_v=13.2,
                    )
                    state = ev.evaluate(sample, model)
                return sample, state

            ev = mod.BatteryStateEvaluator()
            sample, state = discharge(ev)
            cold = mod.BatteryStateEvaluator().evaluate(sample, model)
            self.assertEqual(state["effective_percent"], cold["effective_percent"])
            self.assertEqual(state["eta_power_w"], 36.0)
            self.assertAlmostEqual(
                state["time_to_empty_s"], state["usable_energy_wh"] / 0.018, delta=1
            )
            self.assertLess(state["time_to_empty_s"], cold["time_to_empty_s"] * 0.6)

            for t in range(2, 125, 2):
                normal = ev.evaluate(
                    make_sample(
                        ts=1120 + t,
                        energy_wh=12.14 - 0.01 * t,
                        power_w=36.0,
                        voltage_v=13.2,
                    ),
                    model,
                )
            self.assertAlmostEqual(
                normal["time_to_empty_s"], normal["usable_energy_wh"] * 100, delta=1
            )

            # Old drain must not follow the battery across sleep, AC, or a gauge reset.
            for change in (
                {"ts": 1300},
                {"mains_online": True},
                {"full_wh": 32.0},
                {"energy_wh": 10.0},
            ):
                with self.subTest(change=change):
                    ev = mod.BatteryStateEvaluator()
                    discharge(ev)
                    inputs = dict(ts=1122, energy_wh=12.1, power_w=36.0, voltage_v=13.2)
                    after = ev.evaluate(make_sample(**(inputs | change)), model)
                    self.assertAlmostEqual(
                        after["time_to_empty_s"],
                        after["usable_energy_wh"] * 100,
                        delta=1,
                    )

    def test_learned_discharge_wh_scale_and_180s_eta_smoothing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                # Simulate a fuel gauge whose energy_wh decrements at 0.75x of
                # real electrical power P (e.g., 30 W real draw -> 22.5 W gauge dE/dt).
                e = 26.92
                for step in range(90):
                    ts = now - (90 - step) * 30.0
                    store.insert_sample(
                        make_sample(
                            ts=ts,
                            status="Discharging",
                            energy_wh=e,
                            full_wh=26.92,
                            voltage_v=14.8 + 0.01 * (90 - step),
                            current_a=2.0,
                            power_w=30.0,
                        )
                    )
                    e -= 22.5 * (30.0 / 3600.0)

                probe = make_sample(
                    ts=now,
                    status="Discharging",
                    energy_wh=20.0,
                    full_wh=26.92,
                    voltage_v=15.0,
                    current_a=2.0,
                    power_w=30.0,
                )
                model = mod.fit_battery_model(store, probe, now=now)
                self.assertEqual(len(model.discharge_wh_scale_bins), 10)
                # High-SoC bins observed ~30 / 22.5 = 1.33x real Wh per gauge Wh.
                self.assertGreater(model.discharge_wh_scale_bins[7][1], 1.15)

                ev = mod.BatteryStateEvaluator()
                s1 = ev.evaluate(probe, model)
                naive_eta_s = (s1["usable_energy_wh"] / 30.0) * 3600.0
                # Scale-calibrated ETA must exceed uncalibrated gauge-Wh ETA.
                self.assertGreater(s1["time_to_empty_s"], naive_eta_s * 1.10)

                # A brief 10s dip from 30 W to 15 W must not jump ETA wildly (180s EWMA).
                s2 = ev.evaluate(
                    make_sample(
                        ts=now + 10.0,
                        status="Discharging",
                        energy_wh=19.95,
                        full_wh=26.92,
                        voltage_v=15.3,
                        current_a=1.0,
                        power_w=15.0,
                    ),
                    model,
                )
                self.assertLess(s2["time_to_empty_s"], s1["time_to_empty_s"] * 1.08)
            finally:
                store.close()

    def test_learned_charge_wh_scale_and_usbpd_ramp_damping(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                # Simulate charging where real electrical input is 1.35x gauge dE
                # (e.g., 40 W real input -> 29.6 W gauge dE/dt across 25%..75%,
                # then CV taper 20 W -> 5 W across 75%..98%).
                e = 6.7
                for step in range(100):
                    ts = now - (100 - step) * 30.0
                    q = e / 26.92
                    pw = (
                        40.0 if q < 0.70 else max(4.5, 40.0 * (1.0 - (q - 0.70) / 0.32))
                    )
                    v = 17.0 if q < 0.70 else 17.38
                    store.insert_sample(
                        make_sample(
                            ts=ts,
                            status="Charging",
                            energy_wh=e,
                            full_wh=26.92,
                            voltage_v=v,
                            current_a=pw / v,
                            power_w=pw,
                        )
                    )
                    e = min(26.5, e + (pw / 1.35) * (30.0 / 3600.0))

                probe = make_sample(
                    ts=now,
                    status="Charging",
                    energy_wh=13.5,
                    full_wh=26.92,
                    voltage_v=17.0,
                    current_a=40.0 / 17.0,
                    power_w=40.0,
                )
                model = mod.fit_battery_model(store, probe, now=now)
                self.assertEqual(len(model.charge_wh_scale_bins), 10)
                self.assertGreater(model.charge_wh_scale_bins[4][1], 1.22)

                eta_steady = mod.estimate_charging_eta_seconds(
                    energy_wh=13.5,
                    full_wh=26.92,
                    power_w=40.0,
                    current_a=40.0 / 17.0,
                    voltage_v=17.0,
                    model=model,
                    v_nom=15.4,
                    charge_elapsed_s=120.0,
                )
                assert eta_steady is not None
                # Initial USB-PD negotiation (15 W at t=5 s) must not inflate ETA.
                eta_ramp = mod.estimate_charging_eta_seconds(
                    energy_wh=13.5,
                    full_wh=26.92,
                    power_w=15.0,
                    current_a=15.0 / 16.5,
                    voltage_v=16.5,
                    model=model,
                    v_nom=15.4,
                    charge_elapsed_s=5.0,
                )
                assert eta_ramp is not None
                self.assertAlmostEqual(eta_ramp, eta_steady, delta=60.0)

                # Sustained 15 W weak charger at t=90 s MUST scale up ETA.
                eta_weak = mod.estimate_charging_eta_seconds(
                    energy_wh=13.5,
                    full_wh=26.92,
                    power_w=15.0,
                    current_a=15.0 / 16.5,
                    voltage_v=16.5,
                    model=model,
                    v_nom=15.4,
                    charge_elapsed_s=90.0,
                )
                assert eta_weak is not None
                self.assertGreater(eta_weak, eta_steady * 1.15)
            finally:
                store.close()

    def test_cv_trickle_tail_at_full_wh_never_returns_zero_eta_at_99_pct(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_086_000.0
                probe = make_sample(
                    ts=now,
                    status="Charging",
                    energy_wh=26.92,
                    full_wh=26.92,
                    voltage_v=17.38,
                    current_a=0.15,
                    power_w=2.6,
                )
                model = mod.fit_battery_model(store, probe, now=now)
                ev = mod.BatteryStateEvaluator()
                state = ev.evaluate(probe, model)
                self.assertEqual(state["effective_percent_int"], 99)
                assert state["time_to_full_s"] is not None
                # Must not report 0m while still held at 99% with 0.15 A flowing.
                self.assertGreaterEqual(state["time_to_full_s"], 60.0)
            finally:
                store.close()

    def test_charging_continuity_across_heavy_load_plugin_and_hibernate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_110_580.0
                # Build a realistic degraded 4S pack (26.92 Wh, R_int ~0.70 ohm)
                # matching the heavy-load hibernate-then-plug-in scenario.
                model = mod.LearnedBatteryModel(
                    battery_id="NVT-Framewo-0196",
                    cell_count=4,
                    v_cutoff_v=12.0,
                    r_int_ohm=0.6991,
                    ocv_curve=[
                        [0.0, 12.0],
                        [0.25, 15.05],
                        [0.35, 15.22],
                        [0.55, 15.57],
                        [0.75, 16.07],
                        [0.95, 16.88],
                        [1.0, 16.93],
                    ],
                    typical_power_w=28.92,
                    v_chg_max_v=17.38,
                    v_ocv_full_v=16.93,
                    i_term_a=0.15,
                    effective_full_wh=None,
                    load_power_intercept_w=12.0,
                    load_power_cpu_slope_w=18.9,
                    charge_power_bins=[],
                    discharge_wh_scale_bins=[],
                    charge_wh_scale_bins=[],
                    hibernate_duration_s=72.0,
                    hibernate_energy_wh=0.14,
                    sample_count=4000,
                    discharge_sample_count=2000,
                    charge_sample_count=2000,
                    cutoff_events=0,
                    charge_complete_events=0,
                    confidence="high",
                )
                ev = mod.BatteryStateEvaluator()
                # Sustained heavy load (35.7 W, 2.78 A) depresses effective_percent to ~9.5%.
                s_heavy = make_sample(
                    ts=now,
                    status="Discharging",
                    energy_wh=6.453,
                    full_wh=26.919,
                    voltage_v=12.80,
                    current_a=2.783,
                    power_w=35.7,
                )
                st_heavy = ev.evaluate(s_heavy, model)
                self.assertLess(st_heavy["effective_percent"], 10.0)

                # 1) Live plug-in at the exact same energy_wh must not jump.
                s_plug = make_sample(
                    ts=now + 2.0,
                    status="Charging",
                    energy_wh=6.453,
                    full_wh=26.919,
                    voltage_v=16.92,
                    current_a=2.46,
                    power_w=41.6,
                )
                st_plug = ev.evaluate(s_plug, model)
                self.assertAlmostEqual(
                    st_plug["effective_percent"],
                    st_heavy["effective_percent"],
                    delta=0.05,
                )
                self.assertIsNotNone(st_plug["charge_anchor_energy_wh"])

                # 2) Across a >90 s hibernate gap with +0.68 Wh gained, wake smoothly
                # (~12.5%) rather than jumping to the unanchored ~17.2% baseline.
                ev_hib = mod.BatteryStateEvaluator()
                st_pre = ev_hib.evaluate(s_heavy, model)
                s_wake = make_sample(
                    ts=now + 100.0,
                    status="Charging",
                    energy_wh=7.038,
                    full_wh=26.919,
                    voltage_v=16.92,
                    current_a=2.46,
                    power_w=41.6,
                )
                st_wake = ev_hib.evaluate(s_wake, model)
                self.assertGreater(
                    st_wake["effective_percent"], st_pre["effective_percent"]
                )
                self.assertLess(st_wake["effective_percent"], 13.5)

                # 3) Converges cleanly to 100% on charge completion and clears anchor.
                s_full = make_sample(
                    ts=now + 3600.0,
                    status="Full",
                    energy_wh=26.919,
                    full_wh=26.919,
                    voltage_v=17.38,
                    current_a=0.02,
                    power_w=0.3,
                )
                st_full = ev_hib.evaluate(s_full, model)
                self.assertEqual(st_full["effective_percent"], 100.0)
                self.assertIsNone(st_full["charge_anchor_energy_wh"])
            finally:
                store.close()

    def test_inspect_systemd_sleep_outcome_distinguishes_abort_and_suspend(
        self,
    ) -> None:
        failed_hib = (
            "Id=systemd-hibernate.service\n"
            "Result=exit-code\n"
            "ExecMainStatus=1\n"
            "ExecMainExitTimestampMonotonic=172086500000\n\n"
            "Id=systemd-suspend.service\n"
            "Result=success\n"
            "ExecMainStatus=0\n"
            "ExecMainExitTimestampMonotonic=0\n"
        )
        with mock.patch.object(
            mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout=failed_hib, stderr=""
            ),
        ):
            self.assertEqual(
                mod.inspect_systemd_sleep_outcome(172080.0),
                ("hibernate_abort", "systemd-hibernate.service"),
            )

        ok_suspend = (
            "Id=systemd-hibernate.service\n"
            "Result=exit-code\n"
            "ExecMainStatus=1\n"
            "ExecMainExitTimestampMonotonic=100000000000\n\n"
            "Id=systemd-suspend.service\n"
            "Result=success\n"
            "ExecMainStatus=0\n"
            "ExecMainExitTimestampMonotonic=172100000000\n"
        )
        with mock.patch.object(
            mod.subprocess,
            "run",
            return_value=subprocess.CompletedProcess(
                [], 0, stdout=ok_suspend, stderr=""
            ),
        ):
            self.assertEqual(
                mod.inspect_systemd_sleep_outcome(172095.0),
                ("suspend_complete", "systemd-suspend.service"),
            )

    def test_aborted_hibernate_does_not_mask_cutoff_or_poison_duration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_571_200.0
                store.set_meta("last_boot_id:NVT-Framewo-0196", "boot-old")
                # Real prior hibernates (~30-45 s, ~0.6-0.9 Wh)
                for idx, (dur, wh) in enumerate(
                    [(30.0, 0.6), (42.0, 0.9), (36.0, 0.7)]
                ):
                    store.insert_event(
                        ts=now - 7200 + idx * 100,
                        boot_id="boot-old",
                        battery_id="NVT-Framewo-0196",
                        kind="hibernate_complete",
                        energy_wh=wh,
                        full_wh=40.0,
                        voltage_v=14.5,
                        duration_s=dur,
                    )
                # Aborted hibernates + legacy sub-10s bogus complete right before crash
                store.insert_event(
                    ts=now - 50,
                    boot_id="boot-old",
                    battery_id="NVT-Framewo-0196",
                    kind="hibernate_complete",
                    energy_wh=0.05,
                    full_wh=40.0,
                    voltage_v=13.4,
                    duration_s=8.9,
                )
                store.insert_event(
                    ts=now - 45,
                    boot_id="boot-old",
                    battery_id="NVT-Framewo-0196",
                    kind="hibernate_abort",
                    energy_wh=0.05,
                    full_wh=40.0,
                    voltage_v=13.4,
                    duration_s=9.0,
                )
                # Last periodic sample at T-18s
                store.insert_sample(
                    make_sample(
                        ts=now - 18,
                        boot_id="boot-old",
                        status="Discharging",
                        energy_wh=4.56,
                        full_wh=40.0,
                        voltage_v=12.104,
                        current_a=2.85,
                        power_w=34.4,
                    )
                )
                # Final hibernate_start at T-10s that died mid-write (newer than hibernate_complete)
                store.insert_event(
                    ts=now - 10,
                    boot_id="boot-old",
                    battery_id="NVT-Framewo-0196",
                    kind="hibernate_start",
                    energy_wh=4.48,
                    full_wh=40.0,
                    voltage_v=12.059,
                    current_a=2.89,
                    power_w=34.8,
                    meta={"monotonic_s": 172132.3, "status": "Discharging"},
                )

                detected = store.detect_previous_boot_cutoff(
                    "NVT-Framewo-0196", "boot-new"
                )
                self.assertTrue(detected)

                cutoffs = store.fetch_events("NVT-Framewo-0196", kind="unclean_cutoff")
                self.assertEqual(len(cutoffs), 1)
                self.assertAlmostEqual(float(cutoffs[0]["voltage_v"]), 12.059, places=3)
                self.assertAlmostEqual(float(cutoffs[0]["energy_wh"]), 4.48, places=2)
                self.assertTrue(json.loads(cutoffs[0]["meta_json"])["during_hibernate"])

                model = mod.fit_battery_model(
                    store, make_sample(ts=now, boot_id="boot-new"), now=now
                )
                self.assertEqual(model.cutoff_events, 1)
                self.assertGreater(model.v_cutoff_v, 12.06)
                self.assertGreaterEqual(model.hibernate_duration_s, 36.0)
            finally:
                store.close()

    def test_hibernate_start_while_charging_not_flagged_as_discharging_cutoff(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_571_200.0
                store.set_meta("last_boot_id:NVT-Framewo-0196", "boot-old")
                store.insert_sample(
                    make_sample(
                        ts=now - 20,
                        boot_id="boot-old",
                        status="Discharging",
                        energy_wh=20.0,
                        full_wh=40.0,
                        voltage_v=15.0,
                        power_w=15.0,
                    )
                )
                store.insert_event(
                    ts=now - 5,
                    boot_id="boot-old",
                    battery_id="NVT-Framewo-0196",
                    kind="hibernate_start",
                    energy_wh=20.0,
                    full_wh=40.0,
                    voltage_v=17.0,
                    current_a=2.0,
                    power_w=34.0,
                    meta={"monotonic_s": 1000.0, "status": "Charging"},
                )
                self.assertFalse(
                    store.detect_previous_boot_cutoff("NVT-Framewo-0196", "boot-new")
                )
            finally:
                store.close()

    def test_hibernate_reserve_reduces_low_soc_idle_headroom_for_high_rint_pack(
        self,
    ) -> None:
        model = mod.LearnedBatteryModel(
            battery_id="NVT-Framewo-0196",
            cell_count=4,
            v_cutoff_v=12.18,
            r_int_ohm=0.735,
            ocv_curve=[
                [0.0, 12.18],
                [0.15, 14.69],
                [0.25, 14.85],
                [0.55, 15.56],
                [0.85, 16.40],
                [1.0, 16.87],
            ],
            typical_power_w=18.0,
            v_chg_max_v=17.39,
            v_ocv_full_v=16.87,
            i_term_a=0.05,
            effective_full_wh=40.0,
            load_power_intercept_w=12.8,
            load_power_cpu_slope_w=18.0,
            charge_power_bins=[],
            discharge_wh_scale_bins=[],
            charge_wh_scale_bins=[],
            hibernate_duration_s=45.0,
            hibernate_energy_wh=0.80,
            sample_count=5000,
            discharge_sample_count=2500,
            charge_sample_count=2500,
            cutoff_events=1,
            charge_complete_events=5,
            confidence="high",
        )
        # Reproduces Dec 13 lid-close scenario: 18% raw (7.39 Wh) at light 16 W idle.
        # Cutoff must reserve both hibernate sag current and hibernate write energy.
        ev = mod.BatteryStateEvaluator()
        st = ev.evaluate(
            make_sample(
                ts=1_797_571_200.0,
                status="Discharging",
                energy_wh=7.39,
                full_wh=40.0,
                voltage_v=14.03,
                current_a=1.14,
                power_w=16.0,
            ),
            model,
        )
        self.assertGreater(st["cutoff_energy_wh"], 4.0)
        self.assertLess(st["effective_percent"], 10.0)

    def test_learns_soc_dependent_r_int_curve_separating_ocv_slope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_600_000.0
                full_wh = 40.0

                def true_ocv(q: float) -> float:
                    return 12.0 + 4.8 * q

                def true_r(q: float) -> float:
                    if q < 0.25:
                        return 1.10
                    if q < 0.75:
                        return 0.55
                    return 0.85

                ts = now - 3600.0
                # Populate low, mid, and high SoC bins with varied current and q.
                for b_start in (0.10, 0.40, 0.50, 0.80, 0.90):
                    for step in range(24):
                        q = b_start + 0.004 * (step % 20) + 0.005
                        current = 0.6 + 0.4 * (step % 5)
                        voltage = true_ocv(q) - current * true_r(q)
                        ts += 10.0
                        store.insert_sample(
                            make_sample(
                                ts=ts,
                                status="Discharging",
                                energy_wh=q * full_wh,
                                full_wh=full_wh,
                                voltage_v=voltage,
                                current_a=current,
                                power_w=voltage * current,
                            )
                        )

                latest = make_sample(
                    ts=now,
                    status="Discharging",
                    energy_wh=20.0,
                    full_wh=full_wh,
                    voltage_v=14.0,
                    current_a=1.0,
                    power_w=14.0,
                )
                model = mod.fit_battery_model(store, latest, now=now)
                self.assertGreaterEqual(len(model.r_int_bins), 5)
                r_low = mod._r_int_at(model.r_int_bins, 0.15, model.r_int_ohm)
                r_mid = mod._r_int_at(model.r_int_bins, 0.55, model.r_int_ohm)
                r_high = mod._r_int_at(model.r_int_bins, 0.95, model.r_int_ohm)
                self.assertAlmostEqual(r_low, 1.10, delta=0.08)
                self.assertAlmostEqual(r_mid, 0.55, delta=0.05)
                self.assertAlmostEqual(r_high, 0.85, delta=0.06)
                self.assertGreater(r_low, r_mid + 0.35)
            finally:
                store.close()

    def test_soc_dependent_r_int_raises_low_soc_cutoff_and_tracks_current_rint(
        self,
    ) -> None:
        base_kwargs = dict(
            battery_id="NVT-Framewo-0196",
            cell_count=4,
            v_cutoff_v=12.0,
            r_int_ohm=0.70,
            ocv_curve=[
                [0.0, 12.0],
                [0.15, 14.7],
                [0.55, 15.5],
                [0.95, 16.8],
                [1.0, 16.9],
            ],
            typical_power_w=18.0,
            v_chg_max_v=17.4,
            v_ocv_full_v=16.9,
            i_term_a=0.05,
            effective_full_wh=40.0,
            load_power_intercept_w=12.8,
            load_power_cpu_slope_w=12.8,
            charge_power_bins=[],
            discharge_wh_scale_bins=[],
            charge_wh_scale_bins=[],
            hibernate_duration_s=30.0,
            hibernate_energy_wh=0.60,
            sample_count=5000,
            discharge_sample_count=2500,
            charge_sample_count=2500,
            cutoff_events=1,
            charge_complete_events=5,
            confidence="high",
        )
        flat_model = mod.LearnedBatteryModel(**base_kwargs)
        soc_model = mod.LearnedBatteryModel(
            **base_kwargs,
            r_int_bins=[[0.15, 1.05], [0.55, 0.65], [0.95, 0.85]],
        )

        # Cutoff SoC must be monotonically non-decreasing in current.
        q_prev = 0.0
        for amps in (0.5, 1.0, 1.5, 2.0, 3.0):
            q_now = mod._find_voltage_cutoff_soc(
                soc_model.ocv_curve,
                soc_model.r_int_bins,
                soc_model.r_int_ohm,
                soc_model.v_cutoff_v,
                amps,
            )
            self.assertGreaterEqual(q_now, q_prev)
            q_prev = q_now

        sample_low = make_sample(
            ts=1_797_600_000.0,
            status="Discharging",
            energy_wh=6.0,
            full_wh=40.0,
            voltage_v=13.5,
            current_a=1.2,
            power_w=16.2,
        )
        st_flat = mod.BatteryStateEvaluator().evaluate(sample_low, flat_model)
        st_soc = mod.BatteryStateEvaluator().evaluate(sample_low, soc_model)
        self.assertGreater(
            st_soc["cutoff_energy_wh"], st_flat["cutoff_energy_wh"] + 0.5
        )
        self.assertAlmostEqual(st_soc["r_int_current_ohm"], 1.05, places=3)

        sample_mid = make_sample(
            ts=1_797_600_010.0,
            status="Discharging",
            energy_wh=22.0,
            full_wh=40.0,
            voltage_v=14.8,
            current_a=1.1,
            power_w=16.3,
        )
        st_mid = mod.BatteryStateEvaluator().evaluate(sample_mid, soc_model)
        self.assertAlmostEqual(st_mid["r_int_current_ohm"], 0.65, places=3)

    def test_kernel_hibernate_record_accounts_for_charging_and_hybrid_discharge(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "state"
            ps_root = root / "power_supply"
            bat = ps_root / "BAT1"
            ac = ps_root / "ACAD"
            bat.mkdir(parents=True)
            ac.mkdir(parents=True)
            he_path = root / "last_record"

            def write_sysfs(
                *,
                status: str,
                ac_online: int,
                charge_uah: int,
                voltage_uv: int = 15_400_000,
                current_ua: int = 1_000_000,
            ) -> None:
                (bat / "type").write_text("Battery\n")
                (bat / "present").write_text("1\n")
                (bat / "manufacturer").write_text("NVT\n")
                (bat / "model_name").write_text("Framewo\n")
                (bat / "serial_number").write_text("0196\n")
                (bat / "status").write_text(f"{status}\n")
                (bat / "capacity_level").write_text("Normal\n")
                (bat / "charge_now").write_text(f"{charge_uah}\n")
                (bat / "charge_full").write_text("2500000\n")
                (bat / "voltage_min_design").write_text("15400000\n")
                (bat / "voltage_now").write_text(f"{voltage_uv}\n")
                (bat / "current_now").write_text(f"{current_ua}\n")
                (ac / "type").write_text("Mains\n")
                (ac / "online").write_text(f"{ac_online}\n")

            store = mod.BatteryHistoryStore(state_dir / "history.db")
            store.set_meta("psys_power_scale:NVT-Framewo-0196", "1.2")
            store.close()

            # Case A: Hybrid discharge during hibernate (AC online, net negative
            # battery delta = 0.15 Wh, but psys raw = 0.50 Wh * 1.2 = 0.60 Wh).
            write_sysfs(status="Discharging", ac_online=1, charge_uah=1_000_000)
            mod.cmd_record_event(
                argparse.Namespace(
                    kind="hibernate-start",
                    state_dir=str(state_dir),
                    power_supply_root=str(ps_root),
                    battery="BAT1",
                    sleep_outcome="auto",
                    hibernate_energy_path=str(he_path),
                )
            )
            now_ns = int(time.time() * 1_000_000_000)
            he_path.write_text(
                "\n".join(
                    [
                        "source=efi",
                        "version=1",
                        "flags=0xff",
                        f"prepare_wall_ns={now_ns - 30_000_000_000}",
                        f"poweroff_wall_ns={now_ns - 1_500_000_000}",
                        "total_ms=28500",
                        "prealloc_ms=11200",
                        "write_ms=14200",
                        "psys_valid=1",
                        "psys_total_uj=1800000000",
                        "psys_write_uj=1000000000",
                        "pkg_valid=1",
                        "pkg_total_uj=700000000",
                        "pkg_write_uj=400000000",
                        "bat_valid=1",
                        "bat_start_uwh=15400000",
                        "bat_end_uwh=15250000",
                        "bat_delta_uwh=150000",
                        "bat_start_uv=14000000",
                        "bat_end_uv=13600000",
                        "bat_start_status=Discharging",
                        "bat_end_status=Discharging",
                        "ac_valid=1",
                        "ac_online_start=1",
                        "ac_online_end=1",
                    ]
                )
                + "\n"
            )
            # Machine charged to 100% while powered off before resume.
            write_sysfs(status="Full", ac_online=1, charge_uah=2_500_000)
            mod.cmd_record_event(
                argparse.Namespace(
                    kind="hibernate-resume",
                    state_dir=str(state_dir),
                    power_supply_root=str(ps_root),
                    battery="BAT1",
                    sleep_outcome="complete",
                    hibernate_energy_path=str(he_path),
                )
            )

            # Case B: Unplugged during hibernate (bat_delta = 0.58 Wh, psys = 0.504 Wh),
            # then plugged in overnight before resuming at 100% (raw_resume_delta < 0).
            write_sysfs(status="Discharging", ac_online=0, charge_uah=800_000)
            mod.cmd_record_event(
                argparse.Namespace(
                    kind="hibernate-start",
                    state_dir=str(state_dir),
                    power_supply_root=str(ps_root),
                    battery="BAT1",
                    sleep_outcome="auto",
                    hibernate_energy_path=str(he_path),
                )
            )
            now_ns2 = int(time.time() * 1_000_000_000)
            he_path.write_text(
                "\n".join(
                    [
                        "source=efi",
                        "version=1",
                        "flags=0xc7",
                        f"prepare_wall_ns={now_ns2 - 25_000_000_000}",
                        f"poweroff_wall_ns={now_ns2 - 1_000_000_000}",
                        "total_ms=24000",
                        "prealloc_ms=10000",
                        "write_ms=12000",
                        "psys_valid=1",
                        "psys_total_uj=1512000000",
                        "psys_write_uj=900000000",
                        "pkg_valid=1",
                        "pkg_total_uj=600000000",
                        "pkg_write_uj=350000000",
                        "bat_valid=1",
                        "bat_start_uwh=12320000",
                        "bat_end_uwh=11740000",
                        "bat_delta_uwh=580000",
                        "bat_start_uv=13800000",
                        "bat_end_uv=12900000",
                        "bat_start_status=Discharging",
                        "bat_end_status=Discharging",
                        "ac_valid=1",
                        "ac_online_start=0",
                        "ac_online_end=0",
                    ]
                )
                + "\n"
            )
            write_sysfs(status="Charging", ac_online=1, charge_uah=2_400_000)
            mod.cmd_record_event(
                argparse.Namespace(
                    kind="hibernate-resume",
                    state_dir=str(state_dir),
                    power_supply_root=str(ps_root),
                    battery="BAT1",
                    sleep_outcome="complete",
                    hibernate_energy_path=str(he_path),
                )
            )

            store = mod.BatteryHistoryStore(state_dir / "history.db")
            try:
                evs = store.fetch_events("NVT-Framewo-0196", kind="hibernate_complete")
                self.assertEqual(len(evs), 2)
                m0 = json.loads(evs[0]["meta_json"])
                self.assertAlmostEqual(evs[0]["energy_wh"], 0.60, places=3)
                self.assertAlmostEqual(evs[0]["duration_s"], 28.5, places=2)
                self.assertEqual(m0["energy_source"], "kernel_psys_ac")
                self.assertAlmostEqual(m0["ac_added_wh"], 0.45, places=3)
                self.assertEqual(m0["kernel_write_ms"], 14200)

                m1 = json.loads(evs[1]["meta_json"])
                self.assertAlmostEqual(evs[1]["energy_wh"], 0.58, places=3)
                self.assertAlmostEqual(evs[1]["duration_s"], 24.0, places=2)
                self.assertEqual(m1["energy_source"], "kernel_battery_and_psys")
                self.assertAlmostEqual(m1["ac_added_wh"], 0.0, places=3)
            finally:
                store.close()

    def test_psys_calibration_and_hybrid_ac_power(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = mod.BatteryHistoryStore(pathlib.Path(tmp) / "history.db")
            try:
                now = 1_797_700_000.0
                for idx in range(12):
                    store.insert_sample(
                        make_sample(
                            ts=now - (12 - idx) * 20.0,
                            status="Discharging",
                            mains_online=False,
                            energy_wh=25.0 - idx * 0.05,
                            full_wh=40.0,
                            voltage_v=14.8,
                            current_a=1.2,
                            power_w=18.0,
                            psys_power_w=15.0,
                        )
                    )
                latest = make_sample(
                    ts=now,
                    status="Charging",
                    mains_online=True,
                    energy_wh=24.0,
                    full_wh=40.0,
                    voltage_v=16.5,
                    current_a=1.5,
                    power_w=25.0,
                    psys_power_w=10.0,
                )
                model = mod.fit_battery_model(store, latest, now=now)
                self.assertAlmostEqual(model.psys_power_scale or 0.0, 1.2, places=3)

                ev = mod.BatteryStateEvaluator()
                st_chg = ev.evaluate(latest, model)
                self.assertAlmostEqual(st_chg["system_power_w"], 12.0, places=2)
                self.assertAlmostEqual(st_chg["ac_power_w"], 37.0, places=2)

                hybrid = make_sample(
                    ts=now + 5.0,
                    status="Discharging",
                    mains_online=True,
                    energy_wh=23.9,
                    full_wh=40.0,
                    voltage_v=14.4,
                    current_a=0.55,
                    power_w=8.0,
                    psys_power_w=25.0,
                )
                st_hyb = ev.evaluate(hybrid, model)
                self.assertAlmostEqual(st_hyb["system_power_w"], 30.0, places=2)
                self.assertAlmostEqual(st_hyb["ac_power_w"], 22.0, places=2)
            finally:
                store.close()

    def test_fallback_excludes_ac_and_suspend_then_hibernate_deltas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            state_dir = root / "state"
            ps_root = root / "power_supply"
            bat = ps_root / "BAT1"
            ac = ps_root / "ACAD"
            bat.mkdir(parents=True)
            ac.mkdir(parents=True)
            missing_he = root / "missing_last_record"

            def write_sysfs(status: str, ac_online: int, charge_uah: int) -> None:
                (bat / "type").write_text("Battery\n")
                (bat / "present").write_text("1\n")
                (bat / "manufacturer").write_text("NVT\n")
                (bat / "model_name").write_text("Framewo\n")
                (bat / "serial_number").write_text("0196\n")
                (bat / "status").write_text(f"{status}\n")
                (bat / "capacity_level").write_text("Normal\n")
                (bat / "charge_now").write_text(f"{charge_uah}\n")
                (bat / "charge_full").write_text("2500000\n")
                (bat / "voltage_min_design").write_text("15400000\n")
                (bat / "voltage_now").write_text("15400000\n")
                (bat / "current_now").write_text("1000000\n")
                (ac / "type").write_text("Mains\n")
                (ac / "online").write_text(f"{ac_online}\n")

            # AC online during hybrid discharge: positive delta must still be excluded
            # when the kernel hibernate_energy record is absent.
            write_sysfs("Discharging", 1, 1_500_000)
            mod.cmd_record_event(
                argparse.Namespace(
                    kind="hibernate-start",
                    state_dir=str(state_dir),
                    power_supply_root=str(ps_root),
                    battery="BAT1",
                    sleep_outcome="auto",
                    hibernate_energy_path=str(missing_he),
                )
            )
            write_sysfs("Discharging", 1, 1_490_000)
            mod.cmd_record_event(
                argparse.Namespace(
                    kind="hibernate-resume",
                    state_dir=str(state_dir),
                    power_supply_root=str(ps_root),
                    battery="BAT1",
                    sleep_outcome="complete",
                    hibernate_energy_path=str(missing_he),
                )
            )

            store = mod.BatteryHistoryStore(state_dir / "history.db")
            try:
                evs = store.fetch_events("NVT-Framewo-0196", kind="hibernate_complete")
                self.assertEqual(len(evs), 1)
                self.assertIsNone(evs[0]["energy_wh"])
                meta = json.loads(evs[0]["meta_json"])
                self.assertEqual(meta["energy_source"], "excluded_ac")
            finally:
                store.close()

    def test_high_rint_plateau_sag_does_not_cliff_into_voltage_knee(self) -> None:
        model = mod.LearnedBatteryModel(
            battery_id="NVT-Framewo-0196",
            cell_count=4,
            v_cutoff_v=12.933,
            r_int_ohm=0.7377,
            ocv_curve=[
                [0.0, 12.933],
                [0.15, 14.8322],
                [0.35, 15.0656],
                [0.45, 15.3148],
                [0.55, 15.4649],
                [0.65, 15.7401],
                [0.75, 16.1222],
                [0.85, 16.4335],
                [0.95, 16.8412],
                [1.0, 16.8912],
            ],
            r_int_bins=[
                [0.15, 0.8587],
                [0.25, 0.6798],
                [0.35, 0.7027],
                [0.45, 0.7314],
                [0.55, 0.7022],
                [0.65, 0.7242],
                [0.75, 0.7859],
                [0.85, 0.7712],
                [0.95, 0.8166],
            ],
            typical_power_w=16.89,
            v_chg_max_v=17.389,
            v_ocv_full_v=16.891,
            i_term_a=0.05,
            effective_full_wh=36.483,
            load_power_intercept_w=12.54,
            load_power_cpu_slope_w=23.99,
            charge_power_bins=[],
            discharge_wh_scale_bins=[],
            charge_wh_scale_bins=[],
            hibernate_duration_s=30.4,
            hibernate_energy_wh=0.54,
            psys_power_scale=1.0,
            sample_count=22141,
            discharge_sample_count=9489,
            charge_sample_count=11704,
            cutoff_events=2,
            charge_complete_events=22,
            confidence="high",
        )
        ev = mod.BatteryStateEvaluator()
        # Sustained 36.4 W load at 58.6% raw (21.38 Wh) sags terminal V to 13.401 V.
        st_sag = ev.evaluate(
            make_sample(
                ts=1_798_313_000.0,
                status="Discharging",
                energy_wh=21.38,
                full_wh=36.483,
                voltage_v=13.401,
                current_a=2.717,
                power_w=36.41,
                psys_power_w=39.97,
            ),
            model,
        )
        self.assertIsNone(st_sag["voltage_based_percent"])
        self.assertGreater(st_sag["effective_percent"], 40.0)

        # Sudden burst at 47.8% raw where SBS current lags (1.991 A) while psys
        # already reflects 35.54 W platform draw and terminal V drops to 13.448 V.
        ev_burst = mod.BatteryStateEvaluator()
        ev_burst.evaluate(
            make_sample(
                ts=1_798_306_514.0,
                status="Discharging",
                energy_wh=17.65,
                full_wh=36.483,
                voltage_v=14.698,
                current_a=1.244,
                power_w=18.28,
                psys_power_w=16.23,
            ),
            model,
        )
        st_burst = ev_burst.evaluate(
            make_sample(
                ts=1_798_306_530.0,
                status="Discharging",
                energy_wh=17.45,
                full_wh=36.483,
                voltage_v=13.448,
                current_a=1.991,
                power_w=26.77,
                psys_power_w=35.54,
            ),
            model,
        )
        self.assertIsNone(st_burst["voltage_based_percent"])
        self.assertGreater(st_burst["effective_percent"], 30.0)

        # Transient I2C register glitch (< 2.0 V/cell) must not latch 0%.
        st_glitch = ev.evaluate(
            make_sample(
                ts=1_798_313_002.0,
                status="Discharging",
                energy_wh=21.35,
                full_wh=36.483,
                voltage_v=5.911,
                current_a=2.70,
                power_w=36.0,
            ),
            model,
        )
        self.assertGreater(st_glitch["effective_percent"], 40.0)

        # Real terminal collapse to <= V_cut still snaps immediately to 0%.
        st_cut = mod.BatteryStateEvaluator().evaluate(
            make_sample(
                ts=1_798_313_600.0,
                status="Discharging",
                energy_wh=9.0,
                full_wh=36.483,
                voltage_v=12.90,
                current_a=2.70,
                power_w=34.8,
            ),
            model,
        )
        self.assertEqual(st_cut["effective_percent_int"], 0)

    def test_completed_kernel_hibernate_followed_by_cold_boot_is_not_unclean_cutoff(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            store = mod.BatteryHistoryStore(root / "history.db")
            he_path = root / "last_record"
            try:
                hib_ts = 1_797_906_730.35
                store.set_meta("last_boot_id:NVT-Framewo-0196", "boot-hib")
                store.insert_event(
                    ts=hib_ts,
                    boot_id="boot-hib",
                    battery_id="NVT-Framewo-0196",
                    kind="hibernate_start",
                    energy_wh=8.84,
                    full_wh=37.04,
                    voltage_v=12.813,
                    current_a=2.76,
                    power_w=35.36,
                    meta={"monotonic_s": 23729.37, "status": "Discharging"},
                )
                prep_ns = int((hib_ts + 0.8) * 1_000_000_000)
                poff_ns = int((hib_ts + 25.4) * 1_000_000_000)
                he_path.write_text(
                    "\n".join(
                        [
                            "source=efi",
                            "version=1",
                            f"prepare_wall_ns={prep_ns}",
                            f"poweroff_wall_ns={poff_ns}",
                            "total_ms=24600",
                            "prealloc_ms=5200",
                            "write_ms=16100",
                            "psys_valid=1",
                            "psys_total_uj=720000000",
                            "psys_write_uj=510000000",
                            "bat_valid=1",
                            "bat_start_uwh=8840000",
                            "bat_end_uwh=8620000",
                            "bat_delta_uwh=220000",
                            "bat_start_uv=12813000",
                            "bat_end_uv=12640000",
                            "ac_valid=1",
                            "ac_online_start=0",
                            "ac_online_end=0",
                        ]
                    )
                    + "\n"
                )
                detected = store.detect_previous_boot_cutoff(
                    "NVT-Framewo-0196",
                    "boot-cold-next",
                    hibernate_energy_path=he_path,
                )
                self.assertFalse(detected)
                self.assertEqual(
                    len(store.fetch_events("NVT-Framewo-0196", kind="unclean_cutoff")),
                    0,
                )
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
