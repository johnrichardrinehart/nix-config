{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.auto-suspend;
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

    runtime_dir="/run/user/$uid"
    if [ ! -S "$runtime_dir/pipewire-0" ] && [ ! -S "$runtime_dir/pulse/native" ]; then
      exit 0
    fi

    play_args=(
      ${pkgs.python3}/bin/python3
      ${./auto-suspend/play_tone.py}
      "$sound_file"
      --volume "$volume"
      --timeout ${toString cfg.hibernateTone.timeoutSeconds}
      ${if cfg.hibernateTone.forceSpeakers then "--force-speakers" else "--no-force-speakers"}
      ${if cfg.hibernateTone.unmute then "--unmute" else "--no-unmute"}
      --runtime-dir "$runtime_dir"
      --pactl ${pkgs.pulseaudio}/bin/pactl
      --pw-play ${pkgs.pipewire}/bin/pw-play
      --paplay ${pkgs.pulseaudio}/bin/paplay
    )
    ${lib.optionalString (cfg.hibernateTone.sinkName != null) ''
      play_args+=(--sink ${lib.escapeShellArg cfg.hibernateTone.sinkName})
    ''}
    ${lib.optionalString (cfg.hibernateTone.portName != null) ''
      play_args+=(--port ${lib.escapeShellArg cfg.hibernateTone.portName})
    ''}

    if [ "$(${pkgs.coreutils}/bin/id -u)" = "$uid" ]; then
      ${pkgs.coreutils}/bin/env XDG_RUNTIME_DIR="$runtime_dir" \
        "''${play_args[@]}" >/dev/null 2>&1 || true
    else
      ${pkgs.util-linux}/bin/runuser --user "$username" -- \
        ${pkgs.coreutils}/bin/env XDG_RUNTIME_DIR="$runtime_dir" \
        "''${play_args[@]}" >/dev/null 2>&1 || true
    fi
  '';

  sharedBatteryArgs = {
    inherit pkgs;
    inherit (cfg)
      hibernateLevel
      emergencyLevel
      reserveGuardCells
      notificationLevels
      profileStateFile
      repeatSeconds
      eventCheckIntervalSeconds
      countdown
      ;
    predictive = {
      inherit (cfg.predictive) enable hibernateMinutes windowSeconds;
    };
    polling = {
      inherit (cfg.polling)
        normalIntervalSeconds
        elevatedIntervalSeconds
        countdownIntervalSeconds
        elevatedThresholdSeconds
        countdownThresholdSeconds
        percentMargin
        powerSmoothingWindowSeconds
        minPowerSustainedSeconds
        ;
    };
    inherit
      dismissNotificationsScript
      sendNotificationScript
      playToneScript
      powerStateFile
      ;
    hibernateTone = {
      inherit (cfg.hibernateTone) enable volume;
      resolvedSoundFile = resolvedToneFile;
    };
  };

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
      /run/auto-suspend/reserve.json \
      /run/auto-suspend/countdown.json \
      /run/auto-suspend/next-poll-seconds
    ${dismissNotificationsScript}
  '';

  countdownBreakpoints = map (s: s.secondsBeforeAction) cfg.countdown.notifications;
  maxCountdownBreakpoint =
    if countdownBreakpoints == [ ] then 0 else lib.foldl' lib.max 0 countdownBreakpoints;
in
{
  imports = [
    (lib.mkRemovedOptionModule [ "dev" "johnrinehart" "auto-suspend" "hibernateEnergyWh" ]
      "Configure percentages with hibernateLevel; battery-profiler derives the usable energy curve automatically."
    )
    (lib.mkRemovedOptionModule [ "dev" "johnrinehart" "auto-suspend" "hibernateVoltage" ]
      "Configure percentages with hibernateLevel; battery-profiler derives voltage sag headroom automatically."
    )
    (lib.mkRemovedOptionModule [ "dev" "johnrinehart" "auto-suspend" "emergencyEnergyWh" ]
      "Configure percentages with emergencyLevel; battery-profiler derives the cutoff floor automatically."
    )
    (lib.mkRemovedOptionModule [ "dev" "johnrinehart" "auto-suspend" "emergencyVoltage" ]
      "Configure percentages with emergencyLevel; battery-profiler derives the cutoff voltage automatically."
    )
    (lib.mkRemovedOptionModule [ "dev" "johnrinehart" "auto-suspend" "predictive" "emptyPercent" ]
      "Calibrated 0% represents expected hardware cutoff; predictive hibernation always projects time to 0%."
    )
    (lib.mkRemovedOptionModule [
      "dev"
      "johnrinehart"
      "auto-suspend"
      "polling"
      "energyMarginWh"
    ] "Use dev.johnrinehart.auto-suspend.polling.percentMargin instead.")
    (lib.mkRemovedOptionModule [
      "dev"
      "johnrinehart"
      "auto-suspend"
      "polling"
      "voltageMarginV"
    ] "Use dev.johnrinehart.auto-suspend.polling.percentMargin instead.")
  ];

  options.dev.johnrinehart.auto-suspend = {
    enable = lib.mkEnableOption "automatic battery-based preemptive hibernation";

    hibernateLevel = lib.mkOption {
      type = lib.types.ints.between 2 90;
      default = 10;
      description = ''
        Calibrated battery percentage at which to preemptively hibernate
        (default: 10%). Also triggers when UPower reports `critical`
        capacity-level.
      '';
    };

    emergencyLevel = lib.mkOption {
      type = lib.types.nullOr (lib.types.ints.between 0 100);
      default = 4;
      description = ''
        Calibrated battery percentage floor below `hibernateLevel` (default: 4%).
        At or below this level, the system bypasses remaining countdown time and
        active sleep inhibitors, plays the hibernate tone, and hibernates
        immediately.
      '';
    };

    reserveGuardCells = lib.mkOption {
      type = lib.types.nullOr lib.types.ints.positive;
      default = null;
      description = ''
        Set the number of series cells to enable the Li-ion reserve guard.
        It checks sustained low voltage and remaining charge against design capacity.
        Severe voltage sag (<= 3.15 V/cell) arms regardless of reported charge and
        hibernates after 10 seconds to stay ahead of BMS cutoff.
        It does not change the displayed percentage.
        After 30 seconds of low reserve, the guard gives a one-minute warning.
        If the risk persists, it overrides inhibitors and the normal countdown.
        On AC, the battery must also lose charge.
      '';
    };
    profileStateFile = lib.mkOption {
      type = lib.types.str;
      default = "/run/battery-profile/state.json";
      description = ''
        Runtime state JSON published by `battery-profiler`. When present and
        fresh, all percentage and time-remaining checks use its calibrated
        values instead of raw firmware capacity.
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
          Use the shortest forecast from charge loss, sustained power draw and the battery profiler for safety.
          Notifications show the profiler's time to empty when available.
        '';
      };

      hibernateMinutes = lib.mkOption {
        type = lib.types.ints.positive;
        default = 3;
        description = "Projected minutes left until 0% that trigger preemptive hibernation.";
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
          Polling interval in seconds when preemptive hibernation is projected
          soon (within `elevatedThresholdSeconds` or `percentMargin` of
          `hibernateLevel`).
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
        default = 420;
        description = ''
          Projected seconds until hibernate at or below which polling switches
          to `elevatedIntervalSeconds`.
        '';
      };

      countdownThresholdSeconds = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        description = ''
          Projected seconds until hibernate at or below which polling switches
          to `countdownIntervalSeconds`. Defaults to 15 seconds above
          `countdown.leadSeconds` (minimum 75 seconds).
        '';
      };

      percentMargin = lib.mkOption {
        type = lib.types.number;
        default = 5;
        description = ''
          Calibrated percentage margin above `hibernateLevel` within which
          polling switches to `elevatedIntervalSeconds`.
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
          predictive hibernation. Short CPU spikes still accelerate polling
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
          preemptive hibernation.
        '';
      };

      leadSeconds = lib.mkOption {
        type = lib.types.nullOr lib.types.ints.positive;
        default = null;
        description = ''
          Minimum warning countdown duration in seconds before non-emergency
          preemptive hibernation. Applies when a hibernate threshold is crossed
          suddenly and when load accelerates after approach notifications start.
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
          Extra seconds above `leadSeconds` that projected time to hibernate
          must recover to before cancelling an active countdown.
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
                description = "Seconds before hibernate when this notification fires.";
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
                  `{seconds}`, `{remaining}`, `{action}`, `{action_title}`,
                  `{percent}`, `{energy}`, `{energy_full}`, `{power}`,
                  `{voltage}`, `{minutes_left}`, and `{reason}`.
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
            secondsBeforeAction = 300;
            urgency = "low";
            timeoutMs = 15000;
          }
          {
            secondsBeforeAction = 180;
            urgency = "low";
            timeoutMs = 15000;
          }
          {
            secondsBeforeAction = 120;
            urgency = "low";
            timeoutMs = 15000;
          }
          {
            secondsBeforeAction = 60;
            urgency = "normal";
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
        description = "Play an audible clip or tone right before preemptive hibernation.";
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
        default = 0.5;
        description = ''
          Target playback volume from 0.0 (silent) to 1.0 (full scale).
          When `unmute` is enabled, this sets the target sink volume for
          playback and restores the prior sink volume afterward.
        '';
      };

      forceSpeakers = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Route playback to the built-in speaker sink and speaker port.
          Restores any changed card profile and active sink port afterward.
        '';
      };

      unmute = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Unmute the target sink and set its volume to `volume` during
          playback. Restores the prior mute state and volume afterward.
        '';
      };

      sinkName = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Optional PipeWire or PulseAudio sink name for tone playback.
          When null, `forceSpeakers` auto-detects the built-in speaker sink.
        '';
      };

      portName = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        description = ''
          Optional sink port name to activate during playback, such as
          `analog-output-speaker`. When null, `forceSpeakers` selects the
          speaker port automatically.
        '';
      };

      timeoutSeconds = lib.mkOption {
        type = lib.types.ints.positive;
        default = 5;
        description = "Maximum seconds to wait for tone playback before proceeding with hibernation.";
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

    repeatSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 180;
      description = ''
        After preemptive hibernation, how long a resumed system may run below
        hibernate thresholds before hibernating again. Gives time to plug in.
      '';
    };

    eventCheckIntervalSeconds = lib.mkOption {
      type = lib.types.ints.positive;
      default = 15;
      description = ''
        Minimum spacing between battery checks started by UPower events in
        normal polling mode. Adaptive polling tightens this spacing when
        hibernation approaches.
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
        Battery percentage levels that send informational notifications.
        The module sends one notification for each level during a discharge cycle.
        Warnings require a current discharging state and reset on charging or resume.
      '';
      example = [
        45
        40
        35
        30
        25
        20
      ];
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.emergencyLevel == null || cfg.emergencyLevel < cfg.hibernateLevel;
        message = "dev.johnrinehart.auto-suspend: emergencyLevel must be lower than hibernateLevel when set.";
      }
      {
        assertion =
          cfg.polling.countdownIntervalSeconds <= cfg.polling.elevatedIntervalSeconds
          && cfg.polling.elevatedIntervalSeconds <= cfg.polling.normalIntervalSeconds;
        message = "dev.johnrinehart.auto-suspend: polling intervals must satisfy countdownIntervalSeconds <= elevatedIntervalSeconds <= normalIntervalSeconds.";
      }
      {
        assertion = cfg.polling.percentMargin >= 0;
        message = "dev.johnrinehart.auto-suspend: polling.percentMargin must be non-negative.";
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

    dev.johnrinehart.battery-profiler.enable = lib.mkDefault true;

    # UPower's own policy is the backstop if these checks fail to act. Keep
    # low > critical > action, as UPower expects.
    services.upower = {
      enable = true;
      percentageLow = lib.mkDefault (lib.min 95 (cfg.hibernateLevel + 10));
      percentageCritical = lib.mkDefault cfg.hibernateLevel;
      percentageAction = lib.mkDefault (lib.max 1 (cfg.hibernateLevel - 5));
      criticalPowerAction = lib.mkDefault "Hibernate";
    };

    systemd.tmpfiles.rules = [
      "d /var/lib/auto-suspend 0755 root root -"
    ];

    systemd.services.auto-suspend-check = {
      description = "Check battery level and preemptively hibernate if needed";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${checkBatteryScript}";
        User = "root";
      };
    };

    # React to charging immediately and poll adaptively while discharging.
    systemd.services.auto-suspend-power-monitor = {
      description = "Adaptively monitor battery state, warn before hibernation, and dismiss warnings on AC";
      wantedBy = [ "multi-user.target" ];
      after = [
        "upower.service"
        "battery-profiler.service"
      ];
      wants = [
        "upower.service"
        "battery-profiler.service"
      ];
      serviceConfig = {
        Type = "simple";
        RuntimeDirectory = "auto-suspend";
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
