{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.battery-profiler;
  pkg = pkgs.dev.johnrinehart.battery-profiler;
  batteryArgs = lib.optionals (cfg.battery != null) [
    "--battery"
    cfg.battery
  ];
  daemonExec = lib.escapeShellArgs (
    [
      (lib.getExe pkg)
      "daemon"
      "--poll-interval"
      (toString cfg.pollIntervalSeconds)
      "--db-sample-interval"
      (toString cfg.dbSampleIntervalSeconds)
      "--refit-interval"
      (toString cfg.refitIntervalSeconds)
      "--retention-days"
      (toString cfg.retentionDays)
    ]
    ++ batteryArgs
  );
  recordEventExec =
    kind:
    lib.escapeShellArgs (
      [
        (lib.getExe pkg)
        "record-event"
        kind
      ]
      ++ batteryArgs
    );
in
{
  options.dev.johnrinehart.battery-profiler = {
    enable = lib.mkEnableOption "adaptive battery profiling daemon for calibrated percentages and ETAs";

    battery = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      example = "BAT1";
      description = ''
        Power supply name under /sys/class/power_supply to profile. Leave null
        to auto-detect the first system battery.
      '';
    };

    pollIntervalSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 2;
      description = "Seconds between runtime state updates while discharging or charging.";
    };

    dbSampleIntervalSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 15;
      description = "Seconds between SQLite sample inserts while discharging or charging.";
    };

    refitIntervalSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 120;
      description = "Seconds between rolling model refits.";
    };

    retentionDays = lib.mkOption {
      type = lib.types.ints.positive;
      default = 90;
      description = "Number of days of rolling sample history retained in SQLite.";
    };

    kernelHibernateEnergy = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = pkgs.stdenv.hostPlatform.isx86_64;
        description = ''
          Load the hibernate_energy kernel module to capture battery energy,
          Intel RAPL psys platform energy, AC online state, and swap-write
          duration right before ACPI S4 power-off and persist them in EFI NVRAM.
        '';
      };
    };
  };

  config = lib.mkIf cfg.enable {
    environment.systemPackages = [ pkg ];

    boot.extraModulePackages = lib.mkIf cfg.kernelHibernateEnergy.enable [
      (pkgs.dev.johnrinehart.hibernate-energy.override {
        inherit (config.boot.kernelPackages) kernel kernelModuleMakeFlags;
      })
    ];
    boot.kernelModules = lib.mkIf cfg.kernelHibernateEnergy.enable [ "hibernate_energy" ];
    boot.extraModprobeConfig = lib.mkIf (cfg.kernelHibernateEnergy.enable && cfg.battery != null) ''
      options hibernate_energy battery_name=${cfg.battery}
    '';

    systemd.services.battery-profiler = {
      description = "Adaptive battery profiling daemon";
      wantedBy = [ "multi-user.target" ];
      after = [ "local-fs.target" ];
      serviceConfig = {
        Type = "simple";
        ExecStart = daemonExec;
        StateDirectory = "battery-profile";
        StateDirectoryMode = "0755";
        RuntimeDirectory = "battery-profile";
        RuntimeDirectoryMode = "0755";
        RuntimeDirectoryPreserve = "yes";
        Restart = "always";
        RestartSec = "5s";
      };
    };

    systemd.services.battery-profiler-sleep = {
      description = "Record hibernate entry and resume for battery-profiler";
      wantedBy = [ "sleep.target" ];
      partOf = [ "sleep.target" ];
      before = [ "sleep.target" ];
      path = [ config.systemd.package ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = recordEventExec "hibernate-start";
        ExecStop = recordEventExec "hibernate-resume";
      };
    };

    systemd.services.battery-profiler-shutdown = {
      description = "Record clean shutdown for battery-profiler cutoff detection";
      wantedBy = [ "multi-user.target" ];
      after = [ "local-fs.target" ];
      serviceConfig = {
        Type = "oneshot";
        RemainAfterExit = true;
        ExecStart = "${pkgs.coreutils}/bin/true";
        ExecStop = recordEventExec "clean-shutdown";
      };
    };
  };
}
