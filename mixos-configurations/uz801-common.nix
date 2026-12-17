{
  inputs,
  lib,
  pkgs,
  ...
}:
let
  psiPkg =
    (pkgs.callPackage ../packages/psi-goose.nix { psiGooseSrc = inputs.psi-goose; }).withPlugins
      [
        inputs.psi-plugins.packages.${pkgs.stdenv.buildPlatform.system}.claude-pro-max
      ];
  psiTuiAlias = pkgs.runCommand "psi-tui" { } ''
    mkdir -p "$out/bin"
    ln -s "${psiPkg}/bin/psi" "$out/bin/psi-tui"
  '';
  opensshPqClientPkg = pkgs.callPackage ../packages/openssh-pq-client.nix { };
  vakhtaRunnerPkg = pkgs.callPackage ../packages/vakhta-runner.nix {
    vakhtaSrc = inputs.vakhta;
  };
  nebulaVakhtaConfig = pkgs.writeText "nebula-vakhta-uz801.yml" ''
    pki:
      ca: /state/vakhta-nebula/ca.crt
      cert: /state/vakhta-nebula/host.crt
      key: /state/vakhta-nebula/host.key
    static_host_map:
      "10.78.0.1": ["159.89.35.215:4243"]
    lighthouse:
      am_lighthouse: false
      interval: 60
      hosts:
        - "10.78.0.1"
    relay:
      use_relays: true
      relays:
        - "10.78.0.1"
    listen:
      host: 0.0.0.0
      port: 0
    tun:
      disabled: false
      dev: nebula.vakhta
      mtu: 1300
    firewall:
      outbound:
        - port: 8443
          proto: tcp
          groups:
            - control-plane
        - port: 22
          proto: tcp
          groups:
            - runners
        - proto: icmp
          groups:
            - control-plane
            - runners
      inbound:
        - proto: icmp
          groups:
            - control-plane
  '';
  nebulaVakhtaRun = pkgs.writeScript "nebula-vakhta-run" ''
    #!/bin/sh
    set -eu
    export PATH="/bin:/sbin:/usr/bin:/usr/sbin"
    while [ ! -r /state/vakhta-nebula/ca.crt ] || [ ! -r /state/vakhta-nebula/host.crt ] || [ ! -r /state/vakhta-nebula/host.key ] \
       || ! ip -4 addr show dev wlan0 2>/dev/null | grep -q "inet "; do
      sleep 2
    done
    exec /bin/nebula -config ${nebulaVakhtaConfig}
  '';
  vakhtaRunnerRun = pkgs.writeScript "vakhta-runner-run" ''
    #!/bin/sh
    set -eu
    export PATH="/bin:/sbin:/usr/bin:/usr/sbin"
    export SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt"
    export CURL_CA_BUNDLE="/etc/ssl/certs/ca-certificates.crt"
    export XDG_CACHE_HOME="/run/cache"
    export HOME="/run/vakhta/home"
    export TMPDIR="/tmp"

    ENV_FILE="/state/vakhta/runner.env"
    CA_FILE="/state/vakhta/ca.pem"
    CERT_FILE="/state/vakhta/runner.pem"
    KEY_FILE="/state/vakhta/runner.key"

    if [ -r /state/vakhta-nebula/host.crt ]; then
      VAKHTA_IFACE="nebula.vakhta"
      DEFAULT_SERVER_URL="https://10.78.0.1:8443"
    else
      VAKHTA_IFACE="nebula.mycelium"
      DEFAULT_SERVER_URL="https://10.77.0.1:8443"
    fi

    while [ ! -r "$CA_FILE" ] || [ ! -r "$CERT_FILE" ] || [ ! -r "$KEY_FILE" ] \
       || ! ip -4 addr show dev "$VAKHTA_IFACE" 2>/dev/null | grep -q "inet "; do
      sleep 2
    done

    # Wait briefly for ntpd so mTLS certificate verification succeeds on RTC-less boot.
    waited=0
    while [ "$(date +%Y)" -lt 2025 ] && [ "$waited" -lt 20 ]; do
      sleep 0.5
      waited=$((waited + 1))
    done

    if [ -r "$ENV_FILE" ]; then
      # shellcheck disable=SC1090
      . "$ENV_FILE"
    fi

    HOST_ID="''${VAKHTA_HOST_ID:-$(hostname)}"
    SERVER_URL="''${VAKHTA_SERVER_URL:-$DEFAULT_SERVER_URL}"
    SPIFFE_ID="''${VAKHTA_SPIFFE_ID:-spiffe://vakhta.internal/host/''${HOST_ID}/session/''${HOST_ID}}"
    SESSION_DIR="''${VAKHTA_SESSION_DIR:-/run/vakhta/sessions}"

    mkdir -p "$HOME" "$SESSION_DIR" "$XDG_CACHE_HOME"

    exec /bin/vakhta-runner \
      --server "$SERVER_URL" \
      --tls-ca "$CA_FILE" \
      --tls-cert "$CERT_FILE" \
      --tls-key "$KEY_FILE" \
      --spiffe-id "$SPIFFE_ID" \
      --host-id "$HOST_ID" \
      --session-dir "$SESSION_DIR" \
      --auto-renew-cert \
      --cert-remount-dir /state
  '';
  rmuxDeckPkg = pkgs.callPackage ../packages/rmux-deck.nix {
    rmuxSrc = inputs.rmux;
    rmuxDeckSrc = inputs.rmux-deck;
    withSystemd = false;
  };
in
{
  # Shared fleet MixOS configuration for Yiming UZ801 v3 sticks.
  # Every host-specific value (hostname, DDNS record, own lighthouse IP/port/site,
  # and Nebula/TLS/Cloudflare secrets) lives under /state so all UZ801 nodes run
  # the exact same uz801-wifi.img store path and SHA-256 hash.
  uz801 = {
    hostName = "uz801";
    lte.enable = false;
    rootPassword = null;
    authorizedKeys = [ ];
    state.readOnly = true;
    captivePortal.enable = true;
    swap = {
      mode = "zram";
      sizeMiB = 256;
    };
    volatileLogs.enable = true;
    ntp.servers = [
      "time.cloudflare.com"
      "pool.ntp.org"
    ];
    led = {
      # 6-bit status sequence (green = 1, blue = 0):
      #   1: wifi        wlan0 carrier up + IPv4 lease
      #   2: nebula      nebula peer service + nebula.mycelium IPv4
      #   3: lighthouse  nebula-lighthouse service + nebula.lh IPv4
      #   4: registry    nebula-registry service + :443 HTTPS + 127.0.0.1:53 DNS
      #   5: ddns        cloudflare-ddns service + last update succeeded
      #   6: system      dropbear + uz801-thermd + A/B committed + CPU < 85 C
      # Boot window: every 5s for 60s. Healthy: dark, aligned to :00:03 / :05:03
      # every 300s. Fault: red blink every 1.5s, bitmask every 30s.
      checks = [
        {
          name = "wifi";
          command = ''[ "$(cat /sys/class/net/wlan0/carrier 2>/dev/null)" = 1 ] && ip -4 addr show dev wlan0 2>/dev/null | grep -q "inet "'';
        }
        {
          name = "nebula";
          command = ''sv check /var/service/nebula >/dev/null 2>&1 && ip -4 addr show dev nebula.mycelium 2>/dev/null | grep -q "inet "'';
        }
        {
          name = "lighthouse";
          command = ''sv check /var/service/nebula-lighthouse >/dev/null 2>&1 && ip -4 addr show dev nebula.lh 2>/dev/null | grep -q "inet "'';
        }
        {
          name = "registry";
          command = ''sv check /var/service/nebula-registry >/dev/null 2>&1 && grep -q ":01BB 00000000:0000 0A " /proc/net/tcp && grep -q "0100007F:0035 " /proc/net/udp'';
        }
        {
          name = "ddns";
          command = ''sv check /var/service/cloudflare-ddns >/dev/null 2>&1 && [ -s /run/cf-ddns.last_ip ] && [ "$(cat /run/cf-ddns.status 2>/dev/null)" = ok ]'';
        }
        {
          name = "system";
          command = ''sv check /var/service/dropbear >/dev/null 2>&1 && sv check /var/service/uz801-thermd >/dev/null 2>&1 && { ! grep -q "uz801\.pending=1" /proc/cmdline 2>/dev/null || [ -f /run/uz801-ab-committed ]; } && t3=$(cat /sys/class/thermal/thermal_zone3/temp 2>/dev/null || echo 0) && t4=$(cat /sys/class/thermal/thermal_zone4/temp 2>/dev/null || echo 0) && [ "$t3" -lt 85000 ] && [ "$t4" -lt 85000 ]'';
        }
      ];
    };
  };

  dev.johnrinehart.mycelium = {
    enable = true;
    role = "peer";
    identityFile = "/state/nebula/identity.env";
    firewall.allowPeerHTTPS = true;
    lighthouseService = {
      enable = true;
      relay.enable = true;
    };
    registry = {
      enable = true;
      stateDir = "/run/nebula-registry";
      dnsPort = 53;
      staticRecords = {
        lighthouse = "10.77.0.1";
        lighthouse-uz801-0 = "10.77.0.10";
        lighthouse-uz801-1 = "10.77.0.12";
        lighthouse-uz801-2 = "10.77.0.14";
      };
    };
  };

  dev.johnrinehart.cloudflareDdns = {
    enable = true;
    recordName = null;
    zoneName = "johnrinehart.dev";
    ttl = 120;
    proxied = false;
  };

  packages = [
    (lib.getBin psiPkg.curl)
    psiPkg
    psiTuiAlias
    opensshPqClientPkg
    vakhtaRunnerPkg
    rmuxDeckPkg
    rmuxDeckPkg.rmux
  ];

  services.nebula-vakhta.run = nebulaVakhtaRun;
  services.vakhta-runner.run = vakhtaRunnerRun;

  etc."profile".source = pkgs.writeText "profile" ''
    export LANG="''${LANG:-C.UTF-8}"
    export LC_CTYPE="''${LC_CTYPE:-C.UTF-8}"
    export EDITOR="''${EDITOR:-vi}"
    export VISUAL="''${VISUAL:-vi}"
    export XDG_CACHE_HOME="''${XDG_CACHE_HOME:-/run/cache}"
    export HISTFILE="''${HISTFILE:-/run/ash_history}"
    export CURL_CA_BUNDLE=/etc/ssl/certs/ca-certificates.crt
    export SSL_CERT_FILE=/etc/ssl/certs/ca-certificates.crt
  '';
}
