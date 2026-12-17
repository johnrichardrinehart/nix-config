# The desktop and userspace John's Framework laptops share: Framework
# (framie, 11th-gen Intel) and Framework 13 Pro (Ryzen AI 300). Hardware,
# disks, sleep states, and per-host networking and secrets stay with each host.
{
  config,
  lib,
  options,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.profiles.framework;
  primaryUser = config.dev.johnrinehart.users.primary;
  kittyIntegrationEnabled = config.dev.johnrinehart.users.terminalEmulator.integrations.kitty.enable;
  inherit (import ../../lib/daylight-display.nix) breakpoint;
in
{
  options.dev.johnrinehart.profiles.framework.enable =
    lib.mkEnableOption "the desktop and userspace shared by John's Framework laptops";

  config = lib.mkIf cfg.enable {
    dev.johnrinehart.profiles.laptop.enable = true;

    # Keep the radio available while the Bluetooth keyboard reconnects.
    dev.johnrinehart.bluetooth.autoSuspend.enable = false;

    # Keep a week of redacted HCI history to diagnose keyboard pairing failures.
    dev.johnrinehart.bluetooth.capture = {
      enable = true;
      retention = "7d";
    };

    fonts.fontconfig.enable = lib.mkForce true;

    dev.johnrinehart.desktop = {
      greetd_niri.fingerprint.enable = true;
      greetd_niri.waybar.slicemkBattery.enable = lib.mkDefault true;
      # Each host adds its own built-in panel (eDP-1).
      greetd_niri.niri.extraConfig = ''
        debug {
            // Work around Framework/Thunderbolt display resume cases where a docked
            // external monitor remains DRM-connected but disabled and missing from
            // `niri msg outputs`.
            force-disable-connectors-on-resume
        }
        output "Dell Inc. DELL U3225QE 6WS9B84" {
            mode "3840x2160@59.997"
            position x=0 y=0
            scale 1.0
        }
        output "Dell Inc. DELL U2520D 7Z4V823" {
            position x=3840 y=360
        }
      '';
      greetd_niri.niri.extraKeybindings = ''
        Mod+O repeat=false {
            toggle-overview all-outputs=false
        }
        Mod+Shift+O repeat=false {
            toggle-overview
        }
      '';
      daylightDisplay = {
        enable = true;
        breakpoints = [
          (breakpoint "sunrise" (-30) 60 3500)
          (breakpoint "sunrise" (-25) 63 3750)
          (breakpoint "sunrise" (-20) 67 4000)
          (breakpoint "sunrise" (-15) 70 4250)
          (breakpoint "sunrise" (-10) 73 4500)
          (breakpoint "sunrise" (-5) 77 4750)
          (breakpoint "sunrise" 0 80 5000)
          (breakpoint "sunrise" 5 83 5250)
          (breakpoint "sunrise" 10 87 5500)
          (breakpoint "sunrise" 15 90 5750)
          (breakpoint "sunrise" 20 93 6000)
          (breakpoint "sunrise" 25 97 6250)
          (breakpoint "sunrise" 30 100 6500)
          (breakpoint "sunset" (-30) 100 6500)
          (breakpoint "sunset" (-25) 97 6250)
          (breakpoint "sunset" (-20) 93 6000)
          (breakpoint "sunset" (-15) 90 5750)
          (breakpoint "sunset" (-10) 87 5500)
          (breakpoint "sunset" (-5) 83 5250)
          (breakpoint "sunset" 0 80 5000)
          (breakpoint "sunset" 5 77 4750)
          (breakpoint "sunset" 10 73 4500)
          (breakpoint "sunset" 15 70 4250)
          (breakpoint "sunset" 20 67 4000)
          (breakpoint "sunset" 25 63 3750)
          (breakpoint "sunset" 30 60 3500)
        ];
      };
    };

    dev.johnrinehart.voice-dictation.enable = true;
    dev.johnrinehart.kitkat-rs.variant = "faster";

    dev.johnrinehart.droidcam.enable = false; # TODO: broken
    dev.johnrinehart.programs.git.meld.enable = true;

    home-manager.users.${primaryUser} = lib.mkIf kittyIntegrationEnabled {
      programs.kitty.extraConfig = lib.mkAfter ''
        mouse_map ctrl+left release grabbed,ungrabbed mouse_handle_click link
      '';
      xdg.configFile."kitty/open-actions.conf".text = ''
        protocol http,https
        action launch --type=background ${lib.getExe' pkgs.wl-clipboard "wl-copy"} -- $URL
      '';
    };

    programs.ssh.extraConfig = lib.mkAfter ''
      Host keepass.johnrinehart.dev
        Port 2222
    '';

    dev.johnrinehart.auto-suspend = {
      enable = true;
      hibernateLevel = 10;
      emergencyLevel = 4;
      notificationLevels = [
        30
        20
        15
        10
      ];
    };

    nix = {
      settings = {
        extra-experimental-features = "nix-command flakes ca-derivations";
        download-buffer-size = 256 * 1024 * 1024;
        # nix-direnv pins realized output roots directly. Keeping build-only
        # outputs pins hundreds of GiB of compilers and build trees.
        keep-outputs = lib.mkDefault false;
        keep-derivations = lib.mkDefault true;
        # Emergency floor only; weekly nix.gc handles routine cleanup.
        # The 80 GiB band absorbs a heavy build week in one pass if triggered.
        min-free = lib.mkDefault (20 * 1024 * 1024 * 1024);
        max-free = lib.mkDefault (100 * 1024 * 1024 * 1024);
        min-free-check-interval = lib.mkDefault 60;
      };

      gc = {
        automatic = lib.mkDefault true;
        dates = lib.mkDefault "weekly";
        persistent = lib.mkDefault true;
        options = lib.mkDefault "--delete-older-than 14d";
      };
    };

    systemd.services.nix-gc = {
      unitConfig.ConditionACPower = lib.mkDefault true;
      serviceConfig = {
        Nice = lib.mkDefault 19;
        IOSchedulingClass = lib.mkDefault "idle";
        CPUSchedulingPolicy = lib.mkDefault "idle";
      };
    };

    boot.supportedFilesystems = [
      "ntfs"
      "exfat"
      "vfat"
      "btrfs"
      "ext"
    ];

    hardware.enableRedistributableFirmware = true;

    services.fwupd.enable = true;

    # Stop fwupd-refresh.timer before activation whenever fwupd upgrades so
    # the timer cannot run an old fwupdmgr client against the new daemon
    # during a NixOS switch.
    systemd.timers.fwupd-refresh.restartTriggers = [ config.services.fwupd.package ];
    systemd.services.fwupd-refresh = {
      after = [
        "fwupd.service"
        "nss-lookup.target"
      ];
      wants = [ "nss-lookup.target" ];
    };

    security.rtkit.enable = true;

    ## Below v4l2loopback stuff stolen from https://gist.github.com/TheSirC/93130f70cc280cdcdff89faf8d4e98ab
    # Extra kernel modules
    boot.kernelPackages = lib.mkDefault pkgs.linuxPackages_latest;
    boot.extraModulePackages = [ config.boot.kernelPackages.v4l2loopback ];

    environment.etc."modprobe.d/v4l2loopback.conf".text = ''
      options v4l2loopback video_nr=0,1,2 card_label="Virtual Video 0,Virtual Video 1,Virtual Video 2" exclusive_caps=1
    '';

    environment.etc."modules-load.d/v4l2loopback.conf".text = ''
      v4l2loopback
    '';

    services.chrony = {
      enable = true;
      # if we're off by >1s then jump system clock only within the 1st 3 clock
      # updates
      extraConfig = ''
        makestep 1 3
      '';
    };

    # The RTC on framie (11th Gen, RTC Battery Substitute instead of an ML1220
    # cell) loses power during hibernation on battery and restarts at
    # 2021-01-01. The kernel then adds no sleep time on resume, so the clock
    # stays behind by the whole powered-off period.
    #
    # Cause: in the hx20 EC (FrameworkComputer/EmbeddedController f6620a8),
    # board/hx20/power_sequence.c:578-580 calls board_power_off() on S5 to G3
    # without AC, and board/hx20/board.c:470-474 (board_extpower) does the same
    # when AC is removed while the host is off. 30 s later,
    # board_power_off_deferred() (board.c:417) calls charge_gate_onoff(0),
    # drives VS_ON low, and releases the VCI latch. The board, the EC, and the
    # RTC substitute then have no power.
    #
    # Hibernation on AC: the EC code does not power off, so the RTC keeps time
    # and the kernel adds the sleep time (not yet tested on framie).
    # Hibernation on battery: the RTC resets. An armed RTC wake alarm
    # (keep_pch_power(), power_sequence.c:111) also keeps power on.
    #
    # Possible permanent fixes:
    # - EC firmware: patch board_power_off_deferred() to leave the battery
    #   gates on (conducting), so that the substitute stays powered. This
    #   is not tested. It costs battery drain while the host is off. Get
    #   electrical advice before you flash it.
    # - Hardware: make sure that the substitute's 17.6 V wire connects
    #   upstream of the battery gates, as in Framework's RTC Battery
    #   Substitution guide. Alternatively, install a real ML1220 cell.
    #
    # Until then: the makestep limit above lets a running chronyd only slew,
    # at 83 ppm or less. A restart opens a new 3-update step window and
    # corrects the clock in seconds when a network time source is available.
    systemd.services.chronyd-resync-after-hibernate =
      let
        hibernateTargets = [
          "hibernate.target"
          "hybrid-sleep.target"
          "suspend-then-hibernate.target"
        ];
      in
      {
        description = "Restart chronyd to step the clock after hibernation";
        after = hibernateTargets;
        wantedBy = hibernateTargets;
        serviceConfig = {
          Type = "oneshot";
          ExecStart = "${config.systemd.package}/bin/systemctl try-restart chronyd.service";
        };
      };

    networking.timeServers = options.networking.timeServers.default ++ [ "time.facebook.com" ];

    services.upower = {
      enable = true;
    };

    services.getty.loginOptions = "-- \\u TMOUT=10";

    # Each host ranks its own built-in microphone with more inputRules.
    dev.johnrinehart.sound = {
      enable = true;

      # Use the Samson Q9U's zero-latency hardware direct monitor without also
      # routing the processed microphone back through PipeWire.
      softwareMicMonitor.enable = false;

      rnnoise = {
        highpass = {
          enable = true;
          frequency = 210.0;
        };
        dualMonoOutput.enable = true;
        vadThreshold = 70.0;
        vadGracePeriod = 300.0;
        retroactiveVadGrace = 100.0;
        # RNNoise provides best-effort keyboard attenuation without the
        # real-time underruns caused by the heavier DeepFilterNet stage.
        deepfilter.enable = false;
        inputRules = [
          {
            matches = [
              {
                "media.class" = "Audio/Source";
                "api.alsa.card.name" = "Samson Q9U";
              }
            ];
            actions.update-props = {
              "priority.session" = 2300;
            };
          }
        ];
      };
    };

    hardware.keyboard.zsa.enable = true;

    services.hardware.bolt.enable = true;
  };
}
