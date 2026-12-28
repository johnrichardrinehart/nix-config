{
  config,
  lib,
  pkgs,
  ...
}:
let
  primaryUser = config.dev.johnrinehart.users.primary;
  passwordPath = config.sops.secrets.fsend-server-password.path;
  escapedPath = lib.escapeShellArg passwordPath;
  wrappedFsend = lib.hiPrio (
    pkgs.symlinkJoin {
      name = "fsend-wrapped-${pkgs.dev.johnrinehart.fsend.version}";
      paths = [ pkgs.dev.johnrinehart.fsend ];
      nativeBuildInputs = [ pkgs.makeWrapper ];
      postBuild = ''
        wrapProgram "$out/bin/fsend" \
          --run 'if [ -z "''${FSEND_SERVER_PASSWORD:-}" ] && [ -z "''${FSEND_SERVER_PASSWORD_FILE:-}" ] && [ -r ${escapedPath} ]; then export FSEND_SERVER_PASSWORD_FILE=${escapedPath}; fi'
      '';
    }
  );
in
{
  # Shared X-Fsend-Auth secret for fsend.johnrinehart.dev.
  sops.secrets.fsend-server-password = {
    sopsFile = ../../secrets/fsend.yaml;
    key = "fsend-server-password";
    owner = primaryUser;
    mode = "0400";
  };

  environment = {
    systemPackages = [ wrappedFsend ];
    variables.FSEND_SERVER_PASSWORD_FILE = passwordPath;
    sessionVariables.FSEND_SERVER_PASSWORD_FILE = passwordPath;
  };
}
