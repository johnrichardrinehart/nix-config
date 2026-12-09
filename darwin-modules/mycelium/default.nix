{
  config,
  lib,
  options,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.mycelium;
  network = "mycelium";
  lighthouse = cfg.lighthouse.address;
  extraRelayAddrs = map (lh: lh.address) (builtins.filter (lh: lh.relay) cfg.extraLighthouses);
  allLighthouseAddrs = [ lighthouse ] ++ map (lh: lh.address) cfg.extraLighthouses;
  allStaticHostMap = {
    ${lighthouse} = [ cfg.lighthouse.endpoint ];
  }
  // builtins.listToAttrs (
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
  extraLighthouseType = lib.types.submodule {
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
  };

  yamlFormat = pkgs.formats.yaml { };
  nebulaSettings = {
    pki = {
      inherit (cfg) ca cert key;
    }
    // lib.optionalAttrs (cfg.blocklist != [ ]) {
      inherit (cfg) blocklist;
    };
    static_host_map = allStaticHostMap;
    lighthouse = {
      am_lighthouse = false;
      hosts = allLighthouseAddrs;
    };
    listen = {
      host = "0.0.0.0";
      port = 0;
    };
    punchy = {
      punch = true;
      respond = true;
    };
    relay = {
      am_relay = false;
      use_relays = true;
      relays = [ lighthouse ] ++ extraRelayAddrs;
    };
    # A laptop's tunnel to the lighthouse/relay is replaced whenever it sleeps
    # or changes networks. Dropping idle tunnels forces a fresh handshake on
    # next use instead of sending into a stale relayed tunnel.
    tunnels = {
      drop_inactive = true;
      inactivity_timeout = "5m";
    };
    timers = {
      connection_alive_interval = 2;
      pending_deletion_interval = 3;
    };
    # Omit tun.dev unless explicitly configured so Darwin assigns the next
    # available utun interface without colliding with other VPN clients.
    tun = {
      disabled = false;
      drop_local_broadcast = false;
      drop_multicast = false;
      tx_queue = 500;
      mtu = 1300;
    }
    // lib.optionalAttrs (cfg.tun.device != null) {
      dev = cfg.tun.device;
    };
    logging = {
      level = "info";
      format = "text";
    };
    firewall = {
      outbound_action = "drop";
      inbound_action = "drop";
      conntrack = {
        tcp_timeout = "12m";
        udp_timeout = "3m";
        default_timeout = "10m";
      };
      inbound = peerRules cfg.firewall.inbound;
      outbound =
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
  };
  nebulaConfig = yamlFormat.generate "nebula-${network}.yml" nebulaSettings;

  # Wait until sops-install-secrets materializes credentials on boot or first
  # activation before exec'ing Nebula.
  nebulaRun = pkgs.writeScript "nebula-${network}-run" ''
    #!/bin/sh
    set -eu
    while [ ! -r ${lib.escapeShellArg cfg.ca} ] \
       || [ ! -r ${lib.escapeShellArg cfg.cert} ] \
       || [ ! -r ${lib.escapeShellArg cfg.key} ]; do
      sleep 1
    done
    exec ${cfg.package}/bin/nebula -config ${nebulaConfig}
  '';

  resolverText = lib.concatMapStringsSep "\n" (addr: "nameserver ${addr}") allLighthouseAddrs + "\n";
  daemonLabel = "${config.launchd.labelPrefix}.nebula-${network}";
  secretHashStamp = "/var/run/nebula-${network}.secret-hash";
in
{
  options.dev.johnrinehart.mycelium = {
    enable = lib.mkEnableOption "Mycelium Nebula VPN peer daemon on macOS";

    package = lib.mkOption {
      type = lib.types.package;
      default = pkgs.callPackage ../../packages/nebula.nix { };
      defaultText = lib.literalExpression "pkgs.callPackage ../../packages/nebula.nix { }";
      description = "Nebula package executed by the Mycelium launchd daemon.";
    };

    sopsFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        SOPS file holding `nebula-ca`, `nebula-cert`, and `nebula-key`.
        When set, sops-nix decrypts them into /run/secrets as 0400 root:wheel
        and wires `ca`, `cert`, and `key`.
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

    blocklist = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = import ../../nixos-modules/nebula/mycelium/blocklist.nix;
      description = "Revoked Mycelium certificate fingerprints.";
    };

    lighthouse = {
      address = lib.mkOption {
        type = lib.types.str;
        default = "10.77.0.1";
        description = "Primary Mycelium lighthouse overlay address.";
      };
      endpoint = lib.mkOption {
        type = lib.types.str;
        default = "nebula-lighthouse.johnrinehart.dev:4242";
        description = "Primary Mycelium lighthouse public host and UDP port.";
      };
    };

    extraLighthouses = lib.mkOption {
      type = lib.types.listOf extraLighthouseType;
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

    tun = {
      device = lib.mkOption {
        type = lib.types.nullOr lib.types.str;
        default = null;
        example = "utun77";
        description = ''
          Optional macOS utun device name (`utunN`). When null, macOS allocates
          the next available utun device dynamically.
        '';
      };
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

    dns = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Route private Mycelium DNS zones through /etc/resolver.";
      };
      domains = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "mycelium.internal"
          "mycelium.nebula.johnrinehart.dev"
        ];
        description = "Private DNS zones routed to Mycelium lighthouses.";
      };
    };

    trustCA = {
      enable = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = "Install the Mycelium TLS CA in /etc/ssl/certs/ca-certificates.crt.";
      };
      bundle = lib.mkOption {
        type = lib.types.path;
        default = ../../nixos-modules/nebula/mycelium/mycelium-tls-ca.crt;
        description = "Public TLS CA bundle trusted for Mycelium HTTPS services.";
      };
    };

    logPath = lib.mkOption {
      type = lib.types.str;
      default = "/var/log/nebula-${network}.log";
      description = "Path for combined stdout and stderr logs from the launchd daemon.";
    };

    generatedConfig = lib.mkOption {
      type = lib.types.attrs;
      internal = true;
      readOnly = true;
      default = nebulaSettings;
      description = "Evaluated Nebula configuration attribute set written to YAML.";
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        environment.systemPackages = [ cfg.package ];

        security.pki.certificateFiles = lib.mkIf cfg.trustCA.enable [ cfg.trustCA.bundle ];

        # Overlay peers already ride an encrypted Nebula tunnel; skip OpenSSH's
        # 20 ms keystroke-timing quantization for interactive responsiveness.
        programs.ssh.extraConfig = lib.mkAfter ''
          Host *.mycelium.internal
            ObscureKeystrokeTiming no
        '';

        launchd.daemons."nebula-${network}".serviceConfig = {
          ProgramArguments = [ "${nebulaRun}" ];
          KeepAlive = true;
          RunAtLoad = true;
          ThrottleInterval = 5;
          StandardOutPath = cfg.logPath;
          StandardErrorPath = cfg.logPath;
        };

        # Serialize with launchd's org.nixos.sops-install-secrets before
        # sops-nix's postActivation (mkAfter, priority 1500) runs. On first
        # activation both invoke sops-install-secrets concurrently and race on
        # /run/secrets.d/age-keys.txt.
        system.activationScripts.postActivation.text = lib.mkMerge [
          (lib.mkIf (cfg.sopsFile != null) (
            lib.mkOrder 1400 ''
              sops_wait=0
              while /bin/launchctl print system/${config.launchd.labelPrefix}.sops-install-secrets 2>/dev/null \
                | /usr/bin/grep -q 'state = running' \
                && [ "$sops_wait" -lt 30 ]; do
                /bin/sleep 0.2
                sops_wait=$((sops_wait + 1))
              done
            ''
          ))
          # Run after sops-nix's postActivation (mkAfter, priority 1500) so
          # secret rotation restarts Nebula without interrupting unchanged runs.
          (lib.mkOrder 1600 ''
            if [ -r ${lib.escapeShellArg cfg.ca} ] \
               && [ -r ${lib.escapeShellArg cfg.cert} ] \
               && [ -r ${lib.escapeShellArg cfg.key} ]; then
              new_hash=$(/usr/bin/shasum -a 256 ${lib.escapeShellArg cfg.ca} ${lib.escapeShellArg cfg.cert} ${lib.escapeShellArg cfg.key} | /usr/bin/shasum -a 256 | /usr/bin/awk '{print $1}')
              old_hash=""
              if [ -f ${secretHashStamp} ]; then
                old_hash=$(/bin/cat ${secretHashStamp})
              fi
              printf '%s\n' "$new_hash" > ${secretHashStamp}
              if [ -n "$old_hash" ] && [ "$old_hash" != "$new_hash" ]; then
                echo "restarting ${daemonLabel} after credential update..." >&2
                /bin/launchctl kickstart -k system/${daemonLabel} || true
              fi
            fi
          '')
        ];
      }

      (lib.mkIf cfg.dns.enable {
        environment.etc = builtins.listToAttrs (
          map (domain: {
            name = "resolver/${domain}";
            value.text = resolverText;
          }) cfg.dns.domains
        );

        # macOS reads every file in /etc/resolver, so remove backup files left
        # by initial nix-darwin adoption.
        system.activationScripts.etc.text = lib.mkAfter (
          lib.concatMapStrings (domain: ''
            rm -f /etc/resolver/${lib.escapeShellArg domain}.before-nix-darwin*
          '') cfg.dns.domains
        );
      })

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
              owner = "root";
              group = "wheel";
              mode = "0400";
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
    ]
  );
}
