{
  config,
  options,
  lib,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.mycelium;
  network = "mycelium";
  lighthouse = cfg.lighthouse.address;
  extraRelayAddrs = map (lh: lh.address) (builtins.filter (lh: lh.relay) cfg.extraLighthouses);
  extraStaticHostMap = builtins.listToAttrs (
    map (lh: {
      name = lh.address;
      value = [ lh.endpoint ];
    }) cfg.extraLighthouses
  );
  peerRules = rules: map (rule: rule // { group = cfg.peerGroup; }) rules;
  toLighthouse = proto: port: {
    inherit port proto;
    cidr = "${lighthouse}/32";
  };
  toExtraLighthouses = lib.concatMap (lh: [
    {
      port = "any";
      proto = "icmp";
      cidr = "${lh.address}/32";
    }
    {
      port = "22";
      proto = "tcp";
      cidr = "${lh.address}/32";
    }
    {
      port = "53";
      proto = "udp";
      cidr = "${lh.address}/32";
    }
    {
      port = "53";
      proto = "tcp";
      cidr = "${lh.address}/32";
    }
    {
      port = "443";
      proto = "tcp";
      cidr = "${lh.address}/32";
    }
  ]) cfg.extraLighthouses;
  portRules = lib.types.listOf (
    lib.types.submodule {
      options = {
        port = lib.mkOption { type = lib.types.str; };
        proto = lib.mkOption {
          type = lib.types.enum [
            "any"
            "tcp"
            "udp"
            "icmp"
          ];
        };
      };
    }
  );
  inboundTcpPorts = builtins.concatMap (
    rule:
    if rule.proto == "tcp" && builtins.match "[0-9]+" rule.port != null then
      [ (lib.toInt rule.port) ]
    else
      [ ]
  ) cfg.firewall.inbound;
  myceliumPamAccess = pkgs.writeText "mycelium-sshd-access.conf" ''
    +:ALL:${cfg.subnet}
    -:ALL:ALL
  '';
in
{
  imports = [
    ../dns.nix
    ../registry.nix
    ./server-tls.nix
  ];

  options.dev.johnrinehart.mycelium = {
    enable = lib.mkEnableOption "Mycelium VPN policy";
    role = lib.mkOption {
      type = lib.types.enum [
        "peer"
        "lighthouse"
      ];
      default = "peer";
      description = "This host's role in the Mycelium VPN.";
    };
    sopsFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        sops file with this host's `nebula-ca`, `nebula-cert` and `nebula-key`.
        When set, sops-nix decrypts them at activation into /run/secrets as
        0440 root:nebula-mycelium, and they become `ca`, `cert` and `key`.
      '';
    };
    ca = lib.mkOption {
      type = lib.types.str;
      description = "Path to the Nebula CA certificate bundle.";
    };
    cert = lib.mkOption {
      type = lib.types.str;
      description = "Path to this host's Nebula certificate.";
    };
    key = lib.mkOption {
      type = lib.types.str;
      description = "Path to this host's Nebula private key.";
    };
    peerGroup = lib.mkOption {
      type = lib.types.str;
      default = "peer";
      description = "Certificate group that permits connections between Mycelium peers.";
    };
    subnet = lib.mkOption {
      type = lib.types.str;
      default = "10.77.0.0/24";
      description = "Overlay IPv4 CIDR of the Mycelium network.";
    };
    ssh = {
      trustPeers = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Allow SSH logins from Mycelium peers without an SSH key or password,
          relying on Nebula mutual certificate authentication and host firewall
          anti-spoofing on non-overlay interfaces.
        '';
      };
    };
    blocklist = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = import ./blocklist.nix;
      description = "Revoked Mycelium certificate fingerprints.";
    };
    lighthouse = {
      address = lib.mkOption {
        type = lib.types.str;
        default = "10.77.0.1";
        description = "Mycelium lighthouse overlay address.";
      };
      endpoint = lib.mkOption {
        type = lib.types.str;
        default = "nebula-lighthouse.johnrinehart.dev:4242";
        description = "Mycelium lighthouse public host and UDP port.";
      };
    };
    extraLighthouses = lib.mkOption {
      type = lib.types.listOf (
        lib.types.submodule {
          options = {
            name = lib.mkOption {
              type = lib.types.nullOr lib.types.str;
              default = null;
              description = "Optional DNS label for this secondary lighthouse in the Mycelium zones.";
            };
            address = lib.mkOption {
              type = lib.types.str;
              description = "Secondary lighthouse overlay IPv4 address.";
            };
            endpoint = lib.mkOption {
              type = lib.types.str;
              description = "Secondary lighthouse underlay host and UDP port.";
            };
            relay = lib.mkOption {
              type = lib.types.bool;
              default = false;
              description = "Use this secondary lighthouse as a Nebula relay.";
            };
          };
        }
      );
      default = [
        {
          name = "lighthouse-uz801-0";
          address = "10.77.0.10";
          endpoint = "uz801-0.nebula.johnrinehart.dev:4242";
          relay = true;
        }
        {
          name = "lighthouse-uz801-1";
          address = "10.77.0.12";
          endpoint = "uz801-1.nebula.johnrinehart.dev:4243";
          relay = true;
        }
        {
          name = "lighthouse-uz801-2";
          address = "10.77.0.14";
          endpoint = "uz801-2.nebula.johnrinehart.dev:4244";
          relay = true;
        }
      ];
      description = "Additional Mycelium lighthouses contacted by peers.";
    };
    firewall = {
      inbound = lib.mkOption {
        type = portRules;
        default = [
          {
            port = "any";
            proto = "icmp";
          }
          {
            port = "22";
            proto = "tcp";
          }
        ];
        description = "Ports that Mycelium peers can open on this host.";
      };
      peerSshPorts = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "22"
          "2222"
          "8022"
        ];
        description = "TCP ports this host can open for SSH to Mycelium peers.";
      };
      allowPeerHTTPS = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Permit outbound HTTPS connections to Mycelium peers.";
      };
    };
    trustCA = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Install the Mycelium TLS CA in the system trust store.";
      };
      bundle = lib.mkOption {
        type = lib.types.path;
        default = ./mycelium-tls-ca.crt;
        description = "Public TLS CA bundle trusted for Mycelium HTTPS services.";
      };
    };
    registry = {
      consolePort = lib.mkOption {
        type = lib.types.port;
        default = 2222;
        description = "Localhost port for the Mycelium lighthouse debug console.";
      };
      adminGroups = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ "registry-admin" ];
        description = "Certificate groups that may archive and restore peers in the registry view.";
      };
      upstreamResolvers = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ ];
        description = "Resolvers for DNS queries outside the private Mycelium zones.";
      };
      staticRecords = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = builtins.listToAttrs (
          map (lh: {
            inherit (lh) name;
            value = lh.address;
          }) (builtins.filter (lh: lh.name != null) cfg.extraLighthouses)
        );
        description = "Static DNS label-to-IPv4 records served alongside live peers (defaults to named extraLighthouses).";
      };
      acme = {
        dnsProvider = lib.mkOption {
          type = lib.types.str;
          default = "cloudflare";
          description = "DNS provider for the Mycelium registry certificate.";
        };
        environmentFile = lib.mkOption {
          type = lib.types.str;
          default = "/var/lib/lighthouse-acme/cloudflare.env";
          description = "Credentials for the registry certificate DNS challenge.";
        };
      };
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        services.nebula.networks.${network} = {
          package = pkgs.callPackage ../../../packages/nebula.nix { };
          inherit (cfg) ca cert key;
          settings = lib.optionalAttrs (cfg.blocklist != [ ]) { pki.blocklist = cfg.blocklist; };
        };
        security.pki.certificateFiles = lib.mkIf cfg.trustCA.enable [ cfg.trustCA.bundle ];
        networking.firewall.interfaces."nebula.${network}".allowedTCPPorts = inboundTcpPorts;
      }
      (lib.mkIf cfg.ssh.trustPeers {
        services.openssh.enable = lib.mkDefault true;

        # Drop overlay-subnet source addresses arriving outside nebula.mycelium
        # or lo so LAN or WAN packets cannot spoof a peer to Match Address.
        networking.firewall = lib.mkIf config.networking.firewall.enable (
          lib.mkMerge [
            (lib.mkIf config.networking.nftables.enable {
              extraInputRules = ''
                iifname != { "lo", "nebula.${network}" } ip saddr ${cfg.subnet} drop
              '';
            })
            (lib.mkIf (!config.networking.nftables.enable) {
              extraCommands = ''
                iptables -w -N mycelium-antispoof 2>/dev/null || iptables -w -F mycelium-antispoof
                iptables -w -A mycelium-antispoof -i lo -j RETURN
                iptables -w -A mycelium-antispoof -i nebula.${network} -j RETURN
                iptables -w -A mycelium-antispoof -s ${cfg.subnet} -j DROP
                iptables -w -I nixos-fw 1 -j mycelium-antispoof
              '';
              extraStopCommands = ''
                iptables -w -F mycelium-antispoof 2>/dev/null || true
                iptables -w -X mycelium-antispoof 2>/dev/null || true
              '';
            })
          ]
        );

        security.pam.services.sshd.rules.auth.mycelium-peer = lib.mkIf config.services.openssh.enable {
          order = 10000;
          control = "sufficient";
          modulePath = "${pkgs.pam}/lib/security/pam_access.so";
          args = [
            "accessfile=${myceliumPamAccess}"
            "nodefgroup"
            "noaudit"
            "nodns"
          ];
        };

        services.openssh.extraConfig = lib.mkIf config.services.openssh.enable (
          lib.mkAfter ''
            Match Address ${cfg.subnet} LocalAddress ${cfg.subnet}
              KbdInteractiveAuthentication yes
              PasswordAuthentication yes
              PermitEmptyPasswords yes
              ${lib.optionalString (
                (config.services.openssh.settings.PermitRootLogin or "prohibit-password") != "no"
              ) "PermitRootLogin yes"}
          ''
        );
      })
      # Hosts without sops-nix (the lighthouse) have no `sops` option to define.
      (lib.optionalAttrs (options ? sops) {
        sops.secrets = lib.mkIf (cfg.sopsFile != null) (
          lib.genAttrs
            [
              "nebula-ca"
              "nebula-cert"
              "nebula-key"
            ]
            (key: {
              inherit (cfg) sopsFile;
              inherit key;
              group = "nebula-${network}";
              mode = "0440";
              restartUnits = [ "nebula@${network}.service" ];
            })
        );
      })
      (lib.mkIf (cfg.sopsFile != null) {
        assertions = [
          {
            assertion = options ? sops;
            message = "dev.johnrinehart.mycelium.sopsFile needs sops-nix.";
          }
        ];
        dev.johnrinehart.mycelium = {
          ca = config.sops.secrets.nebula-ca.path;
          cert = config.sops.secrets.nebula-cert.path;
          key = config.sops.secrets.nebula-key.path;
        };
      })
      (lib.mkIf (cfg.role == "peer") {
        services.nebula.networks.${network} = {
          lighthouses = [ lighthouse ] ++ map (lh: lh.address) cfg.extraLighthouses;
          staticHostMap = {
            ${lighthouse} = [ cfg.lighthouse.endpoint ];
          }
          // extraStaticHostMap;
          listen.port = 0;
          relays = [ lighthouse ] ++ extraRelayAddrs;
          settings = {
            punchy = {
              punch = true;
              respond = true;
            };
            # A laptop's tunnel to the lighthouse/relay is replaced whenever it sleeps or changes networks, and
            # relayed tunnels left idle across that lose their relay. Dropping idle tunnels means the next use builds a
            # fresh one instead of reviving a dead one.
            tunnels = {
              drop_inactive = true;
              inactivity_timeout = "5m";
            };
            # Seconds. Dead tunnel detection takes about connection_alive_interval + pending_deletion_interval, during
            # which a dead tunnel black holes traffic (defaults 5 + 10).
            timers = {
              connection_alive_interval = 2;
              pending_deletion_interval = 3;
            };
          };
          # The lighthouse lacks the peer group and cannot initiate peer connections.
          firewall.inbound = peerRules cfg.firewall.inbound;
          firewall.outbound =
            lib.optionals cfg.firewall.allowPeerHTTPS (peerRules [
              {
                port = "443";
                proto = "tcp";
              }
            ])
            ++ [
              (toLighthouse "icmp" "any")
              (toLighthouse "tcp" "22")
              (toLighthouse "udp" "53")
              (toLighthouse "tcp" "53")
              (toLighthouse "tcp" "443")
              (toLighthouse "tcp" "8443")
            ]
            ++ toExtraLighthouses
            ++ peerRules (
              [
                {
                  port = "any";
                  proto = "icmp";
                }
              ]
              ++ map (port: {
                inherit port;
                proto = "tcp";
              }) cfg.firewall.peerSshPorts
            );
        };
        dev.johnrinehart.nebula.networks.${network}.dns = {
          enable = true;
          server = lighthouse;
          extraServers = map (lh: lh.address) cfg.extraLighthouses;
          domains = [
            "mycelium.nebula.johnrinehart.dev"
            "mycelium.internal"
          ];
        };
        networking.hosts = builtins.listToAttrs (
          map (lh: {
            name = lh.address;
            value = [
              "${lh.name}.mycelium.internal"
              "${lh.name}.mycelium.nebula.johnrinehart.dev"
            ];
          }) (builtins.filter (lh: lh.name != null) cfg.extraLighthouses)
        );
        # Overlay peers already ride an encrypted Nebula tunnel; skip OpenSSH's
        # 20 ms keystroke-timing quantization for interactive responsiveness.
        programs.ssh.extraConfig = lib.mkAfter ''
          Host *.mycelium.internal
            ObscureKeystrokeTiming no
        '';
      })
      (lib.mkIf (cfg.role == "lighthouse") {
        services.nebula.networks.${network} = {
          isLighthouse = true;
          isRelay = true;
          listen.port = 4242;
          # The lighthouse only accepts peer connections. Its outbound rules stay empty.
          firewall.inbound = peerRules (
            cfg.firewall.inbound
            ++ [
              {
                port = "53";
                proto = "udp";
              }
              {
                port = "53";
                proto = "tcp";
              }
              {
                port = "443";
                proto = "tcp";
              }
            ]
          );
        };
        dev.johnrinehart.nebula.registry = {
          enable = true;
          parentDomain = "nebula.johnrinehart.dev";
          inherit (cfg.registry) acme upstreamResolvers;
          networks.${network} = {
            address = lighthouse;
            inherit (cfg.registry) consolePort adminGroups staticRecords;
            aliases = [ "mycelium.internal" ];
          };
        };
        # Credentials arrive outside Nix. Check the certificate group on every start.
        systemd.services."nebula@${network}".serviceConfig.ExecStartPre = [
          (pkgs.writeShellScript "nebula-${network}-lighthouse-not-peer" ''
            set -euo pipefail
            cert=${lib.escapeShellArg config.services.nebula.networks.${network}.cert}
            groups=$(${
              lib.getExe' config.services.nebula.networks.${network}.package "nebula-cert"
            } print -json -path "$cert" | ${lib.getExe pkgs.jq} -r '(if type == "array" then .[0] else . end).details.groups // [] | .[]')
            if printf '%s\n' "$groups" | grep -qxF ${lib.escapeShellArg cfg.peerGroup}; then
              echo "refusing to start: lighthouse certificate $cert is in group '${cfg.peerGroup}'; re-sign it without that group" >&2
              exit 1
            fi
          '')
        ];
      })
    ]
  );
}
