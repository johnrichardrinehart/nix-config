{
  pkgs,
  hibernateLevel,
  emergencyLevel ? 4,
  reserveGuardCells ? null,
  notificationLevels,
  profileStateFile ? "/run/battery-profile/state.json",
  # After a preemptive hibernate, how long a resumed system may run below
  # hibernate thresholds before hibernating again.
  repeatSeconds ? 180,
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
    hibernateMinutes = 3;
    windowSeconds = 120;
  },
  # Adaptive polling tiers; see the `polling` options in auto-suspend.nix.
  polling ? {
    normalIntervalSeconds = 30;
    elevatedIntervalSeconds = 5;
    countdownIntervalSeconds = 1;
    elevatedThresholdSeconds = 420;
    countdownThresholdSeconds = null;
    percentMargin = 5;
    powerSmoothingWindowSeconds = 20;
    minPowerSustainedSeconds = 15;
  },
  # Pre-hibernate countdown sequence; see the `countdown` options in auto-suspend.nix.
  countdown ? {
    enable = true;
    leadSeconds = null;
    replacePrevious = true;
    cancelHysteresisSeconds = 30;
    cancelConfirmSeconds = 5;
    notifyOnCancel = true;
    notifications = [
      {
        secondsBeforeAction = 300;
        urgency = "low";
        timeoutMs = 15000;
        title = null;
        message = null;
        playTone = false;
      }
      {
        secondsBeforeAction = 180;
        urgency = "low";
        timeoutMs = 15000;
        title = null;
        message = null;
        playTone = false;
      }
      {
        secondsBeforeAction = 120;
        urgency = "low";
        timeoutMs = 15000;
        title = null;
        message = null;
        playTone = false;
      }
      {
        secondsBeforeAction = 60;
        urgency = "normal";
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
    volume = 0.5;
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
        hibernateLevel
        emergencyLevel
        reserveGuardCells
        notificationLevels
        profileStateFile
        repeatSeconds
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
