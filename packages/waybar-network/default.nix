{
  iproute2,
  iw,
  lib,
  python3,
  runCommand,
}:
runCommand "waybar-network"
  {
    meta = {
      description = "Report Wi-Fi radio and network link details for Waybar";
      license = lib.licenses.mit;
      mainProgram = "waybar-network";
      platforms = lib.platforms.linux;
    };
  }
  ''
    mkdir -p "$out/bin"
    {
      printf '#!%s/bin/python3\n' "${python3}"
      tail -n +2 ${./waybar_network.py}
    } > "$out/bin/waybar-network"
    substituteInPlace "$out/bin/waybar-network" \
      --replace-fail 'DEFAULT_IP_BIN = "ip"' 'DEFAULT_IP_BIN = "${iproute2}/bin/ip"' \
      --replace-fail 'DEFAULT_IW_BIN = "iw"' 'DEFAULT_IW_BIN = "${iw}/bin/iw"'
    chmod 0755 "$out/bin/waybar-network"
  ''
