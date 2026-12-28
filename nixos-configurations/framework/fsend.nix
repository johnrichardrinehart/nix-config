{ config, ... }:
let
  primaryUser = config.dev.johnrinehart.users.primary;
  passwordPath = config.sops.secrets.fsend-server-password.path;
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
    variables.FSEND_SERVER_PASSWORD_FILE = passwordPath;
    sessionVariables.FSEND_SERVER_PASSWORD_FILE = passwordPath;
  };
}
