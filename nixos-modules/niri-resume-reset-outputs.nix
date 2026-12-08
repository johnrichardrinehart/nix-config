# After suspend or hibernate, turn each enabled external niri output off and
# on again. Some monitors behind a DisplayPort MST hub stay in standby after
# resume although the link is trained and the stream is in sync; neither the
# kernel nor niri can tell. Turning the output off and on again releases and
# reallocates its MST payload, and the monitor wakes for the new stream.
#
# Then it checks every output niri has enabled against the kernel: after a
# hibernate resume the internal panel once came back with its DRM connector
# disabled while niri still drove it, so every page flip failed and the
# panel stayed dark (and niri aborted the session lock it could not show).
# Any such output is turned off and on again too.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.niri.resumeResetOutputs;
  primaryUser = config.dev.johnrinehart.users.primary;
  niri = lib.getExe config.programs.niri.package;
  jq = lib.getExe pkgs.jq;
  sleepTargets = [
    "suspend.target"
    "hibernate.target"
    "hybrid-sleep.target"
    "suspend-then-hibernate.target"
  ];
  resetOutputs = pkgs.writeShellScript "niri-resume-reset-outputs" ''
    set -u
    # A system unit has no XDG_RUNTIME_DIR; niri's socket lives in the user's.
    XDG_RUNTIME_DIR=''${XDG_RUNTIME_DIR:-/run/user/$(id -u)}
    sleep ${toString cfg.settleSeconds}

    shopt -s nullglob
    sockets=("$XDG_RUNTIME_DIR"/niri.*.sock)
    if (( ''${#sockets[@]} == 0 )); then
      echo "no niri socket in $XDG_RUNTIME_DIR; nothing to do"
      exit 0
    fi

    jq_mms='
      def mms:
        if (.make // "Unknown") == "Unknown"
           and (.model // "Unknown") == "Unknown"
           and .serial == null
        then ""
        else "\(.make // "Unknown") \(.model // "Unknown") \(.serial // "Unknown")"
        end;
    '

    # Target make/model/serial when known so off/on still match a config block
    # keyed by make/model/serial even if an MST connector vanishes during sleep.
    # If it vanished after off, also re-enable by connector name in case the
    # config block was keyed by connector instead.
    reset_output() {
      local socket=$1 connector=$2 mms=$3
      local target=''${mms:-$connector}
      local off_reply="" on_reply=""

      if ! off_reply=$(${niri} msg --json output "$target" off); then
        status=1
      fi
      if [[ "$off_reply" != '"OutputWasMissing"' ]]; then
        sleep ${toString cfg.offSeconds}
      fi
      if ! on_reply=$(${niri} msg --json output "$target" on); then
        status=1
      elif [[ "$off_reply" != '"OutputWasMissing"' && "$on_reply" == '"OutputWasMissing"' && -n "$mms" && "$mms" != "$connector" ]]; then
        echo "$socket: $connector vanished during reset; also re-enabling $connector"
        ${niri} msg output "$connector" on || status=1
      fi
    }

    status=0
    for socket in "''${sockets[@]}"; do
      export NIRI_SOCKET="$socket"
      # Enabled outputs only; internal panels never sit behind an MST hub.
      if ! outputs_json=$(${niri} msg --json outputs); then
        echo "$socket: niri msg outputs failed" >&2
        status=1
        continue
      fi
      while IFS= read -r -d "" connector && IFS= read -r -d "" mms; do
        echo "$socket: resetting $connector''${mms:+ ($mms)}"
        reset_output "$socket" "$connector" "$mms"
      done < <(printf '%s' "$outputs_json" | ${jq} -j "$jq_mms"'
            .[] | select(.current_mode != null)
            | select(.name | test("^(eDP|LVDS|DSI)-") | not)
            | "\(.name)\u0000\(mms)\u0000"')

      # Outputs niri drives but whose DRM connector the kernel has disabled.
      if ! enabled_json=$(${niri} msg --json outputs); then
        echo "$socket: niri msg outputs failed" >&2
        status=1
        continue
      fi
      while IFS= read -r -d "" connector && IFS= read -r -d "" mms; do
        for drm_enabled in /sys/class/drm/card*-"$connector"/enabled; do
          if [[ $(<"$drm_enabled") == disabled ]]; then
            echo "$socket: $connector is disabled in the kernel ($drm_enabled); resetting it"
            reset_output "$socket" "$connector" "$mms"
          fi
        done
      done < <(printf '%s' "$enabled_json" | ${jq} -j "$jq_mms"'
            .[] | select(.current_mode != null)
            | "\(.name)\u0000\(mms)\u0000"')
    done
    exit "$status"
  '';
in
{
  options.dev.johnrinehart.niri.resumeResetOutputs = {
    enable = lib.mkEnableOption "turning external niri outputs off and on again after each resume";

    settleSeconds = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 3;
      description = "Seconds to wait after resume before touching outputs, so the MST topology settles.";
    };

    offSeconds = lib.mkOption {
      type = lib.types.ints.unsigned;
      default = 2;
      description = "Seconds each output stays off. A manual 2-second off/on woke a Dell U2520D.";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.niri-resume-reset-outputs = {
      description = "Turn external niri outputs off and on again after resume";
      after = sleepTargets;
      wantedBy = sleepTargets;
      serviceConfig = {
        Type = "oneshot";
        User = primaryUser;
        ExecStart = resetOutputs;
        TimeoutStartSec = "1min";
      };
    };
  };
}
