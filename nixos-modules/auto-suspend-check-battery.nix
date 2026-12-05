{
  pkgs,
  lowLevel,
  criticalLevel,
  lowEnergyWh ? null,
  criticalEnergyWh ? null,
  criticalVoltage ? null,
  emergencyEnergyWh ? null,
  emergencyVoltage ? null,
  emergencyLevel ? null,
  notificationLevels,
  # Empty disables the SSH prompt. Otherwise this unit asks SSH sessions
  # before a low-level suspend and writes "idle|active <epoch>" to
  # $STATE_DIR/ssh-prompt.
  sshPromptUnit ? "",
  sshActivityDeferSeconds ? 600,
  sshPromptResultMaxAgeSeconds ? 300,
  # After a critical action, how long a resumed system may run at critical
  # charge before the critical action repeats.
  criticalRepeatSeconds ? 180,
  eventCheckIntervalSeconds ? 15,
  dismissNotificationsScript,
  sendNotificationScript,
  playToneScript ? null,
  stateDir ? "/var/lib/auto-suspend",
  runtimeDir ? "/run/auto-suspend",
  powerStateFile ? "/run/auto-suspend/power-state",
  mode ? "check",
  # Discharge-rate model; see the `predictive` options in auto-suspend.nix.
  predictive ? {
    enable = true;
    emptyPercent = 5;
    lowMinutes = 6;
    criticalMinutes = 3;
    windowSeconds = 120;
  },
  # Adaptive polling tiers; see the `polling` options in auto-suspend.nix.
  polling ? {
    normalIntervalSeconds = 30;
    elevatedIntervalSeconds = 5;
    countdownIntervalSeconds = 1;
    elevatedThresholdSeconds = 300;
    countdownThresholdSeconds = null;
    energyMarginWh = 2.0;
    voltageMarginV = 0.4;
    powerSmoothingWindowSeconds = 20;
    minPowerSustainedSeconds = 15;
  },
  # Pre-hibernate countdown sequence; see the `countdown` options in auto-suspend.nix.
  countdown ? {
    enable = true;
    applyToLowAction = true;
    leadSeconds = null;
    replacePrevious = true;
    cancelHysteresisSeconds = 30;
    cancelConfirmSeconds = 5;
    notifyOnCancel = true;
    notifications = [
      {
        secondsBeforeAction = 60;
        urgency = "low";
        timeoutMs = 15000;
        title = null;
        message = null;
        playTone = false;
      }
      {
        secondsBeforeAction = 30;
        urgency = "normal";
        timeoutMs = 15000;
        title = null;
        message = null;
        playTone = false;
      }
      {
        secondsBeforeAction = 15;
        urgency = "normal";
        timeoutMs = 12000;
        title = null;
        message = null;
        playTone = false;
      }
      {
        secondsBeforeAction = 5;
        urgency = "critical";
        timeoutMs = 0;
        title = null;
        message = null;
        playTone = false;
      }
    ];
  },
  # Hibernate audio tone settings; see `hibernateTone` in auto-suspend.nix.
  hibernateTone ? {
    enable = false;
    volume = 0.7;
    playOnLowAction = false;
    resolvedSoundFile = null;
  },
}:
let
  configFile = pkgs.writeText "auto-suspend-config.json" (
    builtins.toJSON {
      inherit
        stateDir
        runtimeDir
        powerStateFile
        lowLevel
        criticalLevel
        lowEnergyWh
        criticalEnergyWh
        criticalVoltage
        emergencyEnergyWh
        emergencyVoltage
        emergencyLevel
        notificationLevels
        sshPromptUnit
        sshActivityDeferSeconds
        sshPromptResultMaxAgeSeconds
        criticalRepeatSeconds
        eventCheckIntervalSeconds
        predictive
        polling
        countdown
        hibernateTone
        ;
      bins = {
        upower = "${pkgs.upower}/bin/upower";
        systemctl = "${pkgs.systemd}/bin/systemctl";
        sendNotification = "${sendNotificationScript}";
        dismissNotifications = "${dismissNotificationsScript}";
        playTone = if playToneScript == null then "" else "${playToneScript}";
      };
    }
  );
  scriptName = if mode == "monitor" then "monitor-auto-suspend-power-state" else "check-battery";
in
pkgs.writeShellScript scriptName ''
  exec ${pkgs.python3}/bin/python3 ${./auto-suspend/battery_monitor.py} \
    --mode ${pkgs.lib.escapeShellArg mode} \
    --config ${configFile} \
    "$@"
''
