// SPDX-License-Identifier: GPL-2.0
/*
 * hibernate_energy: measure battery and platform energy right before S4 power-off.
 *
 * Userspace freezes before memory preallocation and swsusp_write(), and does
 * not run again until after cold boot and image restore. Reading battery
 * energy only from userspace therefore misses pre-poweroff energy when the
 * machine charges while powered off, sits off for hours, or charges/hybrid-
 * discharges during the hibernation write itself.
 *
 * This module captures battery energy, AC online state, Intel RAPL psys/pkg
 * energy counters, and monotonic phase durations across:
 *   - PM_HIBERNATION_PREPARE (before userspace freeze and preallocation)
 *   - dev_pm_ops.freeze      (after preallocation, before atomic snapshot)
 *   - dev_pm_ops.thaw        (after atomic snapshot, before swsusp_write)
 *   - dev_pm_ops.poweroff / platform_driver.shutdown (after swsusp_write,
 *     before ACPI S4 power-off)
 *
 * The final 128-byte record is written to EFI NVRAM (never to a mounted
 * filesystem) and exposed fresh on resume through
 * /sys/devices/platform/hibernate_energy/last_record.
 */
#include <asm/msr.h>
#include <asm/msr-index.h>
#include <linux/bitops.h>
#include <linux/efi.h>
#include <linux/ktime.h>
#include <linux/math64.h>
#include <linux/module.h>
#include <linux/notifier.h>
#include <linux/platform_device.h>
#include <linux/pm.h>
#include <linux/power_supply.h>
#include <linux/spinlock.h>
#include <linux/suspend.h>
#include <linux/sysfs.h>

MODULE_IMPORT_NS("EFIVAR");

static char *battery_name = "BAT1";
module_param(battery_name, charp, 0644);
MODULE_PARM_DESC(battery_name,
		 "Power supply name for the system battery (default: BAT1)");

static char *ac_name = "ACAD";
module_param(ac_name, charp, 0644);
MODULE_PARM_DESC(ac_name,
		 "Power supply name for the mains adapter (default: ACAD)");

#define HE_MAGIC		0x48494245U /* "HIBE" */
#define HE_VERSION		1U

#define HE_FLAG_PSYS_VALID	BIT(0)
#define HE_FLAG_PKG_VALID	BIT(1)
#define HE_FLAG_BAT_VALID	BIT(2)
#define HE_FLAG_AC_START	BIT(3)
#define HE_FLAG_AC_END		BIT(4)
#define HE_FLAG_AC_VALID	BIT(5)
#define HE_FLAG_FREEZE_SEEN	BIT(6)
#define HE_FLAG_THAW_SEEN	BIT(7)

struct hibernate_energy_efi_rec {
	u32 magic;
	u32 version;
	u32 flags;
	u32 reserved;
	s64 prepare_wall_ns;
	s64 poweroff_wall_ns;
	u64 total_ms;
	u64 prealloc_ms;
	u64 write_ms;
	u64 psys_total_uj;
	u64 psys_write_uj;
	u64 pkg_total_uj;
	u64 pkg_write_uj;
	s64 bat_start_uwh;
	s64 bat_end_uwh;
	s64 bat_delta_uwh;
	s32 bat_start_uv;
	s32 bat_end_uv;
	s32 bat_start_status;
	s32 bat_end_status;
} __packed;

struct he_batt_snap {
	s64 energy_uwh;
	s32 voltage_uv;
	s32 status;
	s8 ac_online;
	bool bat_valid;
	bool ac_valid;
};

struct he_active_state {
	bool in_hibernate;
	bool freeze_seen;
	bool thaw_seen;
	s64 prepare_wall_ns;
	u64 prepare_boot_ns;
	u64 freeze_boot_ns;
	u64 thaw_boot_ns;
	u8 rapl_esu;
	bool psys_start_ok;
	bool pkg_start_ok;
	bool psys_thaw_ok;
	bool pkg_thaw_ok;
	u32 psys_start_raw;
	u32 pkg_start_raw;
	u32 psys_thaw_raw;
	u32 pkg_thaw_raw;
	struct he_batt_snap start_batt;
};

static DEFINE_SPINLOCK(he_lock);
static struct he_active_state he_state;
static struct hibernate_energy_efi_rec he_ram_rec;
static bool he_ram_rec_valid;
static struct platform_device *he_pdev;

static efi_char16_t he_var_name[] = {
	'H', 'i', 'b', 'e', 'r', 'n', 'a', 't', 'e',
	'E', 'n', 'e', 'r', 'g', 'y', 0
};

static efi_guid_t he_var_guid =
	EFI_GUID(0x6e3a7c12, 0x8d41, 0x4b9e,
		 0xa2, 0x5c, 0x71, 0x4f, 0x9b, 0x3e, 0x20, 0x11);

static const char *he_status_str(s32 status)
{
	switch (status) {
	case POWER_SUPPLY_STATUS_CHARGING:
		return "Charging";
	case POWER_SUPPLY_STATUS_DISCHARGING:
		return "Discharging";
	case POWER_SUPPLY_STATUS_NOT_CHARGING:
		return "Not charging";
	case POWER_SUPPLY_STATUS_FULL:
		return "Full";
	default:
		return "Unknown";
	}
}

static void he_read_rapl(u32 *psys_raw, bool *psys_ok,
			 u32 *pkg_raw, bool *pkg_ok, u8 *esu_out)
{
	u64 unit_val = 0, val = 0;
	u8 esu;

	*psys_ok = false;
	*pkg_ok = false;
	*psys_raw = 0;
	*pkg_raw = 0;
	*esu_out = 0;

	if (rdmsrq_safe(MSR_RAPL_POWER_UNIT, &unit_val))
		return;
	esu = (unit_val >> 8) & 0x1f;
	if (!esu || esu > 24)
		return;
	*esu_out = esu;

	if (!rdmsrq_safe(MSR_PLATFORM_ENERGY_STATUS, &val)) {
		*psys_raw = lower_32_bits(val);
		*psys_ok = true;
	}
	if (!rdmsrq_safe(MSR_PKG_ENERGY_STATUS, &val)) {
		*pkg_raw = lower_32_bits(val);
		*pkg_ok = true;
	}
}

static u64 he_rapl_delta_uj(u32 start, u32 end, u8 esu)
{
	u64 ticks = (u32)(end - start);

	return (ticks * 1000000ULL) >> esu;
}

static void he_read_battery(struct he_batt_snap *snap)
{
	struct power_supply *psy;
	union power_supply_propval val;

	memset(snap, 0, sizeof(*snap));
	snap->energy_uwh = -1;
	snap->voltage_uv = -1;
	snap->status = POWER_SUPPLY_STATUS_UNKNOWN;
	snap->ac_online = -1;

	psy = power_supply_get_by_name(battery_name);
	if (psy) {
		if (!power_supply_get_property(psy, POWER_SUPPLY_PROP_VOLTAGE_NOW, &val) &&
		    val.intval > 0)
			snap->voltage_uv = val.intval;

		if (!power_supply_get_property(psy, POWER_SUPPLY_PROP_STATUS, &val))
			snap->status = val.intval;

		if (!power_supply_get_property(psy, POWER_SUPPLY_PROP_ENERGY_NOW, &val) &&
		    val.intval >= 0) {
			snap->energy_uwh = val.intval;
			snap->bat_valid = true;
		} else if (!power_supply_get_property(psy, POWER_SUPPLY_PROP_CHARGE_NOW, &val) &&
			   val.intval >= 0) {
			u64 charge_uah = (u64)val.intval;
			s32 v_nom_uv = -1;

			if (!power_supply_get_property(psy, POWER_SUPPLY_PROP_VOLTAGE_MIN_DESIGN, &val) &&
			    val.intval > 0)
				v_nom_uv = val.intval;
			else if (snap->voltage_uv > 0)
				v_nom_uv = snap->voltage_uv;

			if (v_nom_uv > 0) {
				snap->energy_uwh = (s64)div_u64(charge_uah * (u64)v_nom_uv,
								1000000ULL);
				snap->bat_valid = true;
			}
		}
		power_supply_put(psy);
	}

	psy = power_supply_get_by_name(ac_name);
	if (psy) {
		if (!power_supply_get_property(psy, POWER_SUPPLY_PROP_ONLINE, &val)) {
			snap->ac_online = val.intval ? 1 : 0;
			snap->ac_valid = true;
		}
		power_supply_put(psy);
	}
}

static void he_capture_poweroff(const char *hook)
{
	struct he_active_state snap_state;
	struct he_batt_snap end_batt;
	struct hibernate_energy_efi_rec rec;
	unsigned long irqflags;
	s64 end_wall_ns;
	u64 end_boot_ns;
	u32 psys_end = 0, pkg_end = 0;
	bool psys_end_ok = false, pkg_end_ok = false;
	u8 esu_end = 0;

	spin_lock_irqsave(&he_lock, irqflags);
	if (!he_state.in_hibernate) {
		spin_unlock_irqrestore(&he_lock, irqflags);
		return;
	}
	he_state.in_hibernate = false;
	snap_state = he_state;
	spin_unlock_irqrestore(&he_lock, irqflags);

	end_wall_ns = ktime_get_real_ns();
	end_boot_ns = ktime_get_boottime_ns();
	he_read_rapl(&psys_end, &psys_end_ok, &pkg_end, &pkg_end_ok, &esu_end);
	he_read_battery(&end_batt);

	memset(&rec, 0, sizeof(rec));
	rec.magic = HE_MAGIC;
	rec.version = HE_VERSION;
	rec.prepare_wall_ns = snap_state.prepare_wall_ns;
	rec.poweroff_wall_ns = end_wall_ns;

	if (end_boot_ns >= snap_state.prepare_boot_ns)
		rec.total_ms = div_u64(end_boot_ns - snap_state.prepare_boot_ns,
				       NSEC_PER_MSEC);
	if (snap_state.freeze_seen) {
		rec.flags |= HE_FLAG_FREEZE_SEEN;
		if (snap_state.freeze_boot_ns >= snap_state.prepare_boot_ns)
			rec.prealloc_ms = div_u64(snap_state.freeze_boot_ns -
						  snap_state.prepare_boot_ns,
						  NSEC_PER_MSEC);
	}
	if (snap_state.thaw_seen) {
		rec.flags |= HE_FLAG_THAW_SEEN;
		if (end_boot_ns >= snap_state.thaw_boot_ns)
			rec.write_ms = div_u64(end_boot_ns - snap_state.thaw_boot_ns,
					       NSEC_PER_MSEC);
	}

	if (snap_state.rapl_esu && snap_state.psys_start_ok && psys_end_ok) {
		rec.flags |= HE_FLAG_PSYS_VALID;
		rec.psys_total_uj = he_rapl_delta_uj(snap_state.psys_start_raw,
						     psys_end,
						     snap_state.rapl_esu);
		if (snap_state.thaw_seen && snap_state.psys_thaw_ok)
			rec.psys_write_uj = he_rapl_delta_uj(snap_state.psys_thaw_raw,
							     psys_end,
							     snap_state.rapl_esu);
	}
	if (snap_state.rapl_esu && snap_state.pkg_start_ok && pkg_end_ok) {
		rec.flags |= HE_FLAG_PKG_VALID;
		rec.pkg_total_uj = he_rapl_delta_uj(snap_state.pkg_start_raw,
						    pkg_end,
						    snap_state.rapl_esu);
		if (snap_state.thaw_seen && snap_state.pkg_thaw_ok)
			rec.pkg_write_uj = he_rapl_delta_uj(snap_state.pkg_thaw_raw,
							    pkg_end,
							    snap_state.rapl_esu);
	}

	rec.bat_start_uwh = snap_state.start_batt.energy_uwh;
	rec.bat_end_uwh = end_batt.energy_uwh;
	rec.bat_start_uv = snap_state.start_batt.voltage_uv;
	rec.bat_end_uv = end_batt.voltage_uv;
	rec.bat_start_status = snap_state.start_batt.status;
	rec.bat_end_status = end_batt.status;
	if (snap_state.start_batt.bat_valid && end_batt.bat_valid) {
		rec.flags |= HE_FLAG_BAT_VALID;
		rec.bat_delta_uwh = rec.bat_start_uwh - rec.bat_end_uwh;
	}
	if (snap_state.start_batt.ac_valid && end_batt.ac_valid) {
		rec.flags |= HE_FLAG_AC_VALID;
		if (snap_state.start_batt.ac_online > 0)
			rec.flags |= HE_FLAG_AC_START;
		if (end_batt.ac_online > 0)
			rec.flags |= HE_FLAG_AC_END;
	}

	spin_lock_irqsave(&he_lock, irqflags);
	he_ram_rec = rec;
	he_ram_rec_valid = true;
	spin_unlock_irqrestore(&he_lock, irqflags);

	if (efivar_is_available() && efivar_supports_writes()) {
		u32 attrs = EFI_VARIABLE_NON_VOLATILE |
			    EFI_VARIABLE_BOOTSERVICE_ACCESS |
			    EFI_VARIABLE_RUNTIME_ACCESS;
		efi_status_t status;

		status = efivar_set_variable(he_var_name, &he_var_guid, attrs,
					     sizeof(rec), &rec);
		if (status != EFI_SUCCESS)
			pr_warn("hibernate_energy: efivar write failed in %s (status=0x%lx)\n",
				hook, status);
		else
			pr_info("hibernate_energy: saved in %s (total=%llums write=%llums psys=%llu uJ bat_delta=%lld uWh)\n",
				hook, rec.total_ms, rec.write_ms,
				rec.psys_total_uj, rec.bat_delta_uwh);
	}
}

static int he_pm_notify(struct notifier_block *nb, unsigned long action,
			void *data)
{
	struct he_batt_snap start_batt;
	u32 psys_raw = 0, pkg_raw = 0;
	bool psys_ok = false, pkg_ok = false;
	u8 esu = 0;
	unsigned long irqflags;

	switch (action) {
	case PM_HIBERNATION_PREPARE:
		he_read_rapl(&psys_raw, &psys_ok, &pkg_raw, &pkg_ok, &esu);
		he_read_battery(&start_batt);
		spin_lock_irqsave(&he_lock, irqflags);
		memset(&he_state, 0, sizeof(he_state));
		he_state.in_hibernate = true;
		he_state.prepare_wall_ns = ktime_get_real_ns();
		he_state.prepare_boot_ns = ktime_get_boottime_ns();
		he_state.rapl_esu = esu;
		he_state.psys_start_ok = psys_ok;
		he_state.pkg_start_ok = pkg_ok;
		he_state.psys_start_raw = psys_raw;
		he_state.pkg_start_raw = pkg_raw;
		he_state.start_batt = start_batt;
		spin_unlock_irqrestore(&he_lock, irqflags);
		break;
	case PM_POST_HIBERNATION:
		spin_lock_irqsave(&he_lock, irqflags);
		he_state.in_hibernate = false;
		spin_unlock_irqrestore(&he_lock, irqflags);
		break;
	default:
		break;
	}
	return NOTIFY_DONE;
}

static struct notifier_block he_pm_nb = {
	.notifier_call = he_pm_notify,
};

static int he_freeze(struct device *dev)
{
	unsigned long irqflags;

	spin_lock_irqsave(&he_lock, irqflags);
	if (he_state.in_hibernate) {
		he_state.freeze_seen = true;
		he_state.freeze_boot_ns = ktime_get_boottime_ns();
	}
	spin_unlock_irqrestore(&he_lock, irqflags);
	return 0;
}

static int he_thaw(struct device *dev)
{
	u32 psys_raw = 0, pkg_raw = 0;
	bool psys_ok = false, pkg_ok = false;
	u8 esu = 0;
	unsigned long irqflags;

	he_read_rapl(&psys_raw, &psys_ok, &pkg_raw, &pkg_ok, &esu);
	spin_lock_irqsave(&he_lock, irqflags);
	if (he_state.in_hibernate) {
		he_state.thaw_seen = true;
		he_state.thaw_boot_ns = ktime_get_boottime_ns();
		he_state.psys_thaw_ok = psys_ok;
		he_state.pkg_thaw_ok = pkg_ok;
		he_state.psys_thaw_raw = psys_raw;
		he_state.pkg_thaw_raw = pkg_raw;
	}
	spin_unlock_irqrestore(&he_lock, irqflags);
	return 0;
}

static int he_poweroff(struct device *dev)
{
	he_capture_poweroff("poweroff");
	return 0;
}

static int he_restore(struct device *dev)
{
	unsigned long irqflags;

	spin_lock_irqsave(&he_lock, irqflags);
	he_state.in_hibernate = false;
	spin_unlock_irqrestore(&he_lock, irqflags);
	return 0;
}

static void he_shutdown(struct platform_device *pdev)
{
	he_capture_poweroff("shutdown");
}

static const struct dev_pm_ops he_pm_ops = {
	.freeze = he_freeze,
	.thaw = he_thaw,
	.poweroff = he_poweroff,
	.restore = he_restore,
};

static ssize_t last_record_show(struct device *dev,
				struct device_attribute *attr, char *buf)
{
	struct hibernate_energy_efi_rec rec;
	const char *source = NULL;
	unsigned long irqflags;

	if (efivar_is_available()) {
		unsigned long size = sizeof(rec);
		u32 efiattr = 0;
		efi_status_t status;

		status = efivar_get_variable(he_var_name, &he_var_guid,
					     &efiattr, &size, &rec);
		if (status == EFI_SUCCESS && size == sizeof(rec) &&
		    rec.magic == HE_MAGIC && rec.version == HE_VERSION)
			source = "efi";
	}

	if (!source) {
		spin_lock_irqsave(&he_lock, irqflags);
		if (he_ram_rec_valid && he_ram_rec.magic == HE_MAGIC &&
		    he_ram_rec.version == HE_VERSION) {
			rec = he_ram_rec;
			source = "ram";
		}
		spin_unlock_irqrestore(&he_lock, irqflags);
	}

	if (!source)
		return sysfs_emit(buf, "empty=1\n");

	return sysfs_emit(buf,
			  "source=%s\n"
			  "version=%u\n"
			  "flags=0x%x\n"
			  "prepare_wall_ns=%lld\n"
			  "poweroff_wall_ns=%lld\n"
			  "total_ms=%llu\n"
			  "prealloc_ms=%llu\n"
			  "write_ms=%llu\n"
			  "psys_valid=%d\n"
			  "psys_total_uj=%llu\n"
			  "psys_write_uj=%llu\n"
			  "pkg_valid=%d\n"
			  "pkg_total_uj=%llu\n"
			  "pkg_write_uj=%llu\n"
			  "bat_valid=%d\n"
			  "bat_start_uwh=%lld\n"
			  "bat_end_uwh=%lld\n"
			  "bat_delta_uwh=%lld\n"
			  "bat_start_uv=%d\n"
			  "bat_end_uv=%d\n"
			  "bat_start_status=%s\n"
			  "bat_end_status=%s\n"
			  "ac_valid=%d\n"
			  "ac_online_start=%d\n"
			  "ac_online_end=%d\n",
			  source,
			  rec.version,
			  rec.flags,
			  rec.prepare_wall_ns,
			  rec.poweroff_wall_ns,
			  rec.total_ms,
			  rec.prealloc_ms,
			  rec.write_ms,
			  !!(rec.flags & HE_FLAG_PSYS_VALID),
			  rec.psys_total_uj,
			  rec.psys_write_uj,
			  !!(rec.flags & HE_FLAG_PKG_VALID),
			  rec.pkg_total_uj,
			  rec.pkg_write_uj,
			  !!(rec.flags & HE_FLAG_BAT_VALID),
			  rec.bat_start_uwh,
			  rec.bat_end_uwh,
			  rec.bat_delta_uwh,
			  rec.bat_start_uv,
			  rec.bat_end_uv,
			  he_status_str(rec.bat_start_status),
			  he_status_str(rec.bat_end_status),
			  !!(rec.flags & HE_FLAG_AC_VALID),
			  !!(rec.flags & HE_FLAG_AC_START),
			  !!(rec.flags & HE_FLAG_AC_END));
}

static DEVICE_ATTR_RO(last_record);

static struct attribute *he_attrs[] = {
	&dev_attr_last_record.attr,
	NULL,
};
ATTRIBUTE_GROUPS(he);

static struct platform_driver he_driver = {
	.shutdown = he_shutdown,
	.driver = {
		.name = "hibernate_energy",
		.pm = &he_pm_ops,
		.dev_groups = he_groups,
	},
};

static int __init he_init(void)
{
	int r;

	r = platform_driver_register(&he_driver);
	if (r)
		return r;

	he_pdev = platform_device_register_simple("hibernate_energy",
						  PLATFORM_DEVID_NONE,
						  NULL, 0);
	if (IS_ERR(he_pdev)) {
		r = PTR_ERR(he_pdev);
		he_pdev = NULL;
		platform_driver_unregister(&he_driver);
		return r;
	}

	r = register_pm_notifier(&he_pm_nb);
	if (r) {
		platform_device_unregister(he_pdev);
		he_pdev = NULL;
		platform_driver_unregister(&he_driver);
		return r;
	}

	pr_info("hibernate_energy: loaded (battery=%s ac=%s efivar=%d)\n",
		battery_name, ac_name,
		efivar_is_available() && efivar_supports_writes());
	return 0;
}

static void __exit he_exit(void)
{
	unregister_pm_notifier(&he_pm_nb);
	if (he_pdev) {
		platform_device_unregister(he_pdev);
		he_pdev = NULL;
	}
	platform_driver_unregister(&he_driver);
}

module_init(he_init);
module_exit(he_exit);

MODULE_DESCRIPTION("Capture battery and platform energy right before hibernation power-off");
MODULE_LICENSE("GPL");
