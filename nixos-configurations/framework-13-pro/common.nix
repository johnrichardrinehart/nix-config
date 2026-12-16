# Framework Laptop 13 Pro, AMD Ryzen AI 9 HX 370 mainboard (Radeon 890M,
# 2x48 GB DDR5-5600, MediaTek MT7925 Wi-Fi/Bluetooth): everything the
# installed system (`framework-13-pro`) and the netbooted one
# (`framework-13-pro-netboot`) share.
#
# Framework's desktop and userspace come from profiles.framework, shared with
# `framework` (framie); the work layer is added downstream, as it is for the
# `mbp-apple-silicon` guest.
{
  config,
  inputs,
  lib,
  pkgs,
  ...
}:
{
  imports = [
    inputs.nixos-hardware.nixosModules.framework-amd-ai-300-series
    ./hardware.nix
  ];

  nixpkgs.hostPlatform = "x86_64-linux";

  networking.hostName = "framework-13-pro";

  dev.johnrinehart.profiles.framework.enable = true;

  # `root-shell` opens a root shell without a password for root and wheel
  # members (nixos-modules/tmux-root-shell.nix).
  dev.johnrinehart.tmux.rootShell.enable = true;

  # The U2520D behind the U3225QE's DP-out stays in standby after hibernate
  # until its output is turned off and on again.
  dev.johnrinehart.niri.resumeResetOutputs.enable = true;

  # As on framie: iwd for Wi-Fi (impala), dhcpcd for wired interfaces.
  dev.johnrinehart.network = {
    enable = true;
    manager = "iwd";
  };
  # While disconnected, scan every 5 s instead of backing off from 10 s to
  # 300 s, so a known network (hidden ones included) is joined within
  # seconds of coming into range. Periodic scans stop once connected.
  # MT7925 firmware's default active dwell is ~40 ms/channel; with mt76
  # honouring NL80211_ATTR_MEASUREMENT_DURATION, iwd's 15 TU default would
  # shorten it, so dwell 60 TU (~61 ms) per channel when probing hidden SSIDs.
  networking.wireless.iwd.settings.Scan = {
    HiddenNetworkDwellTime = 60;
    InitialPeriodicScanInterval = 5;
    MaximumPeriodicScanInterval = 5;
  };
  # Debug messages from iwd's scanning and autoconnect code, to see in the
  # journal why a network was or was not joined. Patterns match source files
  # or function names; station.c as a whole also prints every BSS of every
  # scan, about 20 lines a second while disconnected.
  systemd.services.iwd.serviceConfig.ExecStart = [
    ""
    "${config.networking.wireless.iwd.package}/libexec/iwd --debug=src/scan.c:station_autoconnect_*:station_quick_scan_*:station_hidden_bss_scan*"
  ];
  networking.useDHCP = true;
  networking.dhcpcd.allowInterfaces = [
    "en*"
    "eth*"
  ];
  # Do not hold boot for a lease when no cable is plugged in.
  networking.dhcpcd.wait = "background";
  # dhcpcd defaults to metric 1000 + ifindex, which loses to the iwd route
  # (metric 302). Prefer a wired link when one is plugged in.
  networking.dhcpcd.extraConfig = "metric 200";

  # pam-biometrics: a fingerprint (the power-button reader, enabled by
  # profiles.framework) or a face satisfies the biometric step after the
  # password. Like framie's, the webcam has no infrared sensor, so a photo can
  # pass for a face; the check can only reject an attempt.
  dev.johnrinehart.desktop.greetd_niri.face = {
    enable = true;
    device = "/dev/v4l/by-id/usb-Framework_Laptop_Webcam_Module__2nd_Gen__FRANJBCHA1614400JN-video-index0";
    inputFormat = "mjpeg";
  };
  # The webcam's largest mode; only MJPG offers it (YUYV stops at 640x480).
  services.pam-biometrics.camera = {
    width = 1920;
    height = 1080;
  };

  # thermal_zone0 is the EC's board sensor (local_f75303), ~16 °C below the
  # die under load; zone3 is the EC's cpu@4c reading, which tracks k10temp Tctl.
  dev.johnrinehart.desktop.greetd_niri.waybar.temperatureSensor.thermalZone = 3;

  # 13.5" 2880x1920 touch panel, 30-120 Hz. 1.5 leaves a 1920x1280 logical
  # desktop, about what framie's panel shows at 1.0. Mode is left to the
  # panel's preferred timing.
  dev.johnrinehart.desktop.greetd_niri.niri.extraConfig = ''
    output "eDP-1" {
        scale 1.5
        transform "normal"
        position x=3840 y=1800
        variable-refresh-rate on-demand=true
    }
  '';

  # The netbooted system has no swap to hibernate to; the installed one
  # (default.nix) suspends, then hibernates.
  dev.johnrinehart.system.suspendVerb = lib.mkDefault "suspend";
  services.logind.settings.Login = {
    HandleLidSwitch = lib.mkDefault "suspend";
    HandlePowerKey = lib.mkDefault "suspend";
    HandleSuspendKey = lib.mkDefault "suspend";
  };

  # Rank the built-in microphone below the Samson Q9U (profiles.framework).
  # Ryzen AI 300 exposes its analog codec as a generic HD-Audio card.
  dev.johnrinehart.sound.rnnoise.inputRules = [
    {
      matches = [
        {
          "media.class" = "Audio/Source";
          "api.alsa.card.name" = "HD-Audio Generic";
        }
      ];
      actions.update-props = {
        "priority.session" = 2200;
      };
    }
  ];

  # OpenVINO's GPU device is Intel graphics only; ONNX Runtime's own CPU
  # provider runs the dictation models on the Zen 5 cores.
  dev.johnrinehart.voice-dictation.executionProviders = {
    audio.provider = "cpu";
    decoder.provider = "cpu";
  };
  # Measured on the HX 370 with and without llama.cpp loading the 890M:
  # README "Tuning dictation CPU threads".
  dev.johnrinehart.voice-dictation.cpuThreads = 4;

  # As on the mbp-apple-silicon guest: omp comes from llm-agents.nix, which
  # numtide prebuilds; without the cache every new version builds locally.
  nix.settings.extra-substituters = [ "https://cache.numtide.com" ];
  nix.settings.extra-trusted-public-keys = [
    "niks3.numtide.com-1:DTx8wZduET09hRmMtKdQDxNNthLQETkc/yaX7M4qK0g="
  ];

  # The netbooted system rebuilds /etc/shadow in RAM on every boot, so the
  # account needs a declared password to log in at the greeter at all; the
  # installed one takes it only when the account is first created. Like the
  # guest's, it lands in the world-readable store, so SSH accepts keys only.
  users.users.${config.dev.johnrinehart.users.primary}.initialPassword = "john";
  services.openssh.settings = {
    PasswordAuthentication = false;
    KbdInteractiveAuthentication = false;
    PermitRootLogin = lib.mkForce "prohibit-password";
  };

  environment.systemPackages = [
    pkgs.amdgpu_top
    # Uploads files as GitHub user-attachments for issue and PR text.
    pkgs.dev.johnrinehart.gh-upload-script
  ];
}
