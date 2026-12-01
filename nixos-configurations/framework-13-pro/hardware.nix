# Ryzen AI 300 mainboard in the 13 Pro chassis. nixos-hardware's
# framework-amd-ai-300-series module (imported by default.nix) covers the
# board; this file adds what it does not. The Pro chassis parts (haptic
# touchpad, touch panel, 74 Wh battery, speakers) need BIOS 4.02 or later.
{ config, pkgs, ... }:
{
  # Linux 7.3 or later. 7.3 carries the amdgpu DCN vblank/flip rework that
  # fixes flip_done timeouts and freezes on Strix Point, including the 13 Pro
  # AMD, and Replay fixes for this panel (black eDP after DPMS, tearing
  # flips). The WisdPi card's RTL8159 needs 7.2 at least.
  #
  # https://community.frame.work/t/framework-13-pro-fedora-44-frequent-system-freezes/85040
  boot.kernelPackages = pkgs.linuxPackages_latest;

  # Debug: after a hibernation thaw, a stop_machine() sometimes waits
  # forever for one CPU that sits in an I/O-port C-state. Report what each
  # CPU's stopper is doing after 10 s, then re-kick the missing CPUs.
  boot.kernelPatches = [
    {
      name = "stop-machine-hang-report";
      patch = ./kernel-patches/0001-stop_machine-report-and-re-kick-a-multi_cpu_stop-stuck-for-10-s.patch;
    }
    # Fix for the hang above, posted upstream 2026-11-17, not yet merged:
    # while hibernation brings the CPUs back, acpi_idle's CPU-online callback
    # turned cpuidle back on early, so CPUs still coming up entered the
    # I/O-port C2/C3 states and missed IPIs.
    {
      name = "cpuidle-do-not-reinstall-idle-handler-while-paused";
      patch = ./kernel-patches/0002-cpuidle-do-not-reinstall-the-idle-handler-while-paused.patch;
    }
  ];

  boot.kernelModules = [ "kvm-amd" ];

  # The 890M's VRAM carve-out is 512 MiB; everything else it reaches is GTT,
  # which TTM caps at half of RAM (46.8 GiB). Vulkan reports carve-out + GTT
  # as the device's memory, so the cap is the largest model llama.cpp can
  # offload. 80 GiB (in 4 KiB pages) fits a ~47 GB MoE plus KV cache and
  # leaves ~13 GiB for the desktop. A cap, not a reservation: GTT pages are
  # allocated on demand.
  boot.kernelParams = [
    "ttm.pages_limit=20971520"
    # Debug: MES (the GPU's scheduler firmware) sometimes stops during a
    # hibernation restore. Keep its event log so amdgpu can snapshot it at
    # the first hang (debugfs amdgpu_mes_event_log_hang, packages/amdgpu 0005).
    "amdgpu.mes_log_enable=1"
  ];

  # The lid and power button can come up with wakeup disabled, so the machine
  # sleeps but only a long press of the power button wakes it.
  # https://github.com/NixOS/nixos-hardware/issues/1782#issuecomment-6254883883
  services.udev.extraRules = ''
    KERNEL=="PNP0C0C:00", SUBSYSTEM=="platform", DRIVER=="acpi-button", ATTR{power/wakeup}="enabled"
    KERNEL=="PNP0C0D:00", SUBSYSTEM=="platform", DRIVER=="acpi-button", ATTR{power/wakeup}="enabled"
  '';

  # MT7925: without a regulatory domain the card stays on the conservative
  # world domain and loses throughput.
  hardware.wirelessRegulatoryDatabase = true;
  boot.extraModprobeConfig = ''
    options cfg80211 ieee80211_regdom="US"
  '';

  # MT7925 and amdgpu driver fixes, built out of tree against this kernel
  # so a change needs no kernel rebuild (packages/mt76, packages/amdgpu).
  # amdgpu: recover USB4-docked monitors after a resume that lost the DP
  # tunnel (leaked MST payloads, stale cached CRTCs), allow 4K60 DSC over
  # a 2-lane USB4 link, and keep the firmware TPM off the PSP while the
  # GPU freezes and restores for hibernation (MES -110 on restore).
  # thunderbolt: re-create a DP tunnel through the DP IN adapter it used
  # before, so USB4 monitors keep their connector across resume.
  boot.extraModulePackages = [
    (pkgs.dev.johnrinehart.mt76.override {
      inherit (config.boot.kernelPackages) kernel kernelModuleMakeFlags;
    })
    (pkgs.dev.johnrinehart.amdgpu.override {
      inherit (config.boot.kernelPackages) kernel kernelModuleMakeFlags;
    })
    (pkgs.dev.johnrinehart.thunderbolt.override {
      inherit (config.boot.kernelPackages) kernel kernelModuleMakeFlags;
    })
  ];
}
