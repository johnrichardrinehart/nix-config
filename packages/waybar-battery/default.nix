{
  lib,
  python3,
  runCommand,
}:
runCommand "waybar-battery"
  {
    meta = {
      description = "Report floor-calibrated laptop battery percentage for Waybar";
      license = lib.licenses.mit;
      mainProgram = "waybar-battery";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"
    {
      printf '#!%s/bin/python3\n' "${python3}"
      tail -n +2 ${./waybar_battery.py}
    } > "$out/bin/waybar-battery"
    chmod 0755 "$out/bin/waybar-battery"
  ''
