{
  confirmSshActivityCommand ? "",
  # Process name of the screen locker that the idle policy starts before this
  # script runs. When set, the suspend is canceled if no such process is
  # running at suspend time: someone unlocked the session, so the user is back.
  # This covers a resume that hypridle ignores because an idle inhibitor was
  # held at that moment, which leaves this script running.
  lockerProcessName ? "",
  sleepInhibitPollIntervalSeconds ? 15,
  suspendVerb ? "suspend-then-hibernate",
  writeShellScriptBin,
  coreutils,
  libnotify,
  procps,
  systemd,
}:

writeShellScriptBin "suspend-if-no-active-ssh" ''
  set -eu

  locker_active() {
    if [ -z "${lockerProcessName}" ]; then
      return 0
    fi
    ${procps}/bin/pgrep -x -u "$(${coreutils}/bin/id -u)" '${lockerProcessName}' >/dev/null
  }

  idle_sleep_inhibited() {
    local prop locks
    prop=$(${systemd}/bin/busctl --no-pager get-property \
      org.freedesktop.login1 \
      /org/freedesktop/login1 \
      org.freedesktop.login1.Manager \
      BlockInhibited 2>/dev/null) || return 1
    locks=''${prop#s \"}
    locks=''${locks%\"}
    case ":$locks:" in
      *:idle:* | *:sleep:*) return 0 ;;
      *) return 1 ;;
    esac
  }

  while true; do
    while idle_sleep_inhibited; do
      if ! locker_active; then
        ${libnotify}/bin/notify-send -u normal 'Suspend canceled because the session was unlocked'
        exit 0
      fi
      ${coreutils}/bin/sleep ${toString sleepInhibitPollIntervalSeconds}
    done

    if [ -n "${confirmSshActivityCommand}" ]; then
      if ! ${confirmSshActivityCommand}; then
        ${libnotify}/bin/notify-send -u normal 'Suspend canceled because SSH activity was detected'
        exit 0
      fi
    fi

    if ! locker_active; then
      ${libnotify}/bin/notify-send -u normal 'Suspend canceled because the session was unlocked'
      exit 0
    fi

    if idle_sleep_inhibited; then
      continue
    fi

    if ${systemd}/bin/systemctl --check-inhibitors=yes ${suspendVerb}; then
      exit 0
    fi

    if idle_sleep_inhibited; then
      continue
    fi

    exit 1
  done
''
