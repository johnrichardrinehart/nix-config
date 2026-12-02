{
  coreutils,
  gawk,
  jq,
  pollIntervalSeconds ? 15,
  promptTimeoutSeconds,
  systemd,
  writeShellScriptBin,
}:

writeShellScriptBin "confirm-ssh-activity-before-suspend" ''
  set -eu

  prompt_timeout=${toString promptTimeoutSeconds}
  poll_interval=${toString pollIntervalSeconds}
  dev_dir="''${CONFIRM_SSH_DEV_DIR:-/dev}"
  tmpdir=$(${coreutils}/bin/mktemp -d)
  previous_snapshot="$tmpdir/previous"
  current_snapshot="$tmpdir/current"

  cleanup() {
    ${coreutils}/bin/rm -rf "$tmpdir"
  }

  trap cleanup EXIT INT TERM HUP

  # Include only live remote sessions whose PTY still exists. A logged-out SSH
  # session stuck in State=closing because of a lingering background process
  # keeps its old tty in `loginctl list-sessions` and must not delay suspend.
  list_ssh_ttys() {
    local session_id tty_name state remote prop

    ${systemd}/bin/loginctl list-sessions --json=short | ${jq}/bin/jq -r '
      map(
        select(.tty != null and (.tty | test("^pts/[0-9]+$")))
        | "\(.session)\t\(.tty)"
      ) | .[]
    ' | while IFS=$'\t' read -r session_id tty_name; do
      [ -n "$session_id" ] && [ -n "$tty_name" ] || continue
      [ -e "$dev_dir/$tty_name" ] || continue

      state=""
      remote=""
      while IFS= read -r prop; do
        case "$prop" in
          State=*) state="''${prop#State=}" ;;
          Remote=*) remote="''${prop#Remote=}" ;;
        esac
      done < <(${systemd}/bin/loginctl show-session "$session_id" -p State -p Remote 2>/dev/null || true)

      case "$state" in
        active | online) ;;
        *) continue ;;
      esac
      [ "$remote" = "yes" ] || continue

      ${coreutils}/bin/printf '%s\n' "$tty_name"
    done
  }

  # Last input time (epoch seconds) of the session's tty. `who -u` derives
  # its idle column from the same atime but rounds to whole minutes, which
  # hides activity in a session that never goes a full minute without input.
  session_last_input() {
    ${coreutils}/bin/stat -c %X "$dev_dir/$1" 2>/dev/null
  }

  snapshot_sessions() {
    local tty_name last_input
    list_ssh_ttys | while IFS= read -r tty_name; do
      [ -n "$tty_name" ] || continue
      last_input=$(session_last_input "$tty_name") || continue
      [ -n "$last_input" ] || continue
      ${coreutils}/bin/printf '%s\t%s\n' "$tty_name" "$last_input"
    done
  }

  write_tty_message() {
    local tty_name=$1
    local message=$2
    local tty_path="$dev_dir/$tty_name"

    [ -w "$tty_path" ] || return 0
    ${coreutils}/bin/printf '\r\n[system] %s\r\n' "$message" >>"$tty_path" || true
  }

  write_message_to_snapshot() {
    local snapshot_file=$1
    local message=$2
    local tty_name

    while IFS=$'\t' read -r tty_name _last_input; do
      [ -n "$tty_name" ] || continue
      write_tty_message "$tty_name" "$message"
    done < "$snapshot_file"
  }

  activity_detected() {
    local previous_file=$1
    local current_file=$2
    local tty_name last_input previous_input

    while IFS=$'\t' read -r tty_name last_input; do
      [ -n "$tty_name" ] || continue

      previous_input=$(${gawk}/bin/awk -F '\t' -v tty_name="$tty_name" '
        $1 == tty_name { print $2; found=1; exit }
        END { if (!found) print "missing" }
      ' "$previous_file")

      if [ "$previous_input" = "missing" ] || [ "$last_input" -ne "$previous_input" ]; then
        return 0
      fi
    done < "$current_file"

    return 1
  }

  snapshot_sessions > "$previous_snapshot"
  if [ ! -s "$previous_snapshot" ]; then
    exit 0
  fi

  write_message_to_snapshot "$previous_snapshot" "Suspend pending. Press Enter or type within $((prompt_timeout / 60)) minutes to keep this SSH session active."

  deadline=$(( $(${coreutils}/bin/date +%s) + prompt_timeout ))

  while [ "$(${coreutils}/bin/date +%s)" -lt "$deadline" ]; do
    ${coreutils}/bin/sleep "$poll_interval"
    snapshot_sessions > "$current_snapshot"

    if [ ! -s "$current_snapshot" ]; then
      exit 0
    fi

    if activity_detected "$previous_snapshot" "$current_snapshot"; then
      write_message_to_snapshot "$current_snapshot" "Suspend canceled because SSH activity was detected."
      exit 1
    fi

    ${coreutils}/bin/mv "$current_snapshot" "$previous_snapshot"
  done

  write_message_to_snapshot "$previous_snapshot" "No SSH activity detected. Suspending now."
  exit 0
''
