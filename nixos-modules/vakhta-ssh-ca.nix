# Declarative OpenBao SSH CA trust for Vakhta ephemeral builder and read-only prod-audit principals.
{
  config,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.vakhtaSshCa;
in
{
  options.dev.johnrinehart.vakhtaSshCa = {
    enable = lib.mkEnableOption "Vakhta OpenBao SSH CA trust for ephemeral builder and audit certs";

    caPublicKey = lib.mkOption {
      type = lib.types.str;
      default = "";
      description = "OpenSSH public key of the Vakhta OpenBao SSH CA (written to /etc/ssh/vakhta_user_ca.pub).";
    };

    enableBuilderPrincipal = lib.mkOption {
      type = lib.types.bool;
      default = true;
      description = "Create an unprivileged `vakhta-builder` principal authorized for remote Nix builds.";
    };

    enableNeocacheAuditPrincipal = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "Create a restricted read-only `neocache-audit` principal for production diagnostics.";
    };
  };

  config = lib.mkIf cfg.enable {
    assertions = [
      {
        assertion = cfg.caPublicKey != "";
        message = "dev.johnrinehart.vakhtaSshCa.caPublicKey must be set when vakhtaSshCa is enabled.";
      }
    ];

    environment.etc."ssh/vakhta_user_ca.pub" = {
      text = "${lib.strings.trim cfg.caPublicKey}\n";
      mode = "0644";
    };

    services.openssh.settings = {
      TrustedUserCAKeys = "/etc/ssh/vakhta_user_ca.pub";
      KexAlgorithms = [
        "mlkem768x25519-sha256"
        "sntrup761x25519-sha512@openssh.com"
        "curve25519-sha256"
      ];
    };

    users.groups = lib.mkMerge [
      (lib.mkIf cfg.enableBuilderPrincipal { vakhta-builder = { }; })
      (lib.mkIf cfg.enableNeocacheAuditPrincipal { neocache-audit = { }; })
    ];

    users.users = lib.mkMerge [
      (lib.mkIf cfg.enableBuilderPrincipal {
        vakhta-builder = {
          isSystemUser = true;
          group = "vakhta-builder";
          home = "/var/lib/vakhta-builder";
          createHome = true;
          shell = pkgs.bashInteractive;
        };
      })
      (lib.mkIf cfg.enableNeocacheAuditPrincipal {
        neocache-audit = {
          isSystemUser = true;
          group = "neocache-audit";
          home = "/var/lib/neocache-audit";
          createHome = true;
          shell = pkgs.bashInteractive;
        };
      })
    ];

    nix.settings.trusted-users = lib.mkIf cfg.enableBuilderPrincipal [ "vakhta-builder" ];
  };
}
