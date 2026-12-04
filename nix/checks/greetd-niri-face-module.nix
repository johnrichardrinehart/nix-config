{
  inputs,
  lib,
  pkgs,
}:
let
  mkSystem =
    extraFace:
    lib.nixosSystem {
      specialArgs = { inherit inputs; };
      modules = [
        (import ../../nixos-modules { inherit inputs lib; })
        {
          nixpkgs.hostPlatform = pkgs.stdenv.hostPlatform.system;
          nixpkgs.overlays = [ (import ../../overlays inputs).default ];
          system.stateVersion = "24.05";
          dev.johnrinehart.desktop.greetd_niri = {
            enable = true;
            fingerprint.enable = true;
            face = {
              enable = true;
              device = "/dev/video0";
            }
            // extraFace;
          };
        }
      ];
    };

  defaultSys = mkSystem { };
  customSys = mkSystem { keybinding = "Super+Alt+G"; };

  defaultPolicy = defaultSys.config.environment.etc."pam-biometrics/policy.json".source;
  customPolicy = customSys.config.environment.etc."pam-biometrics/policy.json".source;
  defaultNiri = defaultSys.config.environment.etc."niri/config.kdl".source;
  customNiri = customSys.config.environment.etc."niri/config.kdl".source;
  defaultGreetdCmd = defaultSys.config.services.greetd.settings.default_session.command;
  customGreetdCmd = customSys.config.services.greetd.settings.default_session.command;
  pamBiometrics = defaultSys.config.services.pam-biometrics.package;
  niri = defaultSys.config.programs.niri.package;
in
assert lib.hasInfix "--biometric-key 'Alt+F'" defaultGreetdCmd;
assert lib.hasInfix "--biometric-key 'Alt+G'" customGreetdCmd;
assert defaultSys.config.services.pam-biometrics.policy.services.hyprlock.face.key == "Super+Alt+F";
assert defaultSys.config.services.pam-biometrics.policy.services.polkit-1.face.key == "Super+Alt+F";
assert defaultSys.config.services.pam-biometrics.policy.services.swaylock.face.key == "Super+Alt+F";
assert defaultSys.config.services.pam-biometrics.policy.services.greetd.face.key == "Alt+F";
assert customSys.config.services.pam-biometrics.policy.services.hyprlock.face.key == "Super+Alt+G";
assert customSys.config.services.pam-biometrics.policy.services.polkit-1.face.key == "Super+Alt+G";
assert customSys.config.services.pam-biometrics.policy.services.swaylock.face.key == "Super+Alt+G";
assert customSys.config.services.pam-biometrics.policy.services.greetd.face.key == "Alt+G";
pkgs.runCommand "greetd-niri-face-module" { } ''
    set -euo pipefail

    ${lib.getExe niri} validate -c ${defaultNiri}
    ${lib.getExe niri} validate -c ${customNiri}

    grep -Fq 'Super+Alt+F allow-when-locked=true hotkey-overlay-title="Scan Face for Authentication"' ${defaultNiri}
    grep -Fq 'Super+Alt+G allow-when-locked=true hotkey-overlay-title="Scan Face for Authentication"' ${customNiri}

    check_prompt() {
      local policy="$1"
      local service="$2"
      local expected_prompt="$3"
      local expected_wait="$4"
      ${pkgs.python3}/bin/python3 - "$policy" "$service" "$expected_prompt" "$expected_wait" <<'PY'
  import os
  import subprocess
  import sys

  policy, service, expected_prompt, expected_wait = sys.argv[1:5]
  env = os.environ.copy()
  env["PAM_TYPE"] = "auth"
  env["PAM_USER"] = "testuser"
  env["PAM_SERVICE"] = service

  proc = subprocess.Popen(
      [
          "${lib.getExe pamBiometrics}",
          "--policy",
          policy,
          "--socket",
          "/nonexistent",
          "pam-session",
      ],
      stdin=subprocess.PIPE,
      stdout=subprocess.PIPE,
      text=True,
      env=env,
  )
  assert proc.stdin is not None and proc.stdout is not None
  lines = []
  for raw in proc.stdout:
      line = raw.rstrip("\r\n")
      lines.append(line)
      if line == "ready":
          proc.stdin.write("finish\n")
          proc.stdin.flush()
      elif line.startswith("info "):
          proc.stdin.write("stop\n")
          proc.stdin.flush()
          break
  proc.stdin.close()
  rc = proc.wait(timeout=10)
  if rc != 20:
      sys.exit(f"service {service}: unexpected exit code {rc}; lines={lines!r}")
  if f"prompt {expected_prompt}" not in lines:
      sys.exit(f"service {service}: missing prompt {expected_prompt!r}; lines={lines!r}")
  if f"info {expected_wait}" not in lines:
      sys.exit(f"service {service}: missing wait {expected_wait!r}; lines={lines!r}")
  PY
    }

    for svc in hyprlock polkit-1 swaylock; do
      check_prompt ${defaultPolicy} "$svc" \
        "Password (Super+Alt+F to scan face): " \
        "Touch the fingerprint reader or press Super+Alt+F to scan your face (15 s)."
      check_prompt ${customPolicy} "$svc" \
        "Password (Super+Alt+G to scan face): " \
        "Touch the fingerprint reader or press Super+Alt+G to scan your face (15 s)."
    done
    check_prompt ${defaultPolicy} greetd \
      "Password (Alt+F to scan face): " \
      "Touch the fingerprint reader or press Alt+F to scan your face (15 s)."
    check_prompt ${customPolicy} greetd \
      "Password (Alt+G to scan face): " \
      "Touch the fingerprint reader or press Alt+G to scan your face (15 s)."
    check_prompt ${defaultPolicy} login \
      "Password (Enter to scan face): " \
      "Touch the fingerprint reader or press Enter to scan your face (15 s)."

    touch "$out"
''
