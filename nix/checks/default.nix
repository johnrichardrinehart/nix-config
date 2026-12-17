{
  inputs,
  pkgs,
}:
let
  inherit (inputs.nixpkgs) lib;
in
{
  agent-tools-module = import ./agent-tools-module.nix { inherit inputs lib pkgs; };
  auto-suspend-module = import ./auto-suspend-module.nix { inherit inputs lib pkgs; };
  brightness-sync = import ./brightness-sync.nix { inherit lib pkgs; };
  darwin-mycelium = import ./darwin-mycelium.nix { inherit inputs lib pkgs; };
  daylight-display-module = import ./daylight-display-module.nix { inherit inputs lib pkgs; };
  display-seams = import ./display-seams.nix { inherit lib pkgs; };
  git-meld-module = import ./git-meld-module.nix { inherit inputs lib pkgs; };
  kitkat-rs-module = import ./kitkat-rs-module.nix { inherit inputs lib pkgs; };
  mixos-mycelium = import ./mixos-mycelium.nix { inherit inputs lib pkgs; };
  mycelium-module = import ./mycelium-module.nix { inherit inputs lib pkgs; };
  mycelium-tls = import ./mycelium-tls.nix { inherit pkgs; };
  nebula-registry = import ./nebula-registry.nix { inherit lib pkgs; };
  slicemk-update = pkgs.runCommand "slicemk-update-check" { } ''
    export PYTHONDONTWRITEBYTECODE=1
    export SLICEMK_FIRMWARE=${pkgs.dev.johnrinehart.slicemk-firmware}/zmk.uf2
    cd ${../../packages/slicemk-update}
    ${pkgs.python3}/bin/python3 -m unittest -v test_update
    touch "$out"
  '';
  ssh-session = import ./ssh-session.nix { inherit lib pkgs; };

}
// lib.optionalAttrs pkgs.stdenv.hostPlatform.isDarwin {
  keyboard-remap = import ./keyboard-remap.nix { inherit pkgs; };
}
// lib.optionalAttrs pkgs.stdenv.hostPlatform.isLinux {
  agy-sleep-inhibit = pkgs.runCommand "agy-sleep-inhibit-check" { } ''
    export PYTHONDONTWRITEBYTECODE=1
    cd ${../../packages/agy-sleep-inhibit}
    ${pkgs.python3}/bin/python3 -m unittest -v test_agy_sleep_inhibit
    test -f ${pkgs.dev.johnrinehart.agy-sleep-inhibit}/plugin.json
    test -f ${pkgs.dev.johnrinehart.agy-sleep-inhibit}/hooks.json
    test -x ${pkgs.dev.johnrinehart.agy-sleep-inhibit}/bin/agy-sleep-inhibit
    ! grep -q '@systemd' ${pkgs.dev.johnrinehart.agy-sleep-inhibit}/bin/agy-sleep-inhibit
    touch "$out"
  '';
  battery-profiler = pkgs.runCommand "battery-profiler-check" { } ''
    export PYTHONDONTWRITEBYTECODE=1
    cd ${../../packages/battery-profiler}
    ${pkgs.python3}/bin/python3 -m unittest -v test_battery_profiler
    test -x ${pkgs.dev.johnrinehart.battery-profiler}/bin/battery-profiler
    touch "$out"
  '';
  initrd-pkcs11 = import ./initrd-pkcs11.nix { inherit lib pkgs; };
  greetd-niri-face-module = import ./greetd-niri-face-module.nix { inherit inputs lib pkgs; };
  neocache-module = import ./neocache-module.nix { inherit inputs lib pkgs; };
  niri-session-resurrect = pkgs.runCommand "niri-session-resurrect-check" { } ''
    export PYTHONDONTWRITEBYTECODE=1
    cd ${../../packages/niri-session-resurrect}
    ${pkgs.python3}/bin/python3 -m unittest -v test_niri_session_resurrect
    test -x ${pkgs.dev.johnrinehart.niri-session-resurrect}/bin/niri-session-resurrect
    test -x ${pkgs.dev.johnrinehart.niri-session-resurrect}/bin/resurrect-session
    ! grep -qE '@(niri|systemd_run|zsh)@' ${pkgs.dev.johnrinehart.niri-session-resurrect}/bin/niri-session-resurrect
    touch "$out"
  '';
  slicemk-host-bluetooth = import ../../packages/slicemk-update/host-bluetooth-check.nix {
    inherit pkgs;
    firmwareSource = pkgs.dev.johnrinehart.slicemk-firmware.src;
  };
  sleep-deadman = import ./sleep-deadman.nix { inherit pkgs; };
  waybar-battery = pkgs.runCommand "waybar-battery-check" { } ''
    export PYTHONDONTWRITEBYTECODE=1
    cd ${../../packages/waybar-battery}
    ${pkgs.python3}/bin/python3 -m unittest -v test_waybar_battery
    test -x ${pkgs.dev.johnrinehart.waybar-battery}/bin/waybar-battery
    touch "$out"
  '';
  waybar-network = pkgs.runCommand "waybar-network-check" { } ''
    export PYTHONDONTWRITEBYTECODE=1
    cd ${../../packages/waybar-network}
    ${pkgs.python3}/bin/python3 -m unittest -v test_waybar_network
    test -x ${pkgs.dev.johnrinehart.waybar-network}/bin/waybar-network
    touch "$out"
  '';
  waybar-slicemk-battery =
    let
      python = pkgs.python3.withPackages (ps: [ ps.dbus-fast ]);
    in
    pkgs.runCommand "waybar-slicemk-battery-check" { } ''
      export PYTHONDONTWRITEBYTECODE=1
      cd ${../../packages/waybar-slicemk-battery}
      ${python}/bin/python3 -m unittest -v test_waybar_slicemk_battery
      touch "$out"
    '';
}
