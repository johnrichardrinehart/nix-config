# Selects a part of the output with the arrow keys, then labels the click
# targets inside it. Two runs keep the selection overlay out of the capture
# that target detection reads.
{ wl-kbptr, writeShellApplication }:

writeShellApplication {
  name = "wl-kbptr-region";

  runtimeInputs = [ wl-kbptr ];

  text = ''
    # Prints "WxH+X+Y +OX+OY BUTTON". X and Y are relative to the output at
    # OX,OY, but --restrict takes global coordinates. Cancel prints nothing.
    region=$(wl-kbptr --only-print -o modes=split)
    if [ -z "$region" ]; then
      exit 0
    fi

    IFS='x+ ' read -r w h x y ox oy _ <<<"$region"
    exec wl-kbptr --restrict "''${w}x''${h}+$((x + ox))+$((y + oy))" \
      -o modes=floating,click -o mode_floating.source=detect
  '';
}
