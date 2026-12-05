{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.auto-suspend;
  sshSessionLockCfg = config.dev.johnrinehart.sshSessionLock;
  notificationUser = config.dev.johnrinehart.users.primary;

  notificationIdsFile = "/var/lib/auto-suspend/notification-ids";
  powerStateFile = "/run/auto-suspend/power-state";

  generatedToneSpec = pkgs.writeText "auto-suspend-tone-spec.json" (
    builtins.toJSON {
      inherit (cfg.hibernateTone) sampleRateHz notes;
    }
  );
  generatedToneWav = pkgs.runCommand "auto-suspend-hibernate-tone.wav" { } ''
    ${pkgs.python3}/bin/python3 ${./auto-suspend/generate_tone.py} ${generatedToneSpec} "$out"
  '';
  resolvedToneFile =
    if !cfg.hibernateTone.enable then
      null
    else if cfg.hibernateTone.soundFile != null then
      "${cfg.hibernateTone.soundFile}"
    else
      "${generatedToneWav}";

  sendNotificationScript = pkgs.writeShellScript "send-auto-suspend-notification" ''
    set -euo pipefail

    title="$1"
    message="$2"
    urgency="$3"
    timeout_ms="''${4:-}"
    replace_id="''${5:-}"
    username=${lib.escapeShellArg notificationUser}
    uid=$(${pkgs.coreutils}/bin/id -u "$username")

    if [ ! -S "/run/user/$uid/bus" ]; then
      exit 0
    fi

    notify_args=(
      --print-id
      --urgency="$urgency"
      --app-name="Auto-Suspend"
    )
    if [ -n "$timeout_ms" ]; then
      case "$timeout_ms" in
        *[!0-9]*) ;;
        *) notify_args+=(--expire-time="$timeout_ms") ;;
      esac
    fi
    if [ -n "$replace_id" ]; then
      case "$replace_id" in
        "" | 0 | *[!0-9]*) ;;
        *) notify_args+=(--replace-id="$replace_id") ;;
      esac
    fi

    if notification_id=$(
      ${pkgs.coreutils}/bin/timeout 3 \
        ${pkgs.util-linux}/bin/runuser --user "$username" -- \
        ${pkgs.coreutils}/bin/env DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
        ${pkgs.libnotify}/bin/notify-send \
        "''${notify_args[@]}" \
        "$title" \
        "$message"
    ); then
      case "$notification_id" in
        "" | *[!0-9]*) exit 0 ;;
      esac
      {
        ${pkgs.util-linux}/bin/flock 9 || exit 1
        entry="$uid $notification_id"
        if [ ! -f ${lib.escapeShellArg notificationIdsFile} ] ||
          ! ${pkgs.gnugrep}/bin/grep -Fxq "$entry" ${lib.escapeShellArg notificationIdsFile}; then
          printf '%s\n' "$entry" >> ${lib.escapeShellArg notificationIdsFile}
        fi
      } 9>${lib.escapeShellArg "${notificationIdsFile}.lock"}
      printf '%s\n' "$notification_id"
    fi
  '';

  dismissNotificationsScript = pkgs.writeShellScript "dismiss-auto-suspend-notifications" ''
    set -u

    ids_file=${lib.escapeShellArg notificationIdsFile}
    pending_file="$ids_file.pending"

    {
      ${pkgs.util-linux}/bin/flock 9 || exit 1
      [ -s "$ids_file" ] || exit 0
      : > "$pending_file"

      while read -r uid notification_id; do
        case "$uid" in
          "" | *[!0-9]*) continue ;;
        esac
        case "$notification_id" in
          "" | *[!0-9]*) continue ;;
        esac

        username=$(${pkgs.coreutils}/bin/id -un "$uid" 2>/dev/null || true)
        if [ -z "$username" ] || [ ! -S "/run/user/$uid/bus" ]; then
          printf '%s %s\n' "$uid" "$notification_id" >> "$pending_file"
          continue
        fi

        if ! ${pkgs.coreutils}/bin/timeout 3 \
          ${pkgs.util-linux}/bin/runuser --user "$username" -- \
          ${pkgs.coreutils}/bin/env DBUS_SESSION_BUS_ADDRESS="unix:path=/run/user/$uid/bus" \
          ${pkgs.systemd}/bin/busctl --user call org.freedesktop.Notifications /org/freedesktop/Notifications org.freedesktop.Notifications CloseNotification u "$notification_id" \
          >/dev/null 2>&1; then
          printf '%s %s\n' "$uid" "$notification_id" >> "$pending_file"
        fi
      done < "$ids_file"

      if [ -s "$pending_file" ]; then
        ${pkgs.coreutils}/bin/mv "$pending_file" "$ids_file"
      else
        ${pkgs.coreutils}/bin/rm -f "$ids_file" "$pending_file"
      fi
    } 9>"$ids_file.lock"
  '';

  playToneScript = pkgs.writeShellScript "play-auto-suspend-tone" ''
    set -u

    sound_file="''${1:-${lib.optionalString (resolvedToneFile != null) resolvedToneFile}}"
    volume="''${2:-${toString cfg.hibernateTone.volume}}"
    username=${lib.escapeShellArg notificationUser}

    if [ -z "$sound_file" ] || [ ! -r "$sound_file" ]; then
      exit 0
    fi

    if ! ${pkgs.gawk}/bin/awk -v v="$volume" 'BEGIN { exit !(v + 0 > 0) }'; then
      exit 0
    fi

    uid=$(${pkgs.coreutils}/bin/id -u "$username" 2>/dev/null || true)
    if [ -z "$uid" ]; then
      exit 0
    fi

    if [ -S "/run/user/$uid/pipewire-0" ]; then
      ${pkgs.coreutils}/bin/timeout ${toString cfg.hibernateTone.timeoutSeconds} \
        ${pkgs.util-linux}/bin/runuser --user "$username" -- \
        ${pkgs.coreutils}/bin/env XDG_RUNTIME_DIR="/run/user/$uid" \
        ${pkgs.pipewire}/bin/pw-play \
        --media-role=Notification \
        --volume="$volume" \
        "$sound_file" >/dev/null 2>&1 || true
    elif [ -S "/run/user/$uid/pulse/native" ]; then
      pulse_volume=$(${pkgs.gawk}/bin/awk -v v="$volume" 'BEGIN {
        if (v < 0) v = 0;
        if (v > 1) v = 1;
        printf "%d", int(v * 65536 + 0.5)
      }')
      ${pkgs.coreutils}/bin/timeout ${toString cfg.hibernateTone.timeoutSeconds} \
        ${pkgs.util-linux}/bin/runuser --user "$username" -- \
        ${pkgs.coreutils}/bin/env XDG_RUNTIME_DIR="/run/user/$uid" \
        ${pkgs.pulseaudio}/bin/paplay \
        --volume="$pulse_volume" \
        "$sound_file" >/dev/null 2>&1 || true
    fi
  '';

  sshPromptEnabled = sshSessionLockCfg.enable;
  sshPromptUnit = lib.optionalString sshPromptEnabled "auto-suspend-ssh-prompt.service";

  # Runs outside auto-suspend-check.service, so checks keep running (and the
  # critical action stays possible) while SSH sessions have time to answer.
  sshPromptScript = pkgs.writeShellScript "auto-suspend-ssh-prompt" ''
    set -u

    confirm=${
      lib.getExe (
        pkgs.dev.johnrinehart.confirm-ssh-activity-before-suspend.override {
          promptTimeoutSeconds = cfg.sshPromptTimeoutSeconds;
        }
      )
    }
    status=0
    "$confirm" || status=$?

    # Exit 1 means activity; any other failure must not block suspend.
    result=idle
    if [ "$status" -eq 1 ]; then
      result=active
    elif [ "$status" -ne 0 ]; then
      echo "SSH prompt failed with status $status; treating sessions as idle"
    fi

    printf '%s %s\n' "$result" "$(${pkgs.coreutils}/bin/date +%s)" > /var/lib/auto-suspend/ssh-prompt
    ${pkgs.systemd}/bin/systemctl start --no-block auto-suspend-check.service
  '';

  sharedBatteryArgs = {
    inherit pkgs;
    inherit (cfg)
      lowLevel
      criticalLevel
      lowEnergyWh
      criticalEnergyWh
      criticalVoltage
      emergencyEnergyWh
      emergencyVoltage
      emergencyLevel
      notificationLevels
      sshActivityDeferSeconds
      predictive
      criticalRepeatSeconds
      eventCheckIntervalSeconds
      polling
      countdown
      ;
    inherit
      dismissNotificationsScript
      sendNotificationScript
      playToneScript
      sshPromptUnit
      powerStateFile
      ;
    hibernateTone = {
      inherit (cfg.hibernateTone) enable volume playOnLowAction;
      inherit resolvedSoundFile;
    };
  };
  resolvedSoundFile = resolvedToneFile;

  checkBatteryScript = import ./auto-suspend-check-battery.nix (
    sharedBatteryArgs // { mode = "check"; }
  );

  powerMonitorScript = import ./auto-suspend-check-battery.nix (
    sharedBatteryArgs // { mode = "monitor"; }
  );

  # Checks compare these stamps with their start time, so a check frozen by
  # sleep never acts on its pre-sleep battery snapshot.
  markSleepScript = pkgs.writeShellScript "auto-suspend-mark-sleep" ''
    ${pkgs.coreutils}/bin/mkdir -p /run/auto-suspend
    ${pkgs.coreutils}/bin/date +%s > /run/auto-suspend/last-sleep
    ${pkgs.coreutils}/bin/rm -f /run/auto-suspend/countdown.json /run/auto-suspend/next-poll-seconds
  '';
  markResumeScript = pkgs.writeShellScript "auto-suspend-mark-resume" ''
    ${pkgs.coreutils}/bin/mkdir -p /run/auto-suspend
    ${pkgs.coreutils}/bin/date +%s > /run/auto-suspend/last-resume
    # A drain rate or countdown across sleep is stale.
    ${pkgs.coreutils}/bin/rm -f \
      /run/auto-suspend/discharge-samples \
      /run/auto-suspend/power-samples \
      /run/auto-suspend/countdown.json \
      /run/auto-suspend/next-poll-seconds
    ${dismissNotificationsScript}
  '';

  countdownBreakpoints = map (s: s.secondsBeforeAction) cfg.countdown.notifications;
  maxCountdownBreakpoint =
    if countdownBreakpoints == [ ] then 0 else lib.foldl' lib.max 0 countdownBreakpoints;
in
{
  options.dev.johnrinehart.auto-suspend = {
    enable = lib.mkEnableOption "automatic battery-based suspend";

    lowLevel = lib.mkOption {
      type = lib.types.int;
      default = 15;
      description = ''
        Battery percentage at which to suspend (default: 15%).
        Internally converted to energy (Wh) based on battery capacity for more reliable detection.
        Also triggers when UPower reports 'low' capacity-level.
      '';
    };

    criticalLevel = lib.mkOption {
      type = lib.types.int;
      default = 10;
      description = ''
        Battery percentage at which to hibernate (default: 10%).
        Internally converted to energy (Wh) based on battery capacity for more reliable detection.
        Also triggers when UPower reports 'critical' capacity-level.
      '';
    };

    lowEnergyWh = lib.mkOption {
      type = lib.types.nullOr lib.types.number;
      default = null;
      description = ''
        Optional absolute energy floor (Wh) for the low-battery action.
        The effective low threshold is the larger of `lowLevel`% of
        `energy-full` and this floor, preventing a collapsed `energy-full`
        reading on a worn battery from dragging the cutoff down.
      '';
    };

    criticalEnergyWh = lib.mkOption {
      type = lib.types.nullOr lib.types.number;
      default = null;
      description = ''
        Optional absolute energy floor (Wh) for preemptive critical hibernation.
        The effective critical threshold is the larger of `criticalLevel`% of
        `energy-full` and this floor.
      '';
    };

    criticalVoltage = lib.mkOption {
      type = lib.types.nullOr lib.types.number;
      default = null;
      description = ''
        Optional pack voltage floor (V) while discharging. At or below this
        voltage, the system triggers critical hibernation without waiting for
        the SSH prompt or percentage thresholds.
      '';
    };

    emergencyEnergyWh = lib.mkOption {
      type = lib.types.nullOr lib.types.number;
      default = null;
      description = ''
        Optional hard energy floor (Wh) below `criticalEnergyWh`. At or below
        this floor, the system bypasses any remaining countdown delay, sends an
        urgent warning, plays the hibernate tone, and hibernates immediately.
      '';
    };

    emergencyVoltage = lib.mkOption {
      type = lib.types.nullOr lib.types.number;
      default = null;
      description = ''
        Optional hard pack voltage floor (V) below `criticalVoltage`. At or
        below this voltage, the system bypasses any remaining countdown delay
        and hibernates immediately.
      '';
    };

    emergencyLevel = lib.mkOption {
      type = lib.types.nullOr (lib.types.ints.between 0 100);
      default = null;
      description = ''
        Optional hard battery percentage floor below `criticalLevel`. At or
        below this level, the system bypasses any remaining countdown delay and
        hibernates immediately.
      '';
    };

    checkInterval = lib.mkOption {
      type = lib.types.str;
      default = "90s";
      description = ''
        Backup interval for battery checks (systemd timer format). While
        discharging, `auto-suspend-power-monitor` polls adaptively using
        `polling` and UPower events.
      '';
    };

    predictive = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Also act on the discharge rate and sustained power draw. Each check
          records the charge and power draw to project minutes left until
          `emptyPercent`.
        '';
      };

      emptyPercent = lib.mkOption {
        type = lib.types.ints.between 0 100;
        default = 5;
        description = ''
          Gauge reading at which the battery cuts out under load. Worn
          batteries sag under high draw and can shut down well above 0%.
        '';
      };

      lowMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 6;
        description = "Projected minutes left that trigger the low action (suspend-then-hibernate).";
      };

      criticalMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 3;
        description = "Projected minutes left that trigger the critical action, without the SSH prompt.";
      };

      windowSeconds = lib.mkOption {
        type = lib.types.ints.between 60 600;
        default = 120;
        description = ''
          Span of samples used for the drain rate. Estimates need at least
          45 s of samples; gaps over 5 min (sleep) restart the window.
        '';
      };
    };

    polling = {
      normalIntervalSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 30;
        description = ''
          Polling interval in seconds while discharging with ample charge
          remaining. No polling runs while charging or on AC power.
        '';
      };

      elevatedIntervalSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 5;
        description = ''
          Polling interval in seconds when battery intervention is projected
          soon (within `elevatedThresholdSeconds`, near energy or voltage
          floors, or at low battery).
        '';
      };

      countdownIntervalSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 1;
        description = ''
          Polling interval in seconds while approaching or running the
          pre-hibernate countdown notification sequence.
        '';
      };

      elevatedThresholdSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 300;
        description = ''
          Projected seconds until sleep or hibernate at or below which polling
          switches to `elevatedIntervalSeconds`.
        '';
      };

      countdownThresholdSeconds = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        description = ''
          Projected seconds until sleep or hibernate at or below which polling
          switches to `countdownIntervalSeconds`. Defaults to 15 seconds above
          the earliest countdown notification (minimum 75 seconds).
        '';
      };

      energyMarginWh = lib.mkOption {
        type = lib.types.number;
        default = 2.0;
        description = ''
          Energy margin in Wh above the effective critical threshold within
          which polling switches to `elevatedIntervalSeconds`.
        '';
      };

      voltageMarginV = lib.mkOption {
        type = lib.types.number;
        default = 0.4;
        description = ''
          Voltage margin in V above `criticalVoltage` within which polling
          switches to `elevatedIntervalSeconds`.
        '';
      };

      powerSmoothingWindowSeconds = lib.mkOption {
        type = lib.types.ints.between 5 120;
        default = 20;
        description = ''
          Rolling window in seconds used to smooth instantaneous battery power
          draw when projecting time to hibernate.
        '';
      };

      minPowerSustainedSeconds = lib.mkOption {
        type = lib.types.ints.between 0 120;
        default = 15;
        description = ''
          Minimum sample span in seconds before smoothed power draw triggers
          predictive actions. Short CPU spikes still accelerate polling
          immediately without causing false hibernation.
        '';
      };
    };

    countdown = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Send a configurable sequence of escalating notifications before
          preemptive hibernation (and optionally low-battery suspend).
        '';
      };

      applyToLowAction = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Also run the countdown notification sequence before low-battery
          `suspend-then-hibernate` once SSH checks allow sleep.
        '';
      };

      leadSeconds = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        description = ''
          Grace countdown duration in seconds when a sleep or hibernate
          threshold is crossed suddenly before approach notifications fired.
          Defaults to the largest `secondsBeforeAction` in `notifications`.
        '';
      };

      replacePrevious = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Replace the active countdown notification in place when advancing to
          a more urgent breakpoint.
        '';
      };

      cancelHysteresisSeconds = lib.mkOption {
        type = lib.types.ints.unsigned;
        default = 30;
        description = ''
          Extra seconds above `leadSeconds` that projected time to action must
          recover to before cancelling an active countdown.
        '';
      };

      cancelConfirmSeconds = lib.mkOption {
        type = lib.types.ints.unsigned;
        default = 5;
        description = ''
          Seconds the battery must remain above the recovery threshold before
          cancelling a countdown. Plugging in power cancels immediately.
        '';
      };

      notifyOnCancel = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Send a short low-urgency notification when reduced load cancels an
          active countdown.
        '';
      };

      notifications = lib.mkOption {
        type = lib.types.listOf (
          lib.types.submodule {
            options = {
              secondsBeforeAction = lib.mkOption {
                type = lib.types.ints.positive;
                description = "Seconds before hibernate or suspend when this notification fires.";
              };
              urgency = lib.mkOption {
                type = lib.types.enum [
                  "low"
                  "normal"
                  "critical"
                ];
                description = "libnotify urgency level for this countdown step.";
              };
              timeoutMs = lib.mkOption {
                type = lib.types.ints.unsigned;
                description = ''
                  How long this notification stays visible in milliseconds.
                  Set to 0 to keep it visible until replaced, dismissed, or resume.
                '';
              };
              title = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = ''
                  Optional notification title template supporting placeholders
                  `{seconds}`, `{action}`, `{action_title}`, `{percent}`,
                  `{energy}`, `{energy_full}`, `{power}`, `{voltage}`,
                  `{minutes_left}`, and `{reason}`.
                '';
              };
              message = lib.mkOption {
                type = lib.types.nullOr lib.types.str;
                default = null;
                description = ''
                  Optional notification body template using the same
                  placeholders as `title`.
                '';
              };
              playTone = lib.mkOption {
                type = lib.types.bool;
                default = false;
                description = "Also play the configured tone when this countdown step fires.";
              };
            };
          }
        );
        default = [
          {
            secondsBeforeAction = 60;
            urgency = "low";
            timeoutMs = 15000;
          }
          {
            secondsBeforeAction = 30;
            urgency = "normal";
            timeoutMs = 15000;
          }
          {
            secondsBeforeAction = 15;
            urgency = "normal";
            timeoutMs = 12000;
          }
          {
            secondsBeforeAction = 5;
            urgency = "critical";
            timeoutMs = 0;
          }
        ];
        description = ''
          Ordered list of visual countdown notifications. The length of this
          list sets the number of notifications, and each entry configures its
          time breakpoint, urgency, and active display duration.
        '';
      };
    };

    hibernateTone = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Play an audible tone right before preemptive hibernation.";
      };

      soundFile = lib.mkOption {
        type = lib.types.nullOr (
          lib.types.oneOf [
            lib.types.path
            lib.types.str
          ]
        );
        default = ./auto-suspend/sounds/goodbye-sweet-love.ogg;
        description = ''
          Path to the audio clip played on hibernation (WAV, OGG, FLAC, AIFF,
          or any format supported by `pw-play`). Set to `null` to synthesize a
          tone WAV at build time from `notes`.
        '';
      };

      volume = lib.mkOption {
        type = lib.types.number;
        default = 0.85;
        description = "Playback stream volume from 0.0 (silent) to 1.0 (full scale).";
      };

      timeoutSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 5;
        description = "Maximum seconds to wait for tone playback before proceeding with hibernation.";
      };

      playOnLowAction = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Also play the tone before low-battery `suspend-then-hibernate`.";
      };

      sampleRateHz = lib.mkOption {
        type = lib.types.ints.between 8000 192000;
        default = 48000;
        description = "Sample rate in Hz for the synthesized WAV tone when `soundFile` is null.";
      };

      notes = lib.mkOption {
        type = lib.types.listOf (
          lib.types.submodule {
            options = {
              frequencyHz = lib.mkOption {
                type = lib.types.number;
                description = "Starting note frequency in Hz.";
              };
              endFrequencyHz = lib.mkOption {
                type = lib.types.nullOr lib.types.number;
                default = null;
                description = "Optional ending frequency in Hz for a smooth logarithmic pitch glide.";
              };
              durationMs = lib.mkOption {
                type = lib.types.ints.positive;
                description = "Note duration in milliseconds.";
              };
              gapMs = lib.mkOption {
                type = lib.types.ints.unsigned;
                default = 0;
                description = "Silence after this note in milliseconds.";
              };
              purrHz = lib.mkOption {
                type = lib.types.number;
                default = 0.0;
                description = "Optional amplitude-modulation rate in Hz for a purring texture.";
              };
              purrDepth = lib.mkOption {
                type = lib.types.number;
                default = 0.0;
                description = "Amplitude-modulation depth from 0.0 to 1.0 when `purrHz` is positive.";
              };
            };
          }
        );
        default = [
          {
            frequencyHz = 210.0;
            endFrequencyHz = 78.0;
            durationMs = 850;
            gapMs = 0;
            purrHz = 26.0;
            purrDepth = 0.42;
          }
        ];
        description = "Sequence of notes or glides synthesized into the fallback hibernate tone WAV when `soundFile` is null.";
      };
    };

    criticalRepeatSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 180;
      description = ''
        After the critical action, how long a resumed system may run at
        critical charge before it hibernates again. Gives time to plug in.
      '';
    };

    eventCheckIntervalSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 15;
      description = ''
        Minimum spacing between battery checks started by UPower events in
        normal polling mode. Adaptive polling can tighten this spacing when
        intervention approaches.
      '';
    };

    sshPromptTimeoutSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 120;
      description = ''
        How long SSH sessions may answer before a low-battery suspend, when
        `dev.johnrinehart.sshSessionLock` is enabled. The prompt runs in its
        own unit: checks continue meanwhile, and the critical action never
        waits for it.
      '';
    };

    sshActivityDeferSeconds = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 600;
      description = ''
        How long SSH activity found by the prompt defers the low-battery
        suspend. The critical action ignores it.
      '';
    };

    notificationLevels = lib.mkOption {
      type = lib.types.listOf lib.types.int;
      default = [
        20
        15
        10
        5
      ];
      description = ''
        Battery percentage levels that send notifications (default: [20 15 10 5]).
        The module sends one notification for each level during a discharge cycle.
        Warnings require a current discharging state.
        It resets notified levels and dismisses warnings when charging starts.
        It also dismisses active battery warnings after the system resumes.
      '';
      example = [
        30
        20
        15
        10
        5
        3
        1
      ];
    };

  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.lowLevel > cfg.criticalLevel && cfg.criticalLevel > 1;
        message = "dev.johnrinehart.auto-suspend: lowLevel must exceed criticalLevel, and criticalLevel must exceed 1.";
      }
      {
        assertion = cfg.lowEnergyWh == null || cfg.lowEnergyWh > 0;
        message = "dev.johnrinehart.auto-suspend: lowEnergyWh must be positive when set.";
      }
      {
        assertion = cfg.criticalEnergyWh == null || cfg.criticalEnergyWh > 0;
        message = "dev.johnrinehart.auto-suspend: criticalEnergyWh must be positive when set.";
      }
      {
        assertion =
          cfg.lowEnergyWh == null || cfg.criticalEnergyWh == null || cfg.lowEnergyWh > cfg.criticalEnergyWh;
        message = "dev.johnrinehart.auto-suspend: lowEnergyWh must exceed criticalEnergyWh when both are set.";
      }
      {
        assertion = cfg.criticalVoltage == null || cfg.criticalVoltage > 0;
        message = "dev.johnrinehart.auto-suspend: criticalVoltage must be positive when set.";
      }
      {
        assertion = cfg.emergencyEnergyWh == null || cfg.emergencyEnergyWh > 0;
        message = "dev.johnrinehart.auto-suspend: emergencyEnergyWh must be positive when set.";
      }
      {
        assertion =
          cfg.emergencyEnergyWh == null
          || cfg.criticalEnergyWh == null
          || cfg.emergencyEnergyWh < cfg.criticalEnergyWh;
        message = "dev.johnrinehart.auto-suspend: emergencyEnergyWh must be lower than criticalEnergyWh when both are set.";
      }
      {
        assertion = cfg.emergencyVoltage == null || cfg.emergencyVoltage > 0;
        message = "dev.johnrinehart.auto-suspend: emergencyVoltage must be positive when set.";
      }
      {
        assertion =
          cfg.emergencyVoltage == null
          || cfg.criticalVoltage == null
          || cfg.emergencyVoltage < cfg.criticalVoltage;
        message = "dev.johnrinehart.auto-suspend: emergencyVoltage must be lower than criticalVoltage when both are set.";
      }
      {
        assertion = cfg.emergencyLevel == null || cfg.emergencyLevel < cfg.criticalLevel;
        message = "dev.johnrinehart.auto-suspend: emergencyLevel must be lower than criticalLevel when set.";
      }
      {
        assertion =
          cfg.polling.countdownIntervalSeconds <= cfg.polling.elevatedIntervalSeconds
          && cfg.polling.elevatedIntervalSeconds <= cfg.polling.normalIntervalSeconds;
        message = "dev.johnrinehart.auto-suspend: polling intervals must satisfy countdownIntervalSeconds <= elevatedIntervalSeconds <= normalIntervalSeconds.";
      }
      {
        assertion = cfg.polling.energyMarginWh >= 0 && cfg.polling.voltageMarginV >= 0;
        message = "dev.johnrinehart.auto-suspend: polling margins must be non-negative.";
      }
      {
        assertion =
          builtins.length (lib.unique countdownBreakpoints) == builtins.length countdownBreakpoints;
        message = "dev.johnrinehart.auto-suspend: countdown.notifications must use unique secondsBeforeAction breakpoints.";
      }
      {
        assertion =
          cfg.countdown.leadSeconds == null || cfg.countdown.leadSeconds >= maxCountdownBreakpoint;
        message = "dev.johnrinehart.auto-suspend: countdown.leadSeconds must be at least the largest secondsBeforeAction breakpoint.";
      }
      {
        assertion = cfg.hibernateTone.volume >= 0 && cfg.hibernateTone.volume <= 1;
        message = "dev.johnrinehart.auto-suspend: hibernateTone.volume must be between 0.0 and 1.0.";
      }
      {
        assertion =
          !cfg.hibernateTone.enable
          || cfg.hibernateTone.soundFile != null
          || (
            cfg.hibernateTone.notes != [ ]
            && lib.all (
              note:
              note.frequencyHz > 0
              && (note.endFrequencyHz == null || note.endFrequencyHz > 0)
              && note.purrHz >= 0
              && note.purrDepth >= 0
              && note.purrDepth <= 1
            ) cfg.hibernateTone.notes
          );
        message = "dev.johnrinehart.auto-suspend: hibernateTone.notes must be non-empty with valid frequencies and purr settings when synthesizing the tone.";
      }
    ];

    # UPower's own policy is the backstop if these checks fail to act. Its
    # defaults (warn at 20/5%, hybrid-sleep at 2%) act too late for worn
    # batteries that cut out early under load. Keep low > critical > action,
    # as UPower expects.
    services.upower = {
      enable = true;
      percentageLow = lib.mkDefault cfg.lowLevel;
      percentageCritical = lib.mkDefault cfg.criticalLevel;
      percentageAction = lib.mkDefault (lib.max 1 (cfg.criticalLevel - 5));
      # Hibernate powers off after writing the image; HybridSleep would keep
      # draining the battery in suspend. Hosts that cannot hibernate get
      # UPower's PowerOff fallback either way.
      criticalPowerAction = lib.mkDefault "Hibernate";
    };

    # Create state directory
    systemd.tmpfiles.rules = [
      "d /var/lib/auto-suspend 0755 root root -"
    ];

    # Systemd service to check battery
    systemd.services.auto-suspend-check = {
      description = "Check battery level and auto-suspend if needed";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${checkBatteryScript}";
        # Run as root to access systemctl suspend
        User = "root";
      };
    };

    systemd.services.auto-suspend-ssh-prompt = lib.mkIf sshPromptEnabled {
      description = "Ask SSH sessions before a low-battery suspend";
      serviceConfig = {
        # Simple, so `systemctl is-active` reports a running prompt.
        Type = "simple";
        ExecStart = "${sshPromptScript}";
      };
    };

    # React to charging immediately and poll adaptively while discharging.
    systemd.services.auto-suspend-power-monitor = {
      description = "Adaptively monitor battery state, warn before hibernation, and dismiss warnings on AC";
      wantedBy = [ "multi-user.target" ];
      after = [ "upower.service" ];
      wants = [ "upower.service" ];
      serviceConfig = {
        Type = "simple";
        RuntimeDirectory = "auto-suspend";
        # Discharge samples, countdown state, and sleep stamps outlive monitor restarts.
        RuntimeDirectoryPreserve = "yes";
        ExecStart = "${powerMonitorScript}";
        Restart = "always";
        RestartSec = "5s";
      };
    };

    # Record sleep and resume for the checks. Keep the warning visible during
    # sleep entry, then dismiss it after resume.
    systemd.services.auto-suspend-notification = {
      description = "Mark sleep and resume for auto-suspend; dismiss battery warnings after resume";
      wantedBy = [ "sleep.target" ];
      partOf = [ "sleep.target" ];
      before = [ "sleep.target" ];
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${markSleepScript}";
        ExecStop = "${markResumeScript}";
        RemainAfterExit = true;
      };
    };

    # Timer to run the check periodically
    systemd.timers.auto-suspend-check = {
      description = "Timer for battery auto-suspend check";
      wantedBy = [ "timers.target" ];
      timerConfig = {
        OnBootSec = "1min";
        OnUnitActiveSec = cfg.checkInterval;
        Unit = "auto-suspend-check.service";
      };
    };
  };
}
