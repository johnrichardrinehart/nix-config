{
  inputs,
  lib,
  pkgs,
}:
let
  mockUpower = pkgs.writeShellScriptBin "upower" ''
        set -euo pipefail

        case "$1" in
          -e)
            echo /org/freedesktop/UPower/devices/battery_BAT1
            ;;
          -i)
            count=0
            if [ -f "$TEST_UPOWER_COUNTER" ]; then
              count=$(${pkgs.coreutils}/bin/cat "$TEST_UPOWER_COUNTER")
            fi
            count=$((count + 1))
            echo "$count" > "$TEST_UPOWER_COUNTER"

            state=discharging
            if [ "$TEST_POWER_MODE" = "charging" ]; then
              state=charging
            elif [ "$TEST_POWER_MODE" = "transition" ] && [ "$count" -gt 1 ]; then
              state=charging
            fi

            percent="''${TEST_PERCENT:-29}"
            energy="''${TEST_ENERGY:-$percent}"
            energy_full="''${TEST_ENERGY_FULL:-100}"
            cat <<EOF
      state:               $state
      percentage:          $percent%
      energy:              $energy Wh
      energy-full:         $energy_full Wh
      capacity-level:      Normal
    EOF
            if [ -n "''${TEST_VOLTAGE:-}" ]; then
              echo "  voltage:             $TEST_VOLTAGE V"
            fi
            if [ -n "''${TEST_ENERGY_RATE:-}" ]; then
              echo "  energy-rate:         $TEST_ENERGY_RATE W"
            fi
            ;;
          *)
            exit 1
            ;;
        esac
  '';
  mockSystemd = pkgs.writeShellScriptBin "systemctl" ''
    printf 'systemctl %s\n' "$*" >> "$TEST_LOG"
    if [ "$1" = "is-active" ]; then
      [ "''${TEST_UNIT_ACTIVE:-0}" = 1 ]
      exit
    fi
    if [ "$1" = "$TEST_SLEEP_IN_PROGRESS_VERB" ]; then
      echo "Call to $1 failed: Action suspend-then-hibernate already in progress, refusing requested $1 operation." >&2
      exit 1
    fi
    case " $TEST_FAILING_VERBS " in
      *" $1 "*)
        echo "Call to $1 failed: Sleep verb not supported" >&2
        exit 1
        ;;
    esac
  '';
  mockLoginctl = pkgs.writeShellScriptBin "loginctl" ''
    case "$1" in
      list-sessions)
        printf '%s\n' "$TEST_LOGINCTL_SESSIONS"
        ;;
      show-session)
        session_id="$2"
        eval "printf '%s\n' \"\''${TEST_SESSION_PROPS_$session_id:-}\""
        ;;
      *)
        exit 1
        ;;
    esac
  '';
  mockBusctl = pkgs.writeShellScriptBin "busctl" ''
    count=0
    if [ -f "$TEST_BUSCTL_COUNTER" ]; then
      count=$(${pkgs.coreutils}/bin/cat "$TEST_BUSCTL_COUNTER")
    fi
    count=$((count + 1))
    echo "$count" > "$TEST_BUSCTL_COUNTER"
    if [ "$count" -le "''${TEST_INHIBIT_POLLS:-0}" ]; then
      printf 's "%s"\n' "''${TEST_INHIBIT_LOCKS:-sleep}"
    else
      printf 's ""\n'
    fi
  '';
  mockPgrep = pkgs.writeShellScriptBin "pgrep" ''
    count=0
    if [ -f "$TEST_PGREP_COUNTER" ]; then
      count=$(${pkgs.coreutils}/bin/cat "$TEST_PGREP_COUNTER")
    fi
    count=$((count + 1))
    echo "$count" > "$TEST_PGREP_COUNTER"
    if [ -n "''${TEST_LOCKER_ACTIVE_UNTIL:-}" ] && [ "$count" -gt "$TEST_LOCKER_ACTIVE_UNTIL" ]; then
      exit 1
    fi
    exit 0
  '';
  mockNotifySend = pkgs.writeShellScriptBin "notify-send" ''
    printf 'notify-send %s\n' "$*" >> "$TEST_LOG"
  '';
  testPkgs = pkgs // {
    upower = mockUpower;
    systemd = pkgs.symlinkJoin {
      name = "mock-systemd";
      paths = [
        mockSystemd
        mockLoginctl
        mockBusctl
      ];
    };
  };
  dismissNotificationsScript = pkgs.writeShellScript "dismiss-test-notifications" ''
    echo dismiss >> "$TEST_LOG"
  '';
  sendNotificationScript = pkgs.writeShellScript "send-test-notification" ''
    printf 'notify %s\n' "$*" >> "$TEST_LOG"
    if [ "''${TEST_PRINT_NOTIFY_ID:-0}" = 1 ]; then
      echo 42
    fi
  '';
  playToneScript = pkgs.writeShellScript "play-test-tone" ''
    printf 'tone %s\n' "$*" >> "$TEST_LOG"
  '';
  noCountdown = {
    enable = false;
    applyToLowAction = false;
    leadSeconds = null;
    replacePrevious = true;
    cancelHysteresisSeconds = 30;
    cancelConfirmSeconds = 5;
    notifyOnCancel = true;
    notifications = [ ];
  };
  checkBatteryScript = import ../../nixos-modules/auto-suspend-check-battery.nix {
    pkgs = testPkgs;
    lowLevel = 20;
    criticalLevel = 10;
    notificationLevels = [ 30 ];
    countdown = noCountdown;
    inherit dismissNotificationsScript sendNotificationScript;
  };
  checkBatteryWithPromptScript = import ../../nixos-modules/auto-suspend-check-battery.nix {
    pkgs = testPkgs;
    lowLevel = 20;
    criticalLevel = 10;
    notificationLevels = [ 30 ];
    sshPromptUnit = "auto-suspend-ssh-prompt.service";
    countdown = noCountdown;
    inherit dismissNotificationsScript sendNotificationScript;
  };
  checkBatteryWithFloorsScript = import ../../nixos-modules/auto-suspend-check-battery.nix {
    pkgs = testPkgs;
    lowLevel = 30;
    criticalLevel = 20;
    lowEnergyWh = 13.0;
    criticalEnergyWh = 9.0;
    criticalVoltage = 12.4;
    notificationLevels = [ 30 ];
    sshPromptUnit = "auto-suspend-ssh-prompt.service";
    countdown = noCountdown;
    inherit dismissNotificationsScript sendNotificationScript;
  };
  checkBatteryCountdownScript = import ../../nixos-modules/auto-suspend-check-battery.nix {
    pkgs = testPkgs;
    lowLevel = 30;
    criticalLevel = 20;
    lowEnergyWh = 13.0;
    criticalEnergyWh = 9.0;
    criticalVoltage = 12.4;
    emergencyEnergyWh = 8.2;
    emergencyVoltage = 12.0;
    notificationLevels = [ 30 ];
    hibernateTone = {
      enable = true;
      volume = 0.7;
      playOnLowAction = false;
      resolvedSoundFile = "/fake/hibernate.wav";
    };
    inherit dismissNotificationsScript sendNotificationScript playToneScript;
  };
  confirmSshScript = pkgs.callPackage ../../packages/confirm-ssh-activity-before-suspend.nix {
    pollIntervalSeconds = 1;
    promptTimeoutSeconds = 2;
    inherit (testPkgs) systemd;
  };
  suspendIfNoActiveSshScript = pkgs.callPackage ../../packages/suspend-if-no-active-ssh.nix {
    lockerProcessName = "hyprlock";
    sleepInhibitPollIntervalSeconds = 1;
    libnotify = mockNotifySend;
    procps = mockPgrep;
    inherit (testPkgs) systemd;
  };
  handlePowerStateScript = import ../../nixos-modules/auto-suspend-handle-power-state.nix {
    pkgs = testPkgs;
    inherit dismissNotificationsScript;
  };
  evaluated = lib.nixosSystem {
    specialArgs = { inherit inputs; };
    modules = [
      (import ../../nixos-modules { inherit inputs lib; })
      {
        nixpkgs.hostPlatform = "x86_64-linux";
        nixpkgs.overlays = [ (import ../../overlays inputs).default ];
        system.stateVersion = "24.05";
        dev.johnrinehart.auto-suspend.enable = true;
      }
    ];
  };
  evaluatedCustom = lib.nixosSystem {
    specialArgs = { inherit inputs; };
    modules = [
      (import ../../nixos-modules { inherit inputs lib; })
      {
        nixpkgs.hostPlatform = "x86_64-linux";
        nixpkgs.overlays = [ (import ../../overlays inputs).default ];
        system.stateVersion = "24.05";
        dev.johnrinehart.auto-suspend = {
          enable = true;
          polling = {
            normalIntervalSeconds = 45;
            elevatedIntervalSeconds = 4;
            countdownIntervalSeconds = 1;
          };
          countdown = {
            enable = true;
            leadSeconds = 60;
            notifications = [
              {
                secondsBeforeAction = 60;
                urgency = "low";
                timeoutMs = 10000;
              }
              {
                secondsBeforeAction = 20;
                urgency = "normal";
                timeoutMs = 10000;
              }
              {
                secondsBeforeAction = 5;
                urgency = "critical";
                timeoutMs = 0;
              }
            ];
          };
          hibernateTone = {
            enable = true;
            soundFile = null;
            volume = 0.5;
            notes = [
              {
                frequencyHz = 210.0;
                endFrequencyHz = 78.0;
                durationMs = 850;
                gapMs = 0;
                purrHz = 26.0;
                purrDepth = 0.42;
              }
            ];
          };
        };
      }
    ];
  };
  monitorService = evaluated.config.systemd.services.auto-suspend-power-monitor;
  defaultAutoSuspendCfg = evaluated.config.dev.johnrinehart.auto-suspend;
  customAutoSuspendCfg = evaluatedCustom.config.dev.johnrinehart.auto-suspend;
  defaultToneSpec = pkgs.writeText "default-tone-spec.json" (
    builtins.toJSON {
      inherit (defaultAutoSuspendCfg.hibernateTone) sampleRateHz notes;
    }
  );
  defaultToneWav = pkgs.runCommand "test-default-hibernate-tone.wav" { } ''
    ${pkgs.python3}/bin/python3 ${../../nixos-modules/auto-suspend/generate_tone.py} ${defaultToneSpec} "$out"
  '';
in
assert builtins.elem "multi-user.target" monitorService.wantedBy;
assert monitorService.serviceConfig.Restart == "always";
# UPower's backstop follows the module levels (defaults 15/10).
assert evaluated.config.services.upower.percentageLow == 15;
assert evaluated.config.services.upower.percentageCritical == 10;
assert evaluated.config.services.upower.percentageAction == 5;
assert evaluated.config.services.upower.criticalPowerAction == "Hibernate";
# Default countdown spans 60s..5s with elevating priority and enabled hibernate tone.
assert defaultAutoSuspendCfg.countdown.enable;
assert builtins.length defaultAutoSuspendCfg.countdown.notifications == 4;
assert (builtins.head defaultAutoSuspendCfg.countdown.notifications).secondsBeforeAction == 60;
assert (builtins.head defaultAutoSuspendCfg.countdown.notifications).urgency == "low";
assert (lib.last defaultAutoSuspendCfg.countdown.notifications).secondsBeforeAction == 5;
assert (lib.last defaultAutoSuspendCfg.countdown.notifications).urgency == "critical";
assert defaultAutoSuspendCfg.hibernateTone.enable;
assert defaultAutoSuspendCfg.polling.countdownIntervalSeconds == 1;
assert defaultAutoSuspendCfg.polling.elevatedIntervalSeconds == 5;
# Custom module options evaluate cleanly.
assert builtins.length customAutoSuspendCfg.countdown.notifications == 3;
assert customAutoSuspendCfg.hibernateTone.volume == 0.5;
assert customAutoSuspendCfg.polling.normalIntervalSeconds == 45;
pkgs.runCommand "auto-suspend-module" { } ''
    export AUTO_SUSPEND_STATE_DIR="$TMPDIR/state"
    export AUTO_SUSPEND_POWER_STATE_FILE="$TMPDIR/power-state"
    export AUTO_SUSPEND_RUNTIME_DIR="$TMPDIR/run"
    export TEST_LOG="$TMPDIR/actions"
    export TEST_UPOWER_COUNTER="$TMPDIR/upower-counter"

    # `! cmd` never fails under `set -e`; this does.
    refute() {
      if "$@"; then
        echo "unexpected success: $*" >&2
        exit 1
      fi
    }

    reset_test() {
      rm -rf "$AUTO_SUSPEND_STATE_DIR" "$AUTO_SUSPEND_RUNTIME_DIR"
      mkdir -p "$AUTO_SUSPEND_STATE_DIR"
      rm -f "$AUTO_SUSPEND_POWER_STATE_FILE" "$TEST_UPOWER_COUNTER"
      : > "$TEST_LOG"
      unset TEST_PERCENT TEST_ENERGY TEST_ENERGY_FULL TEST_VOLTAGE TEST_ENERGY_RATE TEST_UNIT_ACTIVE TEST_PRINT_NOTIFY_ID AUTO_SUSPEND_NOW
      export TEST_FAILING_VERBS="" TEST_SLEEP_IN_PROGRESS_VERB=""
    }

    # Run Python unit tests for adaptive polling, countdown state machine, sysfs parsing, and tone synthesis.
    export PYTHONDONTWRITEBYTECODE=1
    ${pkgs.python3}/bin/python3 -m unittest discover -s ${../../nixos-modules/auto-suspend} -p 'test_*.py' -v

    # Verify default OGG sound clip and synthesized fallback WAV artifact.
    test -r ${defaultAutoSuspendCfg.hibernateTone.soundFile}
    ${pkgs.python3}/bin/python3 -c '
  import wave
  from pathlib import Path
  ogg = Path("${defaultAutoSuspendCfg.hibernateTone.soundFile}").read_bytes()
  assert ogg.startswith(b"OggS"), "expected Ogg container header"
  assert len(ogg) > 5000
  with wave.open("${defaultToneWav}", "rb") as wf:
      assert wf.getnchannels() == 1
      assert wf.getsampwidth() == 2
      assert wf.getframerate() == 48000
      assert wf.getnframes() > 20000
  '

    reset_test
    export TEST_POWER_MODE=charging
    ${checkBatteryScript}
    grep -Fx dismiss "$TEST_LOG"
    refute grep -q '^notify ' "$TEST_LOG"
    refute grep -q '^systemctl ' "$TEST_LOG"

    reset_test
    export TEST_POWER_MODE=transition
    ${checkBatteryScript}
    grep -Fx dismiss "$TEST_LOG"
    refute grep -q '^notify ' "$TEST_LOG"
    refute grep -q '^systemctl ' "$TEST_LOG"

    reset_test
    export TEST_POWER_MODE=discharging
    ${checkBatteryScript}
    grep -Fx 'notify Low Battery Battery at 29%. Please plug in charger. normal' "$TEST_LOG"
    refute grep -q '^dismiss$' "$TEST_LOG"
    refute grep -q '^systemctl ' "$TEST_LOG"

    reset_test
    touch "$AUTO_SUSPEND_STATE_DIR/last-action" "$AUTO_SUSPEND_STATE_DIR/notified-levels"
    export TEST_POWER_MODE=charging
    ${handlePowerStateScript}
    grep -Fx 'systemctl stop auto-suspend-check.service' "$TEST_LOG"
    grep -Fx dismiss "$TEST_LOG"
    test ! -e "$AUTO_SUSPEND_STATE_DIR/last-action"
    test ! -e "$AUTO_SUSPEND_STATE_DIR/notified-levels"

    : > "$TEST_LOG"
    ${handlePowerStateScript}
    test ! -s "$TEST_LOG"

    reset_test
    touch "$AUTO_SUSPEND_STATE_DIR/last-action" "$AUTO_SUSPEND_STATE_DIR/notified-levels"
    rm -f "$AUTO_SUSPEND_POWER_STATE_FILE.last-check"
    export TEST_POWER_MODE=discharging
    ${handlePowerStateScript}
    test -e "$AUTO_SUSPEND_STATE_DIR/last-action"
    test -e "$AUTO_SUSPEND_STATE_DIR/notified-levels"
    # Battery updates while discharging start a check...
    grep -Fx 'systemctl start --no-block auto-suspend-check.service' "$TEST_LOG"
    refute grep -q -e '^dismiss$' -e '^systemctl stop' "$TEST_LOG"

    # ...but no more often than eventCheckIntervalSeconds.
    : > "$TEST_LOG"
    ${handlePowerStateScript}
    test ! -s "$TEST_LOG"

    # Low level with SSH sessions: start the prompt unit and return at once.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=19
    ${checkBatteryWithPromptScript}
    grep -Fx 'systemctl start --no-block auto-suspend-ssh-prompt.service' "$TEST_LOG"
    refute grep -qx 'systemctl \(suspend\|suspend-then-hibernate\|hibernate\)' "$TEST_LOG"
    test ! -e "$AUTO_SUSPEND_STATE_DIR/last-action"

    # A running prompt is not restarted, and does not block the check.
    : > "$TEST_LOG"
    export TEST_UNIT_ACTIVE=1
    ${checkBatteryWithPromptScript}
    refute grep -q '^systemctl start' "$TEST_LOG"

    # Fresh activity defers the low action.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=19
    echo "active $(date +%s)" > "$AUTO_SUSPEND_STATE_DIR/ssh-prompt"
    ${checkBatteryWithPromptScript}
    refute grep -q '^systemctl start' "$TEST_LOG"
    refute grep -q 'suspend-then-hibernate' "$TEST_LOG"

    # An idle answer lets the low action proceed and is consumed.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=19
    echo "idle $(date +%s)" > "$AUTO_SUSPEND_STATE_DIR/ssh-prompt"
    ${checkBatteryWithPromptScript}
    grep -Fx 'systemctl suspend-then-hibernate' "$TEST_LOG"
    test ! -e "$AUTO_SUSPEND_STATE_DIR/ssh-prompt"

    # Critical stops a pending prompt and acts without waiting.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=9 TEST_UNIT_ACTIVE=1
    ${checkBatteryWithPromptScript}
    grep -Fx 'systemctl stop --no-block auto-suspend-ssh-prompt.service' "$TEST_LOG"
    grep -q '^systemctl suspend-then-hibernate\|^systemctl hibernate' "$TEST_LOG"

    # Fast drain above the low level: 40% -> 29% in 100 s is 6.6%/min,
    # about 3.6 min until 5%, under lowMinutes (6).
    reset_test
    export TEST_POWER_MODE=discharging
    mkdir -p "$AUTO_SUSPEND_RUNTIME_DIR"
    now=$(date +%s)
    export AUTO_SUSPEND_NOW="$now"
    echo "$((now - 100)) 40" > "$AUTO_SUSPEND_RUNTIME_DIR/discharge-samples"
    ${checkBatteryScript} | grep -F 'Draining 6.6'
    grep -Fx 'systemctl suspend-then-hibernate' "$TEST_LOG"
    grep -q '^notify Low Battery Battery draining at' "$TEST_LOG"
    grep -q '^low [0-9]\+$' "$AUTO_SUSPEND_STATE_DIR/last-action"

    # 40% -> 29% in 60 s is 11%/min, about 2.2 min left: critical, no prompt.
    reset_test
    export TEST_POWER_MODE=discharging TEST_UNIT_ACTIVE=1
    mkdir -p "$AUTO_SUSPEND_RUNTIME_DIR"
    now=$(date +%s)
    export AUTO_SUSPEND_NOW="$now"
    echo "$((now - 60)) 40" > "$AUTO_SUSPEND_RUNTIME_DIR/discharge-samples"
    ${checkBatteryWithPromptScript}
    grep -Fx 'systemctl stop --no-block auto-suspend-ssh-prompt.service' "$TEST_LOG"
    grep -q '^critical [0-9]\+$' "$AUTO_SUSPEND_STATE_DIR/last-action"

    # Samples under 45 s old, or older than a sleep gap, give no estimate.
    for age in 10 400; do
      reset_test
      export TEST_POWER_MODE=discharging
      mkdir -p "$AUTO_SUSPEND_RUNTIME_DIR"
      echo "$(( $(date +%s) - age )) 40" > "$AUTO_SUSPEND_RUNTIME_DIR/discharge-samples"
      ${checkBatteryScript}
      refute grep -qx 'systemctl \(suspend\|suspend-then-hibernate\|hibernate\)' "$TEST_LOG"
    done
    # The stale sample was dropped; the current one was kept.
    test "$(wc -l < "$AUTO_SUSPEND_RUNTIME_DIR/discharge-samples")" = 1

    # Low: a failed suspend-then-hibernate falls back to hibernate, not suspend.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=19 TEST_FAILING_VERBS=suspend-then-hibernate
    ${checkBatteryScript}
    grep -Fx 'systemctl hibernate' "$TEST_LOG"
    refute grep -Fx 'systemctl suspend' "$TEST_LOG"
    grep -q '^low [0-9]\+$' "$AUTO_SUSPEND_STATE_DIR/last-action"

    # A sleep already in progress counts as success: no fallback.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=19 TEST_SLEEP_IN_PROGRESS_VERB=suspend-then-hibernate
    ${checkBatteryScript} | grep -Fx 'A sleep operation is already in progress'
    refute grep -Fx -e 'systemctl hibernate' -e 'systemctl suspend' "$TEST_LOG"

    # Plain suspend is the last resort, for hosts that cannot hibernate.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=9 TEST_FAILING_VERBS="hibernate suspend-then-hibernate"
    ${checkBatteryScript}
    grep -Fx 'systemctl suspend' "$TEST_LOG"

    # Critical hibernates directly.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=9
    ${checkBatteryScript}
    grep -Fx 'systemctl hibernate' "$TEST_LOG"
    refute grep -Fx 'systemctl suspend-then-hibernate' "$TEST_LOG"

    # A check during which the system slept does not act.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=9
    mkdir -p "$AUTO_SUSPEND_RUNTIME_DIR"
    echo $(( $(date +%s) + 5 )) > "$AUTO_SUSPEND_RUNTIME_DIR/last-sleep"
    ${checkBatteryScript} | grep -F 'System slept during this check'
    refute grep -qx 'systemctl \(suspend\|suspend-then-hibernate\|hibernate\)' "$TEST_LOG"

    # After a critical action, a resumed system gets criticalRepeatSeconds...
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=9
    mkdir -p "$AUTO_SUSPEND_RUNTIME_DIR"
    now=$(date +%s)
    echo "critical $((now - 3600))" > "$AUTO_SUSPEND_STATE_DIR/last-action"
    echo $((now - 30)) > "$AUTO_SUSPEND_RUNTIME_DIR/last-resume"
    ${checkBatteryScript}
    refute grep -qx 'systemctl \(suspend\|suspend-then-hibernate\|hibernate\)' "$TEST_LOG"

    # ...then the critical action repeats, also for the old one-word format.
    echo $((now - 600)) > "$AUTO_SUSPEND_RUNTIME_DIR/last-resume"
    echo critical > "$AUTO_SUSPEND_STATE_DIR/last-action"
    : > "$TEST_LOG"
    ${checkBatteryScript}
    grep -Fx 'systemctl hibernate' "$TEST_LOG"

    # A second check skips while another holds the lock.
    reset_test
    export TEST_POWER_MODE=discharging
    exec 8>"$AUTO_SUSPEND_STATE_DIR/check.lock"
    ${pkgs.util-linux}/bin/flock -n 8
    ${checkBatteryScript} | grep -Fx 'Another battery check is running, skipping'
    exec 8>&-
    test ! -s "$TEST_LOG"

    # Collapsed energy-full (26.86 Wh) with 8.04 Wh (30%): criticalEnergyWh (9 Wh)
    # still hibernates immediately and stops any pending SSH prompt.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=30 TEST_ENERGY=8.04 TEST_ENERGY_FULL=26.86 TEST_VOLTAGE=15.0 TEST_UNIT_ACTIVE=1
    ${checkBatteryWithFloorsScript}
    grep -Fx 'systemctl stop --no-block auto-suspend-ssh-prompt.service' "$TEST_LOG"
    grep -Fx 'systemctl hibernate' "$TEST_LOG"

    # Collapsed energy-full with 12.0 Wh (45%): lowEnergyWh (13 Wh) triggers low.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=45 TEST_ENERGY=12.0 TEST_ENERGY_FULL=26.86 TEST_VOLTAGE=15.0
    echo "idle $(date +%s)" > "$AUTO_SUSPEND_STATE_DIR/ssh-prompt"
    ${checkBatteryWithFloorsScript}
    grep -Fx 'systemctl suspend-then-hibernate' "$TEST_LOG"

    # Pack voltage at or below criticalVoltage hibernates immediately even at 45%.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=45 TEST_ENERGY=20.0 TEST_ENERGY_FULL=44.0 TEST_VOLTAGE=12.3 TEST_UNIT_ACTIVE=1
    ${checkBatteryWithFloorsScript} | grep -F 'Battery voltage critical (12.3 V <= 12.4 V)'
    grep -Fx 'systemctl stop --no-block auto-suspend-ssh-prompt.service' "$TEST_LOG"
    grep -Fx 'systemctl hibernate' "$TEST_LOG"

    # Healthy voltage above criticalVoltage does not trigger critical.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=45 TEST_ENERGY=20.0 TEST_ENERGY_FULL=44.0 TEST_VOLTAGE=14.5
    ${checkBatteryWithFloorsScript}
    refute grep -qx 'systemctl \(suspend\|suspend-then-hibernate\|hibernate\)' "$TEST_LOG"

    # confirm-ssh-activity-before-suspend ignores closing, local, and vanished PTYs.
    export CONFIRM_SSH_DEV_DIR="$TMPDIR/dev"
    mkdir -p "$CONFIRM_SSH_DEV_DIR/pts"
    touch "$CONFIRM_SSH_DEV_DIR/pts/2" "$CONFIRM_SSH_DEV_DIR/pts/9"
    export TEST_LOGINCTL_SESSIONS='[
      {"session":"224","tty":"pts/9"},
      {"session":"225","tty":"pts/2"},
      {"session":"226","tty":"pts/99"}
    ]'
    export TEST_SESSION_PROPS_224=$'State=closing\nRemote=yes'
    export TEST_SESSION_PROPS_225=$'State=active\nRemote=no'
    export TEST_SESSION_PROPS_226=$'State=active\nRemote=yes'
    ${lib.getExe confirmSshScript}
    test ! -s "$CONFIRM_SSH_DEV_DIR/pts/2"
    test ! -s "$CONFIRM_SSH_DEV_DIR/pts/9"

    # A live remote active SSH session with an existing PTY is prompted and times out as idle.
    touch "$CONFIRM_SSH_DEV_DIR/pts/5"
    export TEST_LOGINCTL_SESSIONS='[{"session":"227","tty":"pts/5"}]'
    export TEST_SESSION_PROPS_227=$'State=active\nRemote=yes'
    ${lib.getExe confirmSshScript}
    grep -F 'Suspend pending.' "$CONFIRM_SSH_DEV_DIR/pts/5"
    grep -F 'No SSH activity detected. Suspending now.' "$CONFIRM_SSH_DEV_DIR/pts/5"

    # suspend-if-no-active-ssh waits while an idle block inhibitor is held, then suspends.
    reset_test
    export TEST_BUSCTL_COUNTER="$TMPDIR/busctl-counter"
    export TEST_PGREP_COUNTER="$TMPDIR/pgrep-counter"
    rm -f "$TEST_BUSCTL_COUNTER" "$TEST_PGREP_COUNTER"
    export TEST_INHIBIT_POLLS=2 TEST_INHIBIT_LOCKS=idle TEST_LOCKER_ACTIVE_UNTIL=10
    ${lib.getExe suspendIfNoActiveSshScript}
    grep -Fx 'systemctl --check-inhibitors=yes suspend-then-hibernate' "$TEST_LOG"
    test "$(cat "$TEST_BUSCTL_COUNTER")" -ge 3

    # suspend-if-no-active-ssh waits while a sleep block inhibitor is held, then suspends.
    reset_test
    rm -f "$TEST_BUSCTL_COUNTER" "$TEST_PGREP_COUNTER"
    export TEST_INHIBIT_POLLS=2 TEST_INHIBIT_LOCKS=sleep TEST_LOCKER_ACTIVE_UNTIL=10
    ${lib.getExe suspendIfNoActiveSshScript}
    grep -Fx 'systemctl --check-inhibitors=yes suspend-then-hibernate' "$TEST_LOG"
    test "$(cat "$TEST_BUSCTL_COUNTER")" -ge 3

    # suspend-if-no-active-ssh cancels if the session unlocks while waiting on an idle inhibitor.
    reset_test
    rm -f "$TEST_BUSCTL_COUNTER" "$TEST_PGREP_COUNTER"
    export TEST_INHIBIT_POLLS=10 TEST_INHIBIT_LOCKS=idle TEST_LOCKER_ACTIVE_UNTIL=1
    ${lib.getExe suspendIfNoActiveSshScript}
    refute grep -q '^systemctl ' "$TEST_LOG"
    grep -F 'Suspend canceled because the session was unlocked' "$TEST_LOG"

    # suspend-if-no-active-ssh cancels if the session unlocks while waiting on a sleep inhibitor.
    reset_test
    rm -f "$TEST_BUSCTL_COUNTER" "$TEST_PGREP_COUNTER"
    export TEST_INHIBIT_POLLS=10 TEST_INHIBIT_LOCKS=idle:sleep TEST_LOCKER_ACTIVE_UNTIL=1
    ${lib.getExe suspendIfNoActiveSshScript}
    refute grep -q '^systemctl ' "$TEST_LOG"
    grep -F 'Suspend canceled because the session was unlocked' "$TEST_LOG"

    # End-to-end adaptive polling, 60s..5s escalating countdown, and hibernate tone.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=45 TEST_ENERGY=20.0 TEST_ENERGY_FULL=40.0 TEST_ENERGY_RATE=10.0 TEST_VOLTAGE=15.0 TEST_PRINT_NOTIFY_ID=1
    export AUTO_SUSPEND_NOW=10000
    ${checkBatteryCountdownScript}
    test "$(cat "$AUTO_SUSPEND_RUNTIME_DIR/next-poll-seconds")" = 30

    # Heavy draw above lowEnergyWh (14.5 Wh, 45 W -> 120s to low, 440s to critical)
    # accelerates polling from 30s to 5s immediately.
    export TEST_ENERGY=14.5 TEST_ENERGY_RATE=45.0 AUTO_SUSPEND_NOW=10005
    ${checkBatteryCountdownScript}
    test "$(cat "$AUTO_SUSPEND_RUNTIME_DIR/next-poll-seconds")" = 5

    # Crossing critical energy (8.8 Wh < 9.0 Wh, above 8.2 Wh emergency) starts a 60s countdown.
    : > "$TEST_LOG"
    export TEST_PERCENT=22 TEST_ENERGY=8.8 TEST_ENERGY_RATE=30.0 AUTO_SUSPEND_NOW=10100
    ${checkBatteryCountdownScript}
    test "$(cat "$AUTO_SUSPEND_RUNTIME_DIR/next-poll-seconds")" = 1
    grep -F 'notify Preemptive Hibernate in 60s' "$TEST_LOG" | grep -F 'low 15000'
    refute grep -q '^systemctl hibernate' "$TEST_LOG"
    refute grep -q '^tone ' "$TEST_LOG"

    # 30s remaining -> normal urgency, replaces previous notification ID 42.
    : > "$TEST_LOG"
    export AUTO_SUSPEND_NOW=10130
    ${checkBatteryCountdownScript}
    grep -F 'notify Preemptive Hibernate in 30s' "$TEST_LOG" | grep -F 'normal 15000 42'
    refute grep -q '^systemctl hibernate' "$TEST_LOG"

    # 15s remaining -> normal urgency, 12000ms duration.
    : > "$TEST_LOG"
    export AUTO_SUSPEND_NOW=10145
    ${checkBatteryCountdownScript}
    grep -F 'notify Preemptive Hibernate Imminent (15s)' "$TEST_LOG" | grep -F 'normal 12000 42'
    refute grep -q '^systemctl hibernate' "$TEST_LOG"

    # 5s remaining -> critical urgency, persistent (0ms).
    : > "$TEST_LOG"
    export AUTO_SUSPEND_NOW=10155
    ${checkBatteryCountdownScript}
    grep -F 'notify Hibernating in 5s' "$TEST_LOG" | grep -F 'critical 0 42'
    refute grep -q '^systemctl hibernate' "$TEST_LOG"

    # 0s remaining -> plays hibernate tone at configured volume, then hibernates.
    : > "$TEST_LOG"
    export AUTO_SUSPEND_NOW=10160
    ${checkBatteryCountdownScript}
    grep -Fx 'tone /fake/hibernate.wav 0.700' "$TEST_LOG"
    grep -Fx 'systemctl hibernate' "$TEST_LOG"

    # Emergency floor (8.1 Wh <= 8.2 Wh) bypasses remaining countdown, plays tone, and hibernates immediately.
    reset_test
    export TEST_POWER_MODE=discharging TEST_PERCENT=21 TEST_ENERGY=8.1 TEST_ENERGY_FULL=40.0 TEST_VOLTAGE=13.0 AUTO_SUSPEND_NOW=11000
    ${checkBatteryCountdownScript}
    grep -F 'notify Emergency Hibernate Now' "$TEST_LOG"
    grep -Fx 'tone /fake/hibernate.wav 0.700' "$TEST_LOG"
    grep -Fx 'systemctl hibernate' "$TEST_LOG"

    # Adaptive handle-power-state tightens event spacing when next-poll-seconds is 1.
    reset_test
    mkdir -p "$AUTO_SUSPEND_RUNTIME_DIR"
    echo 1 > "$AUTO_SUSPEND_RUNTIME_DIR/next-poll-seconds"
    echo discharging > "$AUTO_SUSPEND_POWER_STATE_FILE"
    echo "$(( $(date +%s) - 2 ))" > "$AUTO_SUSPEND_POWER_STATE_FILE.last-check"
    export TEST_POWER_MODE=discharging
    ${handlePowerStateScript}
    grep -Fx 'systemctl start --no-block auto-suspend-check.service' "$TEST_LOG"

    touch "$out"
''
