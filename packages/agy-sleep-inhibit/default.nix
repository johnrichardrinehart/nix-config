{
  lib,
  python3,
  runCommand,
  systemd,
}:
let
  pluginManifest = builtins.toJSON {
    "$schema" = "https://antigravity.google/schemas/v1/plugin.json";
    name = "sleep-inhibit";
    displayName = "Sleep Inhibit";
    version = "1.0.0";
    description = "Inhibit idle sleep and hibernate during active Antigravity CLI turns.";
  };

  hooksManifest = builtins.toJSON {
    sleep-inhibit = {
      enabled = true;
      PreInvocation = [
        {
          type = "command";
          command = "./bin/agy-sleep-inhibit acquire";
          timeout = 10;
        }
      ];
      Stop = [
        {
          type = "command";
          command = "./bin/agy-sleep-inhibit release";
          timeout = 10;
        }
      ];
    };
  };
in
runCommand "agy-sleep-inhibit"
  {
    passAsFile = [
      "pluginManifest"
      "hooksManifest"
    ];
    inherit pluginManifest hooksManifest;
    meta = {
      description = "Antigravity CLI plugin that inhibits idle sleep and hibernate during active turns";
      license = lib.licenses.mit;
      mainProgram = "agy-sleep-inhibit";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"
    cp "$pluginManifestPath" "$out/plugin.json"
    cp "$hooksManifestPath" "$out/hooks.json"

    {
      printf '#!%s/bin/python3\n' "${python3}"
      tail -n +2 ${./agy_sleep_inhibit.py}
    } | sed \
      -e "s|@systemctl@|${systemd}/bin/systemctl|g" \
      -e "s|@systemd_inhibit@|${systemd}/bin/systemd-inhibit|g" \
      -e "s|@systemd_run@|${systemd}/bin/systemd-run|g" \
      > "$out/bin/agy-sleep-inhibit"
    chmod 0755 "$out/bin/agy-sleep-inhibit"
  ''
