{
  lib,
  python3,
  runCommand,
}:
let
  python = python3.withPackages (ps: [ ps.dbus-fast ]);
in
runCommand "waybar-slicemk-battery"
  {
    meta = {
      description = "Stream SliceMK split keyboard battery percentages for Waybar";
      license = lib.licenses.mit;
      mainProgram = "waybar-slicemk-battery";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"
    {
      printf '#!%s/bin/python3\n' "${python}"
      tail -n +2 ${./waybar_slicemk_battery.py}
    } > "$out/bin/waybar-slicemk-battery"
    chmod 0755 "$out/bin/waybar-slicemk-battery"
  ''
