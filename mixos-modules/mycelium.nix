{
  config,
  lib,
  options,
  pkgs,
  ...
}:
let
  cfg = config.dev.johnrinehart.mycelium;
  lhSvc = cfg.lighthouseService;
  regCfg = cfg.registry;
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
  commonSettings = {
    listen = {
      host = "0.0.0.0";
      port = cfg.listenPort;
    };
    punchy = {
      punch = true;
      respond = true;
    };
    tunnels = {
      drop_inactive = true;
      inactivity_timeout = "5m";
    };
    timers = {
      connection_alive_interval = 2;
      pending_deletion_interval = 3;
    };
    tun = {
      disabled = false;
      dev = "nebula.mycelium";
      drop_local_broadcast = false;
      drop_multicast = false;
      tx_queue = 500;
      mtu = 1300;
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
        if cfg.role == "lighthouse" then
          [ ]
        else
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
  };
  roleSettings =
    if cfg.role == "lighthouse" then
      {
        lighthouse.am_lighthouse = true;
        relay = {
          am_relay = cfg.relay.enable;
          use_relays = false;
        };
      }
    else
      {
        static_host_map = allStaticHostMap;
        lighthouse = {
          am_lighthouse = false;
          hosts = allLighthouseAddrs;
        };
        relay = {
          am_relay = false;
          use_relays = true;
          relays = [ lighthouse ] ++ extraRelayAddrs;
        };
      };

  lhCertGuard = certPath: ''
    # Enforce that a strict lighthouse certificate never carries the peer group
    # when nebula-cert is present on-device (uz801-deploy also enforces this on the host).
    if [ -x ${cfg.package}/bin/nebula-cert ] && ${cfg.package}/bin/nebula-cert print -json -path ${lib.escapeShellArg certPath} \
      | grep -Eq '"groups":\[[^]]*"${cfg.peerGroup}"'; then
      echo "refusing to start: lighthouse certificate ${certPath} is in group '${cfg.peerGroup}'; re-sign it without that group" >&2
      exit 1
    fi
  '';

  # Strip Go symbol/DWARF tables (-s -w) and build only cmd/nebula (omitting the
  # 6.8 MiB nebula-cert CLI) so Nebula adds ~3 MiB compressed to the EROFS image.
  slimNebula = pkgs.nebula.overrideAttrs (old: {
    subPackages = [ "cmd/nebula" ];
    ldflags = (old.ldflags or [ ]) ++ [
      "-s"
      "-w"
    ];
  });

  nebulaFormat = pkgs.buildPackages.formats.yaml { };
  jsonFormat = pkgs.buildPackages.formats.json { };
  consoleDir = "/state/nebula-console";
  regStateDir = regCfg.stateDir;
  consoleUser = "registry";
  regPackage = regCfg.package;
  registryConfig = jsonFormat.generate "nebula-registry.json" {
    stateDir = regStateDir;
    inherit consoleUser;
    inherit (regCfg)
      pollInterval
      offlineAfterPolls
      eventRetentionDays
      upstreamResolvers
      ;
    ssh = "/sbin/dbclient";
    tls = {
      inherit (regCfg.tls) certFile keyFile;
      port = regCfg.httpsPort;
    };
    networks.mycelium = {
      inherit (regCfg)
        address
        interface
        consolePort
        dnsPort
        localDnsPort
        domain
        aliases
        site
        adminGroups
        staticRecords
        ;
    };
  };

  consolePrepScript = ''
    mkdir -p ${regStateDir} /run/nebula-lighthouse.d
    chmod 0750 ${regStateDir}
    if [ ! -s ${consoleDir}/host_key ]; then
      uz801-state-rw sh -c 'mkdir -p ${consoleDir} && chmod 0700 ${consoleDir} && ${regPackage}/bin/nebula-registry --keygen-ecdsa ${consoleDir}/host_key'
    fi
    if [ ! -s ${regStateDir}/client_key ]; then
      /sbin/dropbearkey -t ed25519 -f ${regStateDir}/client_key >/dev/null
      chmod 0600 ${regStateDir}/client_key
    fi
    client_pub=$(/sbin/dropbearkey -y -f ${regStateDir}/client_key | awk '/^ssh-ed25519 / {print $1 " " $2}')
    ln -sf /etc/nebula/lighthouse.yml /run/nebula-lighthouse.d/00-base.yml
    printf '{"sshd":{"enabled":true,"listen":"127.0.0.1:%s","host_key":"%s/host_key","authorized_users":[{"user":"%s","keys":["%s"]}]}}\n' \
      ${toString regCfg.consolePort} ${consoleDir} ${consoleUser} "$client_pub" \
      > /run/nebula-lighthouse.d/50-console.yml
  '';

  regServiceRun = pkgs.writeScript "nebula-registry-run" ''
    #!/bin/sh
    mkdir -p ${regStateDir} /run/nebula
    chmod 0750 ${regStateDir}
    ${lib.optionalString (cfg.identityFile != null) ''
      while [ ! -r ${lib.escapeShellArg cfg.identityFile} ]; do
        sleep 1
      done
      # shellcheck disable=SC1090
      . ${lib.escapeShellArg cfg.identityFile}
      site="''${LH_SITE:-${regCfg.site}}"
      addr="''${LH_ADDRESS:-${regCfg.address}}"
      sed \
        -e "s|__LH_ADDRESS__|$addr|g" \
        -e "s|__LH_SITE__|$site|g" \
        /etc/nebula/registry.json > /run/nebula/registry.json
      reg_conf=/run/nebula/registry.json
    ''}
    ${lib.optionalString (cfg.identityFile == null) ''
      site=${lib.escapeShellArg regCfg.site}
      reg_conf=/etc/nebula/registry.json
    ''}
    ${lib.optionalString (regCfg.tls.sopsFile == null) ''
      if [ ! -s ${lib.escapeShellArg regCfg.tls.certFile} ] || [ ! -s ${lib.escapeShellArg regCfg.tls.keyFile} ]; then
        ${regPackage}/bin/nebula-registry --self-signed \
          ${lib.escapeShellArg regCfg.tls.certFile} \
          ${lib.escapeShellArg regCfg.tls.keyFile} \
          "$site"
      fi
    ''}
    while [ ! -r ${lib.escapeShellArg regCfg.tls.certFile} ] \
       || [ ! -r ${lib.escapeShellArg regCfg.tls.keyFile} ] \
       || [ ! -r ${regStateDir}/client_key ] \
       ${
         lib.optionalString (
           regCfg.interface != ""
         ) "|| ! ip link show ${lib.escapeShellArg regCfg.interface} >/dev/null 2>&1"
       }; do
      sleep 1
    done
    exec ${regPackage}/bin/nebula-registry --config "$reg_conf"
  '';

  lhTunDev = "nebula.lh";
  lhServiceConfig = nebulaFormat.generate "nebula-lighthouse.yml" {
    pki = {
      inherit (lhSvc) ca cert key;
    }
    // lib.optionalAttrs (cfg.blocklist != [ ]) {
      inherit (cfg) blocklist;
    };
    lighthouse.am_lighthouse = true;
    listen = {
      host = "0.0.0.0";
      port = lhSvc.listenPort;
    };
    punchy = {
      punch = true;
      respond = true;
    };
    relay = {
      am_relay = lhSvc.relay.enable;
      use_relays = false;
    };
    tunnels = {
      drop_inactive = true;
      inactivity_timeout = "5m";
    };
    timers = {
      connection_alive_interval = 2;
      pending_deletion_interval = 3;
    };
    # When the peer registry is enabled on the lighthouse, open a dedicated
    # lighthouse TUN (nebula.lh) so peers reach HTTPS/DNS on the lighthouse's
    # own overlay IP rather than the colocated peer identity.
    tun =
      if regCfg.enable then
        {
          disabled = false;
          dev = lhTunDev;
          drop_local_broadcast = false;
          drop_multicast = false;
          tx_queue = 500;
          mtu = 1300;
        }
      else
        {
          disabled = true;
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
      inbound = lib.optionals regCfg.enable (
        peerRules (
          [
            {
              port = "any";
              proto = "icmp";
            }
            {
              port = toString regCfg.httpsPort;
              proto = "tcp";
            }
          ]
          ++ lib.optionals (regCfg.dnsPort > 0) [
            {
              port = toString regCfg.dnsPort;
              proto = "udp";
            }
            {
              port = toString regCfg.dnsPort;
              proto = "tcp";
            }
          ]
        )
      );
      outbound = [ ];
    };
  };

  lhRouteMetricFix = ''
    # Move the lighthouse TUN route to metric 200 (using BusyBox-compatible ip
    # syntax) and ensure the peer TUN (nebula.mycelium) owns the metric-0 route,
    # regardless of which Nebula service opens its TUN first.
    (
      i=0
      while [ "$i" -lt 40 ]; do
        subnet=$(ip -4 route show dev ${lhTunDev} 2>/dev/null | awk 'NR==1 {print $1}')
        lh_ip=$(ip -4 -o addr show dev ${lhTunDev} 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}')
        if [ -n "$subnet" ] && [ -n "$lh_ip" ]; then
          [ -w /proc/sys/net/ipv4/conf/${lhTunDev}/rp_filter ] && echo 0 > /proc/sys/net/ipv4/conf/${lhTunDev}/rp_filter 2>/dev/null || true
          ip route replace "$subnet" dev ${lhTunDev} src "$lh_ip" metric 200 2>/dev/null || true
          ip route del "$subnet" dev ${lhTunDev} metric 0 2>/dev/null || true
          peer_ip=$(ip -4 -o addr show dev nebula.mycelium 2>/dev/null | awk '{split($4,a,"/"); print a[1]; exit}')
          if [ -n "$peer_ip" ]; then
            ip route replace "$subnet" dev nebula.mycelium src "$peer_ip" metric 0 2>/dev/null || true
            break
          fi
        fi
        sleep 0.5
        i=$((i + 1))
      done
    ) &
  '';

  lhServiceRun = pkgs.writeScript "nebula-lighthouse-run" ''
    #!/bin/sh
    while [ ! -r ${lib.escapeShellArg lhSvc.ca} ] \
       || [ ! -r ${lib.escapeShellArg lhSvc.cert} ] \
       || [ ! -r ${lib.escapeShellArg lhSvc.key} ] \
       ${
         lib.optionalString (cfg.identityFile != null) "|| [ ! -r ${lib.escapeShellArg cfg.identityFile} ] "
       } \
       || ! ip -4 route show default 2>/dev/null | grep -q '^default'; do
      sleep 1
    done
    # Wait briefly for ntpd to step the RTC-less clock so cert validity passes on first handshake.
    waited=0
    while [ "$(date +%Y)" -lt 2025 ] && [ "$waited" -lt 20 ]; do
      sleep 0.5
      waited=$((waited + 1))
    done
    ${lhCertGuard lhSvc.cert}
    mkdir -p /run/nebula-lighthouse.d
    ln -sf /etc/nebula/lighthouse.yml /run/nebula-lighthouse.d/00-base.yml
    ${lib.optionalString (cfg.identityFile != null) ''
      # shellcheck disable=SC1090
      . ${lib.escapeShellArg cfg.identityFile}
      if [ -n "''${LH_LISTEN_PORT:-}" ]; then
        printf '{"listen":{"port":%s}}\n' "$LH_LISTEN_PORT" > /run/nebula-lighthouse.d/10-identity.yml
      fi
    ''}
    ${lib.optionalString regCfg.enable consolePrepScript}
    ${lib.optionalString regCfg.enable lhRouteMetricFix}
    exec ${cfg.package}/bin/nebula -config ${
      if regCfg.enable || cfg.identityFile != null then
        "/run/nebula-lighthouse.d"
      else
        "/etc/nebula/lighthouse.yml"
    }
  '';

  primaryConfig = nebulaFormat.generate "nebula-config.yml" (
    lib.recursiveUpdate (lib.recursiveUpdate commonSettings roleSettings) {
      pki = {
        inherit (cfg) ca cert key;
      }
      // lib.optionalAttrs (cfg.blocklist != [ ]) {
        inherit (cfg) blocklist;
      };
    }
  );

  primaryRun = pkgs.writeScript "nebula-run" ''
    #!/bin/sh
    mkdir -p /state/nebula /run/nebula
    while [ ! -r ${lib.escapeShellArg cfg.ca} ] \
       || [ ! -r ${lib.escapeShellArg cfg.cert} ] \
       || [ ! -r ${lib.escapeShellArg cfg.key} ] \
       ${
         lib.optionalString (cfg.identityFile != null) "|| [ ! -r ${lib.escapeShellArg cfg.identityFile} ] "
       } \
       || ! ip -4 route show default 2>/dev/null | grep -q '^default'; do
      sleep 1
    done
    # Wait briefly for ntpd to step the RTC-less clock so cert validity passes on first handshake.
    waited=0
    while [ "$(date +%Y)" -lt 2025 ] && [ "$waited" -lt 20 ]; do
      sleep 0.5
      waited=$((waited + 1))
    done
    ${lib.optionalString (cfg.role == "lighthouse") (lhCertGuard cfg.cert)}
    nebula_conf=/etc/nebula/config.yml
    ${lib.optionalString (cfg.identityFile != null) ''
      # shellcheck disable=SC1090
      . ${lib.escapeShellArg cfg.identityFile}
      if [ -n "''${LH_ADDRESS:-}" ] && [ -n "''${LH_LISTEN_PORT:-}" ]; then
        # Route the colocated lighthouse over loopback to avoid router NAT hairpinning.
        awk -v ip="$LH_ADDRESS" -v ep="127.0.0.1:$LH_LISTEN_PORT" '
          $0 ~ "^  " ip ":$" || $0 ~ "^  \"" ip "\":$" { hit=1; print; next }
          hit && $0 ~ "^  - " { print "  - " ep; hit=0; next }
          hit && $0 ~ "^    - " { print "    - " ep; hit=0; next }
          { hit=0; print }
        ' /etc/nebula/config.yml > /run/nebula/config.yml
        nebula_conf=/run/nebula/config.yml
      fi
    ''}
    ${lib.optionalString cfg.ssh.trustPeers ''
      # Enforce strict rp_filter on untrusted interfaces so spoofed overlay IPs
      # cannot reach Dropbear's trusted-interface auth on nebula.mycelium.
      for dev in wlan0 usb0; do
        [ -w "/proc/sys/net/ipv4/conf/$dev/rp_filter" ] && echo 1 > "/proc/sys/net/ipv4/conf/$dev/rp_filter" 2>/dev/null || true
      done
    ''}
    exec ${cfg.package}/bin/nebula -config "$nebula_conf"
  '';
in
{
  options.dev.johnrinehart.mycelium = {
    enable = lib.mkEnableOption "Mycelium Nebula policy for MixOS";

    package = lib.mkOption {
      type = lib.types.package;
      default = slimNebula;
      defaultText = lib.literalExpression "slimNebula";
      description = "Nebula package installed and executed by Mycelium services.";
    };

    identityFile = lib.mkOption {
      type = lib.types.nullOr lib.types.str;
      default = null;
      description = ''
        Optional runtime env file under /state (for example /state/nebula/identity.env)
        defining LH_ADDRESS, LH_LISTEN_PORT, and LH_SITE so multiple boards share
        an identical image hash.
      '';
    };

    role = lib.mkOption {
      type = lib.types.enum [
        "peer"
        "lighthouse"
      ];
      default = "peer";
      description = "This host's primary role in the Mycelium VPN.";
    };

    listenPort = lib.mkOption {
      type = lib.types.port;
      default = if cfg.role == "lighthouse" then 4242 else 0;
      defaultText = lib.literalExpression ''if cfg.role == "lighthouse" then 4242 else 0'';
      description = "UDP port the primary Nebula instance listens on (4242 for lighthouses, ephemeral 0 for peers).";
    };

    relay.enable = lib.mkOption {
      type = lib.types.bool;
      default = false;
      description = "When role is lighthouse, allow relaying peer traffic (am_relay).";
    };

    sopsFile = lib.mkOption {
      type = lib.types.nullOr lib.types.path;
      default = null;
      description = ''
        SOPS file containing `nebula-ca`, `nebula-cert`, and `nebula-key`.
        When set, `uz801-deploy` decrypts them on the deploying host into
        /state/secrets and wires ca, cert, and key automatically.
      '';
    };

    ca = lib.mkOption {
      type = lib.types.str;
      default = "/state/nebula/ca.crt";
      description = "On-device path to the Nebula CA certificate bundle.";
    };

    cert = lib.mkOption {
      type = lib.types.str;
      default = "/state/nebula/host.crt";
      description = "On-device path to this host's Nebula certificate.";
    };

    key = lib.mkOption {
      type = lib.types.str;
      default = "/state/nebula/host.key";
      description = "On-device path to this host's Nebula private key.";
    };

    lighthouseService = {
      enable = lib.mkEnableOption "separate headless strict lighthouse Nebula process (tun.disabled = true) alongside a peer instance";

      listenPort = lib.mkOption {
        type = lib.types.port;
        default = 4242;
        description = "UDP port the separate headless lighthouse listens on.";
      };

      relay.enable = lib.mkOption {
        type = lib.types.bool;
        default = false;
        description = "Allow the separate headless lighthouse to relay peer traffic (am_relay).";
      };

      sopsFile = lib.mkOption {
        type = lib.types.nullOr lib.types.path;
        default = cfg.sopsFile;
        defaultText = lib.literalExpression "config.dev.johnrinehart.mycelium.sopsFile";
        description = "SOPS file holding the headless lighthouse certificate and key.";
      };

      certKey = lib.mkOption {
        type = lib.types.str;
        default = "nebula-lighthouse-cert";
        description = "Top-level YAML key in sopsFile for the headless lighthouse certificate.";
      };

      keyKey = lib.mkOption {
        type = lib.types.str;
        default = "nebula-lighthouse-key";
        description = "Top-level YAML key in sopsFile for the headless lighthouse private key.";
      };

      ca = lib.mkOption {
        type = lib.types.str;
        default = cfg.ca;
        defaultText = lib.literalExpression "config.dev.johnrinehart.mycelium.ca";
        description = "On-device path to the Nebula CA certificate for the headless lighthouse.";
      };

      cert = lib.mkOption {
        type = lib.types.str;
        default = "/state/nebula-lighthouse/host.crt";
        description = "On-device path to the headless lighthouse certificate.";
      };

      key = lib.mkOption {
        type = lib.types.str;
        default = "/state/nebula-lighthouse/host.key";
        description = "On-device path to the headless lighthouse private key.";
      };
    };

    peerGroup = lib.mkOption {
      type = lib.types.str;
      default = "peer";
      description = "Certificate group that permits connections between Mycelium peers.";
    };

    ssh = {
      trustPeers = lib.mkOption {
        type = lib.types.bool;
        default = true;
        description = ''
          Allow passwordless SSH logins from Mycelium peers on nebula.mycelium,
          relying on Nebula mutual certificate authentication and strict
          rp_filter on untrusted interfaces (wlan0, usb0).
        '';
      };
    };

    blocklist = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = import ../nixos-modules/nebula/mycelium/blocklist.nix;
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
          address = "10.77.0.10";
          endpoint = "uz801-0.nebula.johnrinehart.dev:4242";
          relay = true;
        }
        {
          address = "10.77.0.12";
          endpoint = "uz801-1.nebula.johnrinehart.dev:4243";
          relay = true;
        }
        {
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
        description = "Install the Mycelium TLS CA in /etc/ssl/certs/ca-certificates.crt.";
      };
      bundle = lib.mkOption {
        type = lib.types.path;
        default = ../nixos-modules/nebula/mycelium/mycelium-tls-ca.crt;
        description = "Public TLS CA bundle trusted for Mycelium HTTPS services.";
      };
    };

    registry = {
      enable = lib.mkEnableOption "lightweight C Nebula peer registry dashboard on this host";

      stateDir = lib.mkOption {
        type = lib.types.str;
        default = "/state/nebula-registry";
        description = "Directory holding nebula-registry runtime state (registry.json and console client_key). Set to /run/nebula-registry to avoid eMMC writes.";
      };

      package = lib.mkOption {
        type = lib.types.package;
        # Match nixos-uz801's lib-only mbedtls override so the image reuses the
        # existing mbedtls store path instead of pulling a second 14 MiB copy.
        default = pkgs.callPackage ../packages/nebula-registry {
          mbedtls = pkgs.mbedtls.overrideAttrs (old: {
            cmakeFlags = (old.cmakeFlags or [ ]) ++ [
              "-DENABLE_PROGRAMS=OFF"
              "-DENABLE_TESTING=OFF"
            ];
            postConfigure = "";
          });
        };
        defaultText = lib.literalExpression "pkgs.callPackage ../packages/nebula-registry { }";
        description = "The nebula-registry package to run.";
      };

      address = lib.mkOption {
        type = lib.types.str;
        default = "__LH_ADDRESS__";
        description = "Overlay IPv4 address of the lighthouse TUN interface to bind HTTPS and DNS (or __LH_ADDRESS__ when supplied by identityFile).";
      };

      interface = lib.mkOption {
        type = lib.types.str;
        default = lhTunDev;
        description = "Network interface bound via SO_BINDTODEVICE so replies leave via the lighthouse TUN.";
      };

      staticRecords = lib.mkOption {
        type = lib.types.attrsOf lib.types.str;
        default = { };
        description = "Static DNS label-to-IPv4 records served alongside live Nebula peers.";
      };

      site = lib.mkOption {
        type = lib.types.str;
        default = "__LH_SITE__";
        description = "HTTPS hostname for this host's registry view (or __LH_SITE__ when supplied by identityFile).";
      };

      domain = lib.mkOption {
        type = lib.types.str;
        default = "mycelium.nebula.johnrinehart.dev";
        description = "Primary DNS zone served when dnsPort is nonzero.";
      };

      aliases = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ "mycelium.internal" ];
        description = "Additional private DNS zones served when dnsPort is nonzero.";
      };

      consolePort = lib.mkOption {
        type = lib.types.port;
        default = 2222;
        description = "Localhost SSH port for the headless lighthouse debug console.";
      };

      httpsPort = lib.mkOption {
        type = lib.types.port;
        default = 443;
        description = "HTTPS port for the peer registry web UI and JSON API.";
      };

      dnsPort = lib.mkOption {
        type = lib.types.int;
        default = 0;
        description = "DNS port to serve on the overlay interface (0 disables the overlay DNS listener).";
      };

      localDnsPort = lib.mkOption {
        type = lib.types.int;
        default = 53;
        description = ''
          Loopback DNS port on 127.0.0.1 for local split DNS (0 disables).
          When nonzero, nebula-registry prepends 127.0.0.1 to /etc/resolv.conf,
          answers Mycelium zones locally, and forwards other names to the DHCP
          resolvers and upstreamResolvers.
        '';
      };

      adminGroups = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [ "registry-admin" ];
        description = "Certificate groups permitted to archive and restore offline peers.";
      };

      pollInterval = lib.mkOption {
        type = lib.types.ints.positive;
        default = 10;
        description = "Seconds between debug console polls.";
      };

      offlineAfterPolls = lib.mkOption {
        type = lib.types.ints.positive;
        default = 3;
        description = "Missed polls before a peer is marked offline.";
      };

      eventRetentionDays = lib.mkOption {
        type = lib.types.ints.positive;
        default = 365;
        description = "Days of peer events to keep.";
      };

      upstreamResolvers = lib.mkOption {
        type = lib.types.listOf lib.types.str;
        default = [
          "1.1.1.1"
          "9.9.9.9"
        ];
        description = "Fallback upstream DNS resolvers for queries outside the Mycelium zones.";
      };

      tls = {
        sopsFile = lib.mkOption {
          type = lib.types.nullOr lib.types.path;
          default = null;
          description = "Optional SOPS file holding the HTTPS certificate and key.";
        };
        certKey = lib.mkOption {
          type = lib.types.str;
          default = "tls-cert";
          description = "Top-level YAML key in tls.sopsFile for the HTTPS certificate.";
        };
        keyKey = lib.mkOption {
          type = lib.types.str;
          default = "tls-key";
          description = "Top-level YAML key in tls.sopsFile for the HTTPS private key.";
        };
        certFile = lib.mkOption {
          type = lib.types.str;
          default = "${regStateDir}/server.crt";
          description = "Runtime path to the HTTPS certificate.";
        };
        keyFile = lib.mkOption {
          type = lib.types.str;
          default = "${regStateDir}/server.key";
          description = "Runtime path to the HTTPS private key.";
        };
      };
    };
  };

  config = lib.mkIf cfg.enable (
    lib.mkMerge [
      {
        uz801.extraCaCertificates = lib.mkIf cfg.trustCA.enable [ cfg.trustCA.bundle ];
        uz801.ssh.trustInterface = lib.mkIf cfg.ssh.trustPeers "nebula.mycelium";

        packages = [ cfg.package ];
        etc."nebula/config.yml".source = primaryConfig;
        services.nebula.run = primaryRun;
      }
      (lib.optionalAttrs (options ? sops) {
        sops.secrets = lib.mkMerge [
          (lib.mkIf (cfg.sopsFile != null) {
            nebula-ca = {
              inherit (cfg) sopsFile;
              mode = "0444";
            };
            nebula-cert = {
              inherit (cfg) sopsFile;
              mode = "0444";
            };
            nebula-key = {
              inherit (cfg) sopsFile;
              mode = "0400";
            };
          })
          (lib.mkIf (lhSvc.enable && lhSvc.sopsFile != null) {
            nebula-lighthouse-cert = {
              inherit (lhSvc) sopsFile;
              key = lhSvc.certKey;
              mode = "0444";
            };
            nebula-lighthouse-key = {
              inherit (lhSvc) sopsFile;
              key = lhSvc.keyKey;
              mode = "0400";
            };
          })
          (lib.mkIf (regCfg.enable && regCfg.tls.sopsFile != null) {
            nebula-registry-tls-cert = {
              inherit (regCfg.tls) sopsFile;
              key = regCfg.tls.certKey;
              mode = "0444";
            };
            nebula-registry-tls-key = {
              inherit (regCfg.tls) sopsFile;
              key = regCfg.tls.keyKey;
              mode = "0400";
            };
          })
        ];
      })
      (lib.mkIf (cfg.sopsFile != null) {
        assertions = [
          {
            assertion = options ? sops;
            message = "dev.johnrinehart.mycelium.sopsFile requires mixosModules.sops.";
          }
        ];
        dev.johnrinehart.mycelium = {
          ca = config.sops.secrets.nebula-ca.path;
          cert = config.sops.secrets.nebula-cert.path;
          key = config.sops.secrets.nebula-key.path;
        };
      })
      (lib.mkIf lhSvc.enable {
        assertions = [
          {
            assertion = cfg.role == "peer";
            message = "dev.johnrinehart.mycelium.lighthouseService requires role = \"peer\" so the peer and headless lighthouse do not collide on UDP port.";
          }
          {
            assertion = lhSvc.sopsFile == null || options ? sops;
            message = "dev.johnrinehart.mycelium.lighthouseService.sopsFile requires mixosModules.sops.";
          }
        ];

        dev.johnrinehart.mycelium.lighthouseService = lib.mkIf (lhSvc.sopsFile != null) {
          cert = config.sops.secrets.nebula-lighthouse-cert.path;
          key = config.sops.secrets.nebula-lighthouse-key.path;
        };

        etc."nebula/lighthouse.yml".source = lhServiceConfig;
        services.nebula-lighthouse.run = lhServiceRun;
      })
      (lib.mkIf regCfg.enable {
        assertions = [
          {
            assertion = lhSvc.enable;
            message = "dev.johnrinehart.mycelium.registry currently requires dev.johnrinehart.mycelium.lighthouseService.enable.";
          }
          {
            assertion = regCfg.tls.sopsFile == null || options ? sops;
            message = "dev.johnrinehart.mycelium.registry.tls.sopsFile requires mixosModules.sops.";
          }
        ];

        dev.johnrinehart.mycelium.registry.tls = lib.mkIf (regCfg.tls.sopsFile != null) {
          certFile = config.sops.secrets.nebula-registry-tls-cert.path;
          keyFile = config.sops.secrets.nebula-registry-tls-key.path;
        };

        etc."nebula/registry.json".source = registryConfig;
        services.nebula-registry.run = regServiceRun;
      })
    ]
  );
}
