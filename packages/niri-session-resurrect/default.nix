{
  lib,
  niri,
  python3,
  runCommand,
  systemd,
  zsh,
}:
runCommand "niri-session-resurrect"
  {
    meta = {
      description = "Snapshot and resurrect Niri desktop sessions (Brave Origin, omp, agy, shells)";
      license = lib.licenses.mit;
      mainProgram = "niri-session-resurrect";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"

    {
      printf '#!%s/bin/python3\n' "${python3}"
      tail -n +2 ${./niri_session_resurrect.py}
    } | sed \
      -e "s|@niri@|${niri}/bin/niri|g" \
      -e "s|@systemd_run@|${systemd}/bin/systemd-run|g" \
      -e "s|@zsh@|${zsh}/bin/zsh|g" \
      > "$out/bin/niri-session-resurrect"
    chmod 0755 "$out/bin/niri-session-resurrect"

    cat > "$out/bin/resurrect-session" <<EOF
    #!${zsh}/bin/zsh
    exec "$out/bin/niri-session-resurrect" restore "\$@"
    EOF
    chmod 0755 "$out/bin/resurrect-session"
  ''
