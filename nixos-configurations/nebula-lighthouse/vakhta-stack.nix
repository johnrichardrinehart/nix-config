{
  config,
  inputs,
  lib,
  pkgs,
  ...
}:
let
  publicAddress = "159.89.35.215";
  overlayAddress = "10.77.0.1";
  vakhtaOverlayAddress = "10.78.0.1";
  vakhtaOverlayCidr = "10.78.0.0/16";
  vakhtaNebulaPort = 4243;
  trustDomain = "vakhta.internal";

  system = pkgs.stdenv.hostPlatform.system;
  # Pin lighthouse/edge/db numeric UIDs to match existing on-disk ownership so
  # nftables rules validate statically in the Nix sandbox and survive restarts.
  nebulaMyceliumUid = 993;
  nebulaMyceliumGid = 990;
  nebulaRegistryUid = 992;
  nebulaRegistryGid = 989;
  nebulaVakhtaUid = 991;
  nebulaVakhtaGid = 988;
  fsendUid = 990;
  fsendGid = 987;
  caddyUid = config.ids.uids.caddy;
  postgresUid = config.ids.uids.postgres;
  vakhtaPkgs = inputs.vakhta.packages.${system};
  pgWithVector = pkgs.postgresql_19.withPackages (ps: [ ps.pgvector ]);

  # Prefixed with '-' so systemd masks each path when present without failing
  # startup before sibling units initialize their state directories.
  lighthousePaths = [
    "-/etc/nebula"
    "-/var/lib/acme"
    "-/var/lib/lighthouse-acme"
    "-/var/lib/mycelium-tls"
    "-/var/lib/nebula"
    "-/var/lib/nebula-console"
    "-/var/lib/nebula-registry"
    "-/var/run/nebula"
  ];

  vakhtaAndEdgePaths = [
    "-/run/fsend"
    "-/run/postgresql"
    "-/run/vakhta-pki"
    "-/run/vakhta-relay"
    "-/run/vakhtad"
    "-/run/vakhta-openbao"
    "-/var/lib/caddy"
    "-/var/lib/fsend-secrets"
    "-/var/lib/ntfy-sh"
    "-/var/lib/postgresql"
    "-/var/lib/private"
    "-/var/lib/vakhta-openbao"
    "-/var/lib/vakhta-pki"
    "-/var/lib/vakhtad"
  ];

  commonHardening = {
    NoNewPrivileges = true;
    PrivateTmp = true;
    PrivateIPC = true;
    PrivateDevices = true;
    ProtectSystem = "strict";
    ProtectHome = true;
    ProtectProc = "invisible";
    ProcSubset = "pid";
    ProtectClock = true;
    ProtectControlGroups = true;
    ProtectHostname = true;
    ProtectKernelLogs = true;
    ProtectKernelModules = true;
    ProtectKernelTunables = true;
    LockPersonality = true;
    RestrictNamespaces = true;
    RestrictRealtime = true;
    RestrictSUIDSGID = true;
    KeyringMode = "private";
    SystemCallArchitectures = "native";
    SystemCallFilter = [
      "@system-service"
      "~@privileged"
      "~@resources"
    ];
    SystemCallErrorNumber = "EPERM";
    UMask = "0077";
  };

  forceHardening = lib.mapAttrs (_: lib.mkForce) commonHardening;

  bootstrapPkiScript = pkgs.writeShellApplication {
    name = "vakhta-bootstrap-pki";
    runtimeInputs = [
      pkgs.bash
      pkgs.coreutils
      pkgs.curl
      pkgs.jq
      pkgs.openbao
      pkgs.openssl
      pkgs.dev.johnrinehart.nebula
    ];
    text = ''
            set -euo pipefail
            export HOME="/run/vakhta-pki"
            export BAO_ADDR="http://127.0.0.1:8200"

            init_dir="/var/lib/vakhta-pki"
            init_file="$init_dir/init.json"
            pki_root="/run/vakhta-pki"
            mkdir -p "$init_dir" "$pki_root/vakhtad" "$pki_root/relay" "$pki_root/nebula-vakhta" "$pki_root/clients" "$pki_root/clients/nebula"
            chmod 0700 "$init_dir" "$pki_root" "$pki_root/vakhtad" "$pki_root/relay" "$pki_root/nebula-vakhta" "$pki_root/clients" "$pki_root/clients/nebula"

            for _ in $(seq 1 80); do
              code="$(curl -sS -o /dev/null -w '%{http_code}' "$BAO_ADDR/v1/sys/health" 2>/dev/null || true)"
              case "$code" in
                200|429|472|473|501|503) break ;;
              esac
              sleep 0.25
            done

            health_json="$(curl -sS "$BAO_ADDR/v1/sys/health" || true)"
            if [ "$(printf '%s' "$health_json" | jq -r '.initialized // false')" != "true" ]; then
              umask 0177
              bao operator init -key-shares=1 -key-threshold=1 -format=json > "$init_file"
              chmod 0600 "$init_file"
            fi

            if [ ! -r "$init_file" ]; then
              echo "vakhta-bootstrap-pki: missing OpenBao init state at $init_file" >&2
              exit 1
            fi

            unseal_key="$(jq -r '.unseal_keys_b64[0]' "$init_file")"
            root_token="$(jq -r '.root_token' "$init_file")"

            health_json="$(curl -sS "$BAO_ADDR/v1/sys/health" || true)"
            if [ "$(printf '%s' "$health_json" | jq -r '.sealed // true')" = "true" ]; then
              bao operator unseal "$unseal_key" >/dev/null
            fi

            export BAO_TOKEN="$root_token"

            if ! bao secrets list -format=json | jq -e 'has("secret/")' >/dev/null; then
              bao secrets enable -path=secret kv-v2
            fi

            tmp_dir="$(mktemp -d)"
            trap 'rm -rf "$tmp_dir"' EXIT
            chmod 0700 "$tmp_dir"

            if ! bao secrets list -format=json | jq -e 'has("pki/")' >/dev/null; then
              bao secrets enable pki
              bao secrets tune -max-lease-ttl=8760h pki
              bao write -field=certificate pki/root/generate/internal \
                common_name="Vakhta Internal Root CA" \
                key_type=rsa \
                key_bits=4096 \
                ttl=8760h > "$tmp_dir/ca.pem"
            else
              curl -fsS "$BAO_ADDR/v1/pki/ca/pem" > "$tmp_dir/ca.pem"
            fi

            bao write pki/roles/vakhta-workload \
              allow_any_name=true \
              enforce_hostnames=false \
              allow_ip_sans=true \
              allowed_uri_sans="spiffe://${trustDomain}/*" \
              max_ttl=720h \
              key_type=ec \
              key_bits=384 \
              signature_bits=384 \
              use_csr_sans=false \
              use_csr_common_name=false

            if ! bao secrets list -format=json | jq -e 'has("pki-pq/")' >/dev/null; then
              bao secrets enable -path=pki-pq pki
              bao secrets tune -max-lease-ttl=8760h pki-pq
              bao write -field=certificate pki-pq/root/generate/internal \
                common_name="Vakhta Post-Quantum Root CA (ML-DSA-87)" \
                key_type=mldsa \
                key_bits=87 \
                ttl=8760h > "$tmp_dir/ca-pq.pem"
              bao write pki-pq/roles/vakhta-pq \
                allow_any_name=true \
                enforce_hostnames=false \
                allow_ip_sans=true \
                allowed_uri_sans="spiffe://${trustDomain}/*" \
                max_ttl=720h \
                key_type=mldsa \
                key_bits=87
            else
              curl -fsS "$BAO_ADDR/v1/pki-pq/ca/pem" > "$tmp_dir/ca-pq.pem"
            fi

            if ! bao secrets list -format=json | jq -e 'has("ssh/")' >/dev/null; then
              bao secrets enable ssh
              bao write ssh/config/ca \
                generate_signing_key=true \
                key_type=ed25519
              bao write ssh/roles/vakhta-ssh - <<'EOF'
      {
        "key_type": "ca",
        "algorithm_signer": "default",
        "allow_user_certificates": true,
        "allowed_users": "*",
        "default_user": "vakhta-builder",
        "allowed_extensions": "permit-pty",
        "default_extensions": { "permit-pty": "" },
        "ttl": "30m",
        "max_ttl": "4h"
      }
      EOF
            fi

            mint_cert() {
              local dest_dir="$1"
              local name="$2"
              local cn="$3"
              local uri_san="$4"
              local ip_sans="$5"
              local ttl="$6"
              local resp
              resp="$(bao write -format=json pki/issue/vakhta-workload \
                common_name="$cn" \
                alt_names="localhost,vakhta.internal,vakhta.mycelium.internal,lighthouse.mycelium.internal,nebula-lighthouse.mycelium.internal,framework.mycelium.internal,vakhta-vm.mycelium.internal" \
                ip_sans="$ip_sans" \
                uri_sans="$uri_san" \
                ttl="$ttl")"
              umask 0177
              printf '%s\n%s\n' \
                "$(printf '%s' "$resp" | jq -r '.data.certificate')" \
                "$(printf '%s' "$resp" | jq -r '.data.issuing_ca')" \
                > "$dest_dir/$name.pem"
              printf '%s\n' "$(printf '%s' "$resp" | jq -r '.data.private_key')" \
                > "$dest_dir/$name.key"
              chmod 0400 "$dest_dir/$name.pem" "$dest_dir/$name.key"
            }

            # Distribute strictly minimal per-service credentials; systemd LoadCredential
            # copies each unit's bundle into a private ramfs owned by its DynamicUser.
            install -m 0400 "$tmp_dir/ca.pem" "$pki_root/vakhtad/ca.pem"
            mint_cert "$pki_root/vakhtad" "vakhtad" "vakhtad.${trustDomain}" \
              "spiffe://${trustDomain}/host/nebula-lighthouse/session/control-plane" \
              "127.0.0.1,${overlayAddress},${vakhtaOverlayAddress}" "72h"
            umask 0177
            printf '%s\n' "$root_token" > "$pki_root/vakhtad/openbao.token"
            chmod 0400 "$pki_root/vakhtad/openbao.token"

            # Dedicated vakhta Nebula VPN CA (10.78.0.0/16, completely separate from Mycelium).
            if [ ! -r "$init_dir/nebula-ca.crt" ] || [ ! -r "$init_dir/nebula-ca.key" ]; then
              umask 0177
              nebula-cert ca \
                -name "vakhta-vpn" \
                -duration 87600h \
                -out-crt "$init_dir/nebula-ca.crt" \
                -out-key "$init_dir/nebula-ca.key"
              chmod 0400 "$init_dir/nebula-ca.crt" "$init_dir/nebula-ca.key"
            fi
            install -m 0400 "$init_dir/nebula-ca.crt" "$pki_root/vakhtad/nebula-ca.crt"
            install -m 0400 "$init_dir/nebula-ca.key" "$pki_root/vakhtad/nebula-ca.key"

            mint_nebula_host() {
              local dest_dir="$1"
              local name="$2"
              local cidr="$3"
              local groups="$4"
              local duration="$5"
              rm -f "$dest_dir/$name.crt" "$dest_dir/$name.key"
              umask 0177
              nebula-cert sign \
                -ca-crt "$init_dir/nebula-ca.crt" \
                -ca-key "$init_dir/nebula-ca.key" \
                -name "$name" \
                -ip "$cidr" \
                -groups "$groups" \
                -duration "$duration" \
                -out-crt "$dest_dir/$name.crt" \
                -out-key "$dest_dir/$name.key"
              chmod 0400 "$dest_dir/$name.crt" "$dest_dir/$name.key"
            }

            install -m 0400 "$init_dir/nebula-ca.crt" "$pki_root/nebula-vakhta/ca.crt"
            mint_nebula_host "$pki_root/nebula-vakhta" "lighthouse" "${vakhtaOverlayAddress}/16" "control-plane,lighthouse" "720h"

            install -m 0400 "$init_dir/nebula-ca.crt" "$pki_root/clients/nebula/ca.crt"
            mint_nebula_host "$pki_root/clients/nebula" "framie" "10.78.0.2/16" "operators,runners" "720h"
            mint_nebula_host "$pki_root/clients/nebula" "uz801-0" "10.78.0.11/16" "runners" "720h"
            mint_nebula_host "$pki_root/clients/nebula" "uz801-1" "10.78.0.13/16" "runners" "720h"
            mint_nebula_host "$pki_root/clients/nebula" "uz801-2" "10.78.0.15/16" "runners" "720h"

            install -m 0400 "$tmp_dir/ca.pem" "$pki_root/relay/ca.pem"
            mint_cert "$pki_root/relay" "tabnet-relay" "tabnet-relay@${trustDomain}" \
              "spiffe://${trustDomain}/guest/tabnet-relay" \
              "127.0.0.1" "72h"
            if [ ! -r "$init_dir/relay-invite.secret" ]; then
              umask 0177
              openssl rand -hex 24 > "$init_dir/relay-invite.secret"
              chmod 0400 "$init_dir/relay-invite.secret"
            fi
            install -m 0400 "$init_dir/relay-invite.secret" "$pki_root/relay/relay-invite.secret"

            # Ephemeral operator/runner client certs for out-of-band retrieval by root.
            install -m 0400 "$tmp_dir/ca.pem" "$pki_root/clients/ca.pem"
            install -m 0400 "$tmp_dir/ca-pq.pem" "$pki_root/clients/ca-pq.pem"
            mint_cert "$pki_root/clients" "human-john" "john@${trustDomain}" \
              "spiffe://${trustDomain}/human/john" \
              "127.0.0.1" "72h"
            mint_cert "$pki_root/clients" "guest-cli" "guest-cli@${trustDomain}" \
              "spiffe://${trustDomain}/guest/cli-ephemeral" \
              "127.0.0.1" "24h"
            mint_cert "$pki_root/clients" "uz801-0" "uz801-0.${trustDomain}" \
              "spiffe://${trustDomain}/host/uz801-0/session/uz801-0" \
              "10.77.0.11,10.78.0.11" "720h"
            mint_cert "$pki_root/clients" "uz801-1" "uz801-1.${trustDomain}" \
              "spiffe://${trustDomain}/host/uz801-1/session/uz801-1" \
              "10.77.0.13,10.78.0.13" "720h"
            mint_cert "$pki_root/clients" "uz801-2" "uz801-2.${trustDomain}" \
              "spiffe://${trustDomain}/host/uz801-2/session/uz801-2" \
              "10.77.0.15,10.78.0.15" "720h"
    '';
  };

  vakhtadWrapper = pkgs.writeShellScript "vakhtad-run" ''
    set -euo pipefail
    : "''${CREDENTIALS_DIRECTORY:?missing systemd CREDENTIALS_DIRECTORY}"
    export VAKHTA_BIND_ADDR="127.0.0.1:8443"
    export VAKHTA_DATA_DIR="/var/lib/vakhtad/data"
    export VAKHTA_DATABASE_URL="host=/run/postgresql dbname=vakhta user=vakhta"
    export VAKHTA_OPENBAO_ADDR="http://127.0.0.1:8200"
    export VAKHTA_OPENBAO_TOKEN_FILE="$CREDENTIALS_DIRECTORY/openbao.token"
    export VAKHTA_NTFY_URL="http://127.0.0.1:8445/vakhta-alerts"
    export VAKHTA_NTFY_OPENBAO_PATH="ntfy/vakhtad"
    export VAKHTA_NTFY_CLICK_URL="https://vakhta.johnrinehart.dev"
    export VAKHTA_REQUIRE_SPIFFE_AUTH="true"
    export VAKHTA_TLS_CERT_FILE="$CREDENTIALS_DIRECTORY/vakhtad.pem"
    export VAKHTA_TLS_KEY_FILE="$CREDENTIALS_DIRECTORY/vakhtad.key"
    export VAKHTA_MTLS_CLIENT_CA_FILE="$CREDENTIALS_DIRECTORY/ca.pem"
    export VAKHTA_NEBULA_CA_CERT_FILE="$CREDENTIALS_DIRECTORY/vakhta-nebula-ca.crt"
    export VAKHTA_NEBULA_CA_KEY_FILE="$CREDENTIALS_DIRECTORY/vakhta-nebula-ca.key"
    export VAKHTA_NEBULA_CIDR="${vakhtaOverlayCidr}"
    export VAKHTA_NEBULA_LIGHTHOUSE_IP="${vakhtaOverlayAddress}"
    export VAKHTA_NEBULA_LIGHTHOUSE_ENDPOINT="${publicAddress}:${toString vakhtaNebulaPort}"
    export VAKHTA_NEBULA_CONTROL_URL="https://${vakhtaOverlayAddress}:8443"
    export VAKHTA_AUTO_RENEW_HOSTS="uz801-*"
    export VAKHTA_RUNNER_CERT_TTL_SECS="2592000"
    mkdir -p "$VAKHTA_DATA_DIR"
    chmod 0700 "$VAKHTA_DATA_DIR"
    exec ${vakhtaPkgs.vakhtad}/bin/vakhtad
  '';

  vakhtaRelayWrapper = pkgs.writeShellScript "vakhta-relay-run" ''
    set -euo pipefail
    : "''${CREDENTIALS_DIRECTORY:?missing systemd CREDENTIALS_DIRECTORY}"
    invite="$(tr -d '\r\n' < "$CREDENTIALS_DIRECTORY/relay-invite.secret")"
    exec ${vakhtaPkgs.vakhta-relay}/bin/vakhta-relay \
      serve \
      --listen "127.0.0.1:8444" \
      --invite-secret "$invite" \
      --control-plane-url "https://127.0.0.1:8443" \
      --tabnet-dir ${lib.escapeShellArg (toString vakhtaPkgs.vakhta-tabnet-wasm)} \
      --tls-ca "$CREDENTIALS_DIRECTORY/ca.pem" \
      --tls-cert "$CREDENTIALS_DIRECTORY/tabnet-relay.pem" \
      --tls-key "$CREDENTIALS_DIRECTORY/tabnet-relay.key" \
      --allow-peer "${publicAddress}:${toString vakhtaNebulaPort}"
  '';

  nebulaVakhtaConfig = pkgs.writeText "nebula-vakhta-lighthouse.yml" ''
    pki:
      ca: /run/credentials/nebula-vakhta.service/ca.crt
      cert: /run/credentials/nebula-vakhta.service/lighthouse.crt
      key: /run/credentials/nebula-vakhta.service/lighthouse.key
    static_host_map: {}
    lighthouse:
      am_lighthouse: true
    relay:
      am_relay: true
      use_relays: false
    listen:
      host: 0.0.0.0
      port: ${toString vakhtaNebulaPort}
    tun:
      disabled: false
      dev: nebula.vakhta
      mtu: 1300
    firewall:
      outbound:
        - port: any
          proto: any
          host: any
      inbound:
        - port: 8443
          proto: tcp
          group: operators
        - port: 8443
          proto: tcp
          group: runners
        - port: 8443
          proto: tcp
          group: tabnet-client
        - port: 8443
          proto: tcp
          group: android-client
        - proto: icmp
          host: any
  '';

  openbaoWrapper = pkgs.writeShellScript "vakhta-openbao-run" ''
    set -euo pipefail
    mkdir -p /var/lib/vakhta-openbao/data
    chmod 0700 /var/lib/vakhta-openbao /var/lib/vakhta-openbao/data
    cat > /run/vakhta-openbao/openbao.hcl <<'EOF'
    storage "raft" {
      path    = "/var/lib/vakhta-openbao/data"
      node_id = "vakhta-vm"
    }
    listener "tcp" {
      address     = "127.0.0.1:8200"
      tls_disable = true
    }
    api_addr     = "http://127.0.0.1:8200"
    cluster_addr = "http://127.0.0.1:8201"
    ui = false
    EOF
    exec ${pkgs.openbao}/bin/bao server -config=/run/vakhta-openbao/openbao.hcl
  '';
in
{
  # Resource-isolated systemd slices keep Nebula lighthouse responsive even if
  # vakhta, ntfy, or public HTTP edge experiences traffic or memory spikes.
  systemd.slices = {
    lighthouse.sliceConfig = {
      CPUWeight = 200;
      MemoryLow = "128M";
      MemoryMax = "384M";
      TasksMax = 128;
    };
    vakhta.sliceConfig = {
      CPUWeight = 100;
      MemoryHigh = "960M";
      MemoryMax = "1280M";
      TasksMax = 512;
    };
    ntfy.sliceConfig = {
      CPUWeight = 100;
      MemoryHigh = "128M";
      MemoryMax = "256M";
      TasksMax = 128;
    };
    fsend.sliceConfig = {
      CPUWeight = 100;
      MemoryHigh = "128M";
      MemoryMax = "256M";
      TasksMax = 128;
    };
    edge.sliceConfig = {
      CPUWeight = 150;
      MemoryHigh = "192M";
      MemoryMax = "320M";
      TasksMax = 256;
    };
  };

  # Airgapped PostgreSQL 19 + pgvector: Unix domain socket only, PrivateNetwork=true,
  # peer auth mapped strictly from DynamicUser 'vakhtad' to role 'vakhta'.
  services.postgresql = {
    enable = true;
    package = pgWithVector;
    enableTCPIP = false;
    ensureDatabases = [ "vakhta" ];
    ensureUsers = [
      {
        name = "vakhta";
        ensureDBOwnership = true;
      }
    ];
    identMap = ''
      vakhta_peer vakhtad vakhta
    '';
    authentication = lib.mkForce ''
      local all postgres peer
      local vakhta vakhta peer map=vakhta_peer
    '';
    settings = {
      listen_addresses = lib.mkForce "";
      shared_buffers = "128MB";
      work_mem = "4MB";
      maintenance_work_mem = "32MB";
      effective_cache_size = "384MB";
      max_connections = 32;
    };
  };

  systemd.services.postgresql.serviceConfig = forceHardening // {
    Slice = "vakhta.slice";
    PrivateNetwork = lib.mkForce true;
    CapabilityBoundingSet = lib.mkForce [ "" ];
    RestrictAddressFamilies = lib.mkForce [ "AF_UNIX" ];
    ReadWritePaths = [
      config.services.postgresql.dataDir
      "/run/postgresql"
    ];
    InaccessiblePaths = lighthousePaths ++ [
      "-/var/lib/caddy"
      "-/var/lib/ntfy-sh"
      "-/var/lib/private"
      "-/var/lib/vakhta-openbao"
      "-/var/lib/vakhta-pki"
      "-/var/lib/vakhtad"
      "-/run/vakhta-pki"
    ];
  };

  systemd.services.vakhta-pg-init = {
    description = "Ensure pgvector extension exists in vakhta PostgreSQL 19 database";
    wantedBy = [ "multi-user.target" ];
    after = [
      "postgresql-setup.service"
      "postgresql.service"
    ];
    requires = [ "postgresql.service" ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      Type = "oneshot";
      RemainAfterExit = true;
      User = "postgres";
      Group = "postgres";
      PrivateNetwork = true;
      CapabilityBoundingSet = [ "" ];
      RestrictAddressFamilies = [ "AF_UNIX" ];
      InaccessiblePaths = lighthousePaths;
      ExecStart = "${pgWithVector}/bin/psql -h /run/postgresql -d vakhta -v ON_ERROR_STOP=1 -c 'CREATE EXTENSION IF NOT EXISTS vector;'";
    };
  };

  # OpenBao Raft secret & PKI engine in its own DynamicUser namespace.
  systemd.services.vakhta-openbao = {
    description = "Vakhta OpenBao (KV v2, PKI, SSH CA)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network.target" ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      Type = "simple";
      DynamicUser = true;
      User = "vakhta-openbao";
      Group = "vakhta-openbao";
      PrivateUsers = true;
      StateDirectory = "vakhta-openbao";
      StateDirectoryMode = "0700";
      RuntimeDirectory = "vakhta-openbao";
      RuntimeDirectoryMode = "0700";
      CapabilityBoundingSet = [ "" ];
      MemoryDenyWriteExecute = true;
      RestrictAddressFamilies = [
        "AF_INET"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      SocketBindAllow = [
        "tcp:8200"
        "tcp:8201"
      ];
      IPAddressDeny = "any";
      IPAddressAllow = [ "127.0.0.1/32" ];
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/caddy"
        "-/var/lib/ntfy-sh"
        "-/var/lib/private/ntfy-sh"
        "-/var/lib/private/vakhtad"
        "-/var/lib/postgresql"
        "-/run/postgresql"
        "-/var/lib/vakhta-pki"
        "-/run/vakhta-pki"
        "-/var/lib/vakhtad"
      ];
      ExecStart = openbaoWrapper;
      Restart = "on-failure";
      RestartSec = "2s";
    };
  };

  # Unseals OpenBao from root-only /var/lib/vakhta-pki/init.json and mints
  # per-service short-lived certs into /run/vakhta-pki/{vakhtad,relay,clients}.
  systemd.services.vakhta-bootstrap-pki = {
    description = "Vakhta OpenBao unseal and per-service SPIFFE certificate distribution";
    wantedBy = [ "multi-user.target" ];
    after = [
      "vakhta-openbao.service"
      "local-fs.target"
    ];
    requires = [ "vakhta-openbao.service" ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      Type = "oneshot";
      RemainAfterExit = true;
      StateDirectory = "vakhta-pki";
      StateDirectoryMode = "0700";
      RuntimeDirectory = "vakhta-pki";
      RuntimeDirectoryMode = "0700";
      RuntimeDirectoryPreserve = "yes";
      CapabilityBoundingSet = [
        "CAP_CHOWN"
        "CAP_FOWNER"
        "CAP_DAC_OVERRIDE"
      ];
      RestrictAddressFamilies = [
        "AF_INET"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      IPAddressDeny = "any";
      IPAddressAllow = [ "127.0.0.1/32" ];
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/caddy"
        "-/var/lib/ntfy-sh"
        "-/var/lib/private/ntfy-sh"
        "-/var/lib/postgresql"
        "-/run/postgresql"
      ];
      ExecStart = lib.getExe bootstrapPkiScript;
    };
  };

  systemd.services.vakhta-pki-renew = {
    description = "Renew short-lived Vakhta SPIFFE TLS certificates and reload services";
    after = [ "vakhta-openbao.service" ];
    requires = [ "vakhta-openbao.service" ];
    serviceConfig = {
      Slice = "vakhta.slice";
      Type = "oneshot";
      ExecStart = pkgs.writeShellScript "vakhta-pki-renew-run" ''
        set -euo pipefail
        ${config.systemd.package}/bin/systemctl restart vakhta-bootstrap-pki.service nebula-vakhta.service vakhtad.service vakhta-relay.service
      '';
    };
  };

  systemd.timers.vakhta-pki-renew = {
    description = "Daily renewal for 72h Vakhta SPIFFE TLS certificates";
    wantedBy = [ "timers.target" ];
    timerConfig = {
      OnCalendar = "*-*-* 04:00:00";
      RandomizedDelaySec = "15m";
      Persistent = true;
    };
  };

  # vakhtad control plane: isolated DynamicUser, loopback-only bind, Unix-socket
  # PostgreSQL peer auth, private ramfs credentials, zero Nebula access.
  systemd.services.vakhtad = {
    description = "Vakhta durable agentic workload control plane";
    wantedBy = [ "multi-user.target" ];
    after = [
      "network.target"
      "postgresql.service"
      "vakhta-pg-init.service"
      "vakhta-bootstrap-pki.service"
      "ntfy-sh.service"
    ];
    requires = [
      "postgresql.service"
      "vakhta-pg-init.service"
      "vakhta-bootstrap-pki.service"
    ];
    path = [
      pkgs.git
      pkgs.openssh
      pkgs.gnutar
      pkgs.gzip
      pkgs.dev.johnrinehart.nebula
    ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      Type = "simple";
      DynamicUser = true;
      User = "vakhtad";
      Group = "vakhtad";
      PrivateUsers = true;
      StateDirectory = "vakhtad";
      StateDirectoryMode = "0700";
      RuntimeDirectory = "vakhtad";
      RuntimeDirectoryMode = "0700";
      LoadCredential = [
        "ca.pem:/run/vakhta-pki/vakhtad/ca.pem"
        "vakhtad.pem:/run/vakhta-pki/vakhtad/vakhtad.pem"
        "vakhtad.key:/run/vakhta-pki/vakhtad/vakhtad.key"
        "openbao.token:/run/vakhta-pki/vakhtad/openbao.token"
        "vakhta-nebula-ca.crt:/run/vakhta-pki/vakhtad/nebula-ca.crt"
        "vakhta-nebula-ca.key:/run/vakhta-pki/vakhtad/nebula-ca.key"
      ];
      CapabilityBoundingSet = [ "" ];
      MemoryDenyWriteExecute = true;
      RestrictAddressFamilies = [
        "AF_INET"
        "AF_INET6"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      SocketBindAllow = [ "tcp:8443" ];
      # Block all direct access to the Mycelium and vakhta overlay subnets.
      IPAddressDeny = [
        "10.77.0.0/24"
        "${vakhtaOverlayCidr}"
      ];
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/caddy"
        "-/var/lib/ntfy-sh"
        "-/var/lib/private/ntfy-sh"
        "-/var/lib/private/vakhta-openbao"
        "-/var/lib/vakhta-openbao"
        "-/var/lib/vakhta-pki"
        "-/run/vakhta-pki"
        "-/run/vakhta-relay"
        "-/var/lib/postgresql"
      ];
      ExecStart = vakhtadWrapper;
      Restart = "on-failure";
      RestartSec = "2s";
    };
  };

  # Pure L4 TCP pass-through from Mycelium overlay 10.77.0.1:8443 to local
  # vakhtad (127.0.0.1:8443). End-to-end TLS 1.3 SPIFFE mTLS terminates in vakhtad.
  systemd.sockets.vakhtad-mycelium-proxy = {
    description = "Vakhta Mycelium L4 pass-through socket (${overlayAddress}:8443 -> 127.0.0.1:8443)";
    wantedBy = [ "sockets.target" ];
    socketConfig = {
      ListenStream = "${overlayAddress}:8443";
      FreeBind = true;
      NoDelay = true;
      ReusePort = false;
    };
  };

  systemd.services.vakhtad-mycelium-proxy = {
    description = "Vakhta Mycelium L4 pass-through proxy";
    requires = [
      "vakhtad-mycelium-proxy.socket"
      "vakhtad.service"
    ];
    after = [
      "vakhtad-mycelium-proxy.socket"
      "vakhtad.service"
    ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      DynamicUser = true;
      PrivateUsers = true;
      CapabilityBoundingSet = [ "" ];
      MemoryDenyWriteExecute = true;
      RestrictAddressFamilies = [ "AF_INET" ];
      SocketBindDeny = "any";
      IPAddressDeny = "any";
      IPAddressAllow = [
        "127.0.0.1/32"
        "10.77.0.0/24"
      ];
      InaccessiblePaths = lighthousePaths ++ vakhtaAndEdgePaths;
      ExecStart = "${config.systemd.package}/lib/systemd/systemd-socket-proxyd 127.0.0.1:8443";
    };
  };

  # Dedicated vakhta Nebula VPN lighthouse (10.78.0.0/16, UDP 4243, nebula.vakhta),
  # isolated from Mycelium (10.77.0.0/24, UDP 4242).
  systemd.services.nebula-vakhta = {
    description = "Dedicated Vakhta Nebula VPN lighthouse (nebula.vakhta)";
    wantedBy = [ "multi-user.target" ];
    after = [
      "network-online.target"
      "vakhta-bootstrap-pki.service"
    ];
    wants = [ "network-online.target" ];
    requires = [ "vakhta-bootstrap-pki.service" ];
    serviceConfig = {
      Slice = "vakhta.slice";
      Type = "simple";
      User = "nebula-vakhta";
      Group = "nebula-vakhta";
      LoadCredential = [
        "ca.crt:/run/vakhta-pki/nebula-vakhta/ca.crt"
        "lighthouse.crt:/run/vakhta-pki/nebula-vakhta/lighthouse.crt"
        "lighthouse.key:/run/vakhta-pki/nebula-vakhta/lighthouse.key"
      ];
      PrivateIPC = true;
      PrivateTmp = true;
      ProtectSystem = "strict";
      ProtectHome = true;
      ProtectControlGroups = true;
      ProtectKernelLogs = true;
      ProtectKernelModules = true;
      ProtectKernelTunables = true;
      DevicePolicy = "closed";
      DeviceAllow = [ "/dev/net/tun rw" ];
      CapabilityBoundingSet = [ "CAP_NET_ADMIN" ];
      AmbientCapabilities = [ "CAP_NET_ADMIN" ];
      LockPersonality = true;
      RestrictRealtime = true;
      RestrictNamespaces = true;
      KeyringMode = "private";
      SystemCallArchitectures = "native";
      SystemCallFilter = [
        "@system-service"
        "~@resources"
      ];
      SystemCallErrorNumber = "EPERM";
      RestrictAddressFamilies = [
        "AF_INET"
        "AF_NETLINK"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      SocketBindAllow = [ "udp:${toString vakhtaNebulaPort}" ];
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/caddy"
        "-/var/lib/ntfy-sh"
        "-/var/lib/private"
        "-/var/lib/vakhta-openbao"
        "-/var/lib/vakhta-pki"
        "-/run/vakhta-pki"
        "-/var/lib/vakhtad"
        "-/var/lib/postgresql"
        "-/run/postgresql"
      ];
      ExecStart = "${pkgs.dev.johnrinehart.nebula}/bin/nebula -config ${nebulaVakhtaConfig}";
      Restart = "on-failure";
      RestartSec = "2s";
    };
  };

  # Pure L4 TCP pass-through from dedicated vakhta Nebula overlay 10.78.0.1:8443
  # to local vakhtad (127.0.0.1:8443). End-to-end TLS 1.3 SPIFFE mTLS terminates in vakhtad.
  systemd.sockets.vakhtad-vakhta-proxy = {
    description = "Vakhta Nebula L4 pass-through socket (${vakhtaOverlayAddress}:8443 -> 127.0.0.1:8443)";
    wantedBy = [ "sockets.target" ];
    socketConfig = {
      ListenStream = "${vakhtaOverlayAddress}:8443";
      FreeBind = true;
      NoDelay = true;
      ReusePort = false;
    };
  };

  systemd.services.vakhtad-vakhta-proxy = {
    description = "Vakhta Nebula L4 pass-through proxy";
    requires = [
      "vakhtad-vakhta-proxy.socket"
      "vakhtad.service"
    ];
    after = [
      "vakhtad-vakhta-proxy.socket"
      "vakhtad.service"
    ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      DynamicUser = true;
      PrivateUsers = true;
      CapabilityBoundingSet = [ "" ];
      MemoryDenyWriteExecute = true;
      RestrictAddressFamilies = [ "AF_INET" ];
      SocketBindDeny = "any";
      IPAddressDeny = "any";
      IPAddressAllow = [
        "127.0.0.1/32"
        "${vakhtaOverlayCidr}"
      ];
      InaccessiblePaths = lighthousePaths ++ vakhtaAndEdgePaths;
      ExecStart = "${config.systemd.package}/lib/systemd/systemd-socket-proxyd 127.0.0.1:8443";
    };
  };

  # Public tabnet portal & blind WS-to-UDP relay in a separate DynamicUser
  # namespace with zero access to OpenBao tokens, vakhtad keys, PG, or Nebula.
  systemd.services.vakhta-relay = {
    description = "Vakhta blind WebSocket-to-UDP edge relay and tabnet portal";
    wantedBy = [ "multi-user.target" ];
    after = [
      "network.target"
      "vakhta-bootstrap-pki.service"
      "vakhtad.service"
    ];
    requires = [ "vakhta-bootstrap-pki.service" ];
    serviceConfig = commonHardening // {
      Slice = "vakhta.slice";
      Type = "simple";
      DynamicUser = true;
      User = "vakhta-relay";
      Group = "vakhta-relay";
      PrivateUsers = true;
      RuntimeDirectory = "vakhta-relay";
      RuntimeDirectoryMode = "0700";
      LoadCredential = [
        "ca.pem:/run/vakhta-pki/relay/ca.pem"
        "tabnet-relay.pem:/run/vakhta-pki/relay/tabnet-relay.pem"
        "tabnet-relay.key:/run/vakhta-pki/relay/tabnet-relay.key"
        "relay-invite.secret:/run/vakhta-pki/relay/relay-invite.secret"
      ];
      CapabilityBoundingSet = [ "" ];
      MemoryDenyWriteExecute = true;
      RestrictAddressFamilies = [
        "AF_INET"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      SocketBindAllow = [
        "tcp:8444"
        "ipv4:udp"
      ];
      # Only reach local vakhtad (127.0.0.1:8443) and dedicated vakhta Nebula UDP (4243).
      IPAddressDeny = "any";
      IPAddressAllow = [
        "127.0.0.1/32"
        "${publicAddress}/32"
      ];
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/caddy"
        "-/var/lib/ntfy-sh"
        "-/var/lib/private"
        "-/var/lib/vakhta-openbao"
        "-/var/lib/vakhta-pki"
        "-/run/vakhta-pki"
        "-/var/lib/vakhtad"
        "-/var/lib/postgresql"
        "-/run/postgresql"
      ];
      ExecStart = vakhtaRelayWrapper;
      Restart = "on-failure";
      RestartSec = "2s";
    };
  };

  # Self-hosted ntfy.johnrinehart.dev: DynamicUser, loopback-only, deny-all auth.
  services.ntfy-sh = {
    enable = true;
    settings = {
      base-url = "https://ntfy.johnrinehart.dev";
      listen-http = "127.0.0.1:8445";
      behind-proxy = true;
      auth-default-access = "deny-all";
      auth-file = "/var/lib/ntfy-sh/user.db";
      cache-file = "/var/lib/ntfy-sh/cache-file.db";
      cache-duration = "72h";
      attachment-cache-dir = "/var/lib/ntfy-sh/attachments";
    };
  };

  systemd.services.ntfy-sh.serviceConfig = forceHardening // {
    Slice = "ntfy.slice";
    PrivateUsers = lib.mkForce true;
    StateDirectoryMode = lib.mkForce "0700";
    CapabilityBoundingSet = lib.mkForce [ "" ];
    MemoryDenyWriteExecute = lib.mkForce true;
    RestrictAddressFamilies = lib.mkForce [
      "AF_INET"
      "AF_UNIX"
    ];
    SocketBindDeny = "any";
    SocketBindAllow = [ "tcp:8445" ];
    IPAddressDeny = "any";
    IPAddressAllow = [ "127.0.0.1/32" ];
    InaccessiblePaths = lighthousePaths ++ [
      "-/var/lib/caddy"
      "-/var/lib/postgresql"
      "-/run/postgresql"
      "-/var/lib/private/vakhta-openbao"
      "-/var/lib/private/vakhtad"
      "-/var/lib/vakhta-openbao"
      "-/var/lib/vakhta-pki"
      "-/run/vakhta-pki"
      "-/var/lib/vakhtad"
      "-/run/vakhta-relay"
    ];
  };

  # Run fsend.johnrinehart.dev as a pinned non-root user with loopback HTTP signaling behind Caddy and public UDP 443 STUN and relay.
  systemd.services.fsend-server = {
    description = "fsend pairing and relay server (fsend.johnrinehart.dev)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    environment = {
      HOME = "/run/fsend";
      XDG_CONFIG_HOME = "/run/fsend/config";
      XDG_CACHE_HOME = "/run/fsend/cache";
      FSEND_SERVER_ADDR = "127.0.0.1:8446";
      FSEND_RELAY_ADDR = "${publicAddress}:443";
      FSEND_SERVER_TRUSTED_PROXIES = "127.0.0.1";
      FSEND_SERVER_MAX_SESSIONS_PER_IP = "20";
      FSEND_SERVER_MAX_SESSIONS_PER_IP_PER_MINUTE = "60";
      FSEND_RELAY_MAX_BYTES_PER_SESSION = "10GB";
      FSEND_RELAY_MAX_BYTES_PER_DAY = "100GB";
    };
    serviceConfig = commonHardening // {
      Slice = "fsend.slice";
      Type = "simple";
      User = "fsend";
      Group = "fsend";
      RuntimeDirectory = "fsend";
      RuntimeDirectoryMode = "0700";
      TimeoutStopSec = "40s";
      ExecStartPre = [
        (pkgs.writeShellScript "fsend-wait-public-ip" ''
          for _ in $(${pkgs.coreutils}/bin/seq 1 60); do
            ${pkgs.iproute2}/bin/ip -4 addr show | ${pkgs.gnugrep}/bin/grep -qF "${publicAddress}/" && exit 0
            ${pkgs.coreutils}/bin/sleep 0.5
          done
          exit 1
        '')
      ];
      CapabilityBoundingSet = [ "CAP_NET_BIND_SERVICE" ];
      AmbientCapabilities = [ "CAP_NET_BIND_SERVICE" ];
      MemoryDenyWriteExecute = true;
      RestrictAddressFamilies = [
        "AF_INET"
        "AF_NETLINK"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      SocketBindAllow = [
        "tcp:8446"
        "udp:443"
      ];
      IPAddressDeny = [
        "10.77.0.0/24"
        "${vakhtaOverlayCidr}"
      ];
      LoadCredential = "server-password:/var/lib/fsend-secrets/server-password";
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/caddy"
        "-/var/lib/fsend-secrets"
        "-/var/lib/ntfy-sh"
        "-/var/lib/private"
        "-/var/lib/postgresql"
        "-/run/postgresql"
        "-/var/lib/vakhta-openbao"
        "-/var/lib/vakhta-pki"
        "-/run/vakhta-pki"
        "-/var/lib/vakhtad"
        "-/run/vakhta-relay"
      ];
      ExecStart = pkgs.writeShellScript "fsend-server-start" ''
        set -euo pipefail
        pw_file="''${CREDENTIALS_DIRECTORY:?missing CREDENTIALS_DIRECTORY}/server-password"
        ${pkgs.coreutils}/bin/test -s "$pw_file"
        pw_len=$(${pkgs.coreutils}/bin/tr -d '\r\n' < "$pw_file" | ${pkgs.coreutils}/bin/wc -c)
        if [ "$pw_len" -lt 16 ]; then
          echo "fsend-server: server-password credential must be at least 16 bytes" >&2
          exit 1
        fi
        export FSEND_SERVER_PASSWORD_FILE="$pw_file"
        exec ${pkgs.dev.johnrinehart.fsend}/bin/fsend server
      '';
      Restart = "on-failure";
      RestartSec = "2s";
    };
  };

  # Caddy terminates public HTTPS for vakhta.johnrinehart.dev, ntfy.johnrinehart.dev, and fsend.johnrinehart.dev.
  # Disable the admin API and HTTP/3 so fsend-server owns UDP 443 exclusively.
  # Bind Caddy only to the public IPv4 address so nebula-registry keeps 10.77.0.1:443.
  services.caddy = {
    enable = true;
    enableReload = false;
    globalConfig = ''
      admin off
      default_bind ${publicAddress}
      servers {
        protocols h1 h2
      }
    '';
    virtualHosts."vakhta.johnrinehart.dev".extraConfig = ''
      encode zstd gzip
      reverse_proxy http://127.0.0.1:8444 {
        flush_interval -1
        header_up X-Forwarded-Proto {scheme}
        header_up X-Real-IP {remote_host}
      }
    '';
    virtualHosts."ntfy.johnrinehart.dev".extraConfig = ''
      reverse_proxy http://127.0.0.1:8445 {
        flush_interval -1
        header_up X-Forwarded-Proto {scheme}
        header_up X-Real-IP {remote_host}
      }
    '';
    virtualHosts."fsend.johnrinehart.dev".extraConfig = ''
      @fsend_api path /v1/* /health /healthz /readyz
      handle @fsend_api {
        reverse_proxy http://127.0.0.1:8446 {
          flush_interval -1
          header_up X-Forwarded-Proto {scheme}
          header_up X-Real-IP {remote_host}
        }
      }

      handle {
        root * ${pkgs.dev.johnrinehart.fsend-web}
        header {
          Strict-Transport-Security "max-age=31536000"
          X-Content-Type-Options "nosniff"
          X-Frame-Options "DENY"
          Referrer-Policy "no-referrer"
          Permissions-Policy "camera=(self), microphone=(), geolocation=()"
          Content-Security-Policy "default-src 'self'; script-src 'self' 'wasm-unsafe-eval'; worker-src 'self'; connect-src 'self' wss://fsend.johnrinehart.dev; style-src 'self' 'unsafe-inline'; img-src 'self' blob: data:; media-src 'self' blob:; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
        }
        @wasm path *.wasm
        header @wasm Cache-Control "public, max-age=300"
        try_files {path} /index.html
        file_server {
          precompressed zstd br gzip
        }
      }
    '';
  };

  systemd.services.caddy = {
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    serviceConfig = forceHardening // {
      Slice = "edge.slice";
      Restart = lib.mkForce "on-failure";
      RestartPreventExitStatus = lib.mkForce "";
      ExecStartPre = lib.mkBefore [
        (pkgs.writeShellScript "caddy-wait-public-ip" ''
          for _ in $(${pkgs.coreutils}/bin/seq 1 60); do
            ${pkgs.iproute2}/bin/ip -4 addr show | ${pkgs.gnugrep}/bin/grep -qF "${publicAddress}/" && exit 0
            ${pkgs.coreutils}/bin/sleep 0.5
          done
          exit 1
        '')
      ];
      LogsDirectory = lib.mkForce "caddy";
      LogsDirectoryMode = lib.mkForce "0750";
      StateDirectoryMode = lib.mkForce "0700";
      CapabilityBoundingSet = lib.mkForce [ "CAP_NET_BIND_SERVICE" ];
      AmbientCapabilities = lib.mkForce [ "CAP_NET_BIND_SERVICE" ];
      MemoryDenyWriteExecute = lib.mkForce true;
      RestrictAddressFamilies = lib.mkForce [
        "AF_INET"
        "AF_INET6"
        "AF_NETLINK"
        "AF_UNIX"
      ];
      SocketBindDeny = "any";
      SocketBindAllow = [
        "tcp:80"
        "tcp:443"
      ];
      IPAddressDeny = [
        "10.77.0.0/24"
        "${vakhtaOverlayCidr}"
      ];
      InaccessiblePaths = lighthousePaths ++ [
        "-/var/lib/ntfy-sh"
        "-/var/lib/private"
        "-/var/lib/postgresql"
        "-/run/postgresql"
        "-/var/lib/vakhta-openbao"
        "-/var/lib/vakhta-pki"
        "-/run/vakhta-pki"
        "-/var/lib/vakhtad"
        "-/run/vakhta-relay"
      ];
    };
  };

  # Mirror-image isolation on the Nebula lighthouse plane so neither nebula
  # nor nebula-registry can see or reach any vakhta/ntfy/caddy/PG resources.
  systemd.services."nebula@mycelium".serviceConfig = {
    Slice = "lighthouse.slice";
    PrivateIPC = lib.mkForce true;
    ProtectSystem = lib.mkForce "strict";
    DevicePolicy = lib.mkForce "closed";
    DeviceAllow = lib.mkForce [ "/dev/net/tun rw" ];
    LockPersonality = lib.mkForce true;
    RestrictRealtime = lib.mkForce true;
    KeyringMode = lib.mkForce "private";
    SystemCallArchitectures = lib.mkForce "native";
    SystemCallFilter = lib.mkForce [
      "@system-service"
      "~@resources"
    ];
    SystemCallErrorNumber = lib.mkForce "EPERM";
    RestrictAddressFamilies = lib.mkForce [
      "AF_INET"
      "AF_NETLINK"
      "AF_UNIX"
    ];
    SocketBindDeny = "any";
    SocketBindAllow = [
      "udp:4242"
      "tcp:2222"
    ];
    InaccessiblePaths = vakhtaAndEdgePaths;
  };

  systemd.services.nebula-registry.serviceConfig = forceHardening // {
    Slice = "lighthouse.slice";
    CapabilityBoundingSet = lib.mkForce [ "CAP_NET_BIND_SERVICE" ];
    AmbientCapabilities = lib.mkForce [ "CAP_NET_BIND_SERVICE" ];
    MemoryDenyWriteExecute = lib.mkForce true;
    RestrictAddressFamilies = lib.mkForce [
      "AF_INET"
      "AF_UNIX"
    ];
    SocketBindDeny = "any";
    SocketBindAllow = [
      "tcp:53"
      "udp:53"
      "tcp:443"
    ];
    IPAddressDeny = "any";
    IPAddressAllow = [
      "127.0.0.1/32"
      "10.77.0.0/24"
      "1.1.1.1/32"
      "9.9.9.9/32"
    ];
    InaccessiblePaths = vakhtaAndEdgePaths ++ [
      "-/var/lib/nebula"
      "-/var/lib/nebula-console"
      "-/var/lib/lighthouse-acme"
    ];
  };

  users.users."nebula-mycelium".uid = nebulaMyceliumUid;
  users.groups."nebula-mycelium".gid = nebulaMyceliumGid;
  users.users.nebula-registry.uid = nebulaRegistryUid;
  users.groups.nebula-registry.gid = nebulaRegistryGid;
  users.users."nebula-vakhta" = {
    isSystemUser = true;
    uid = nebulaVakhtaUid;
    group = "nebula-vakhta";
  };
  users.groups."nebula-vakhta".gid = nebulaVakhtaGid;
  users.users.fsend = {
    isSystemUser = true;
    uid = fsendUid;
    group = "fsend";
  };
  users.groups.fsend.gid = fsendGid;

  # Kernel-enforced cross-plane loopback and overlay firewalling by socket UID.
  # Combined with per-unit cgroupv2 BPF (IPAddressDeny/SocketBindDeny), this
  # prevents the Nebula lighthouse plane and the vakhta/ntfy/caddy plane from
  # opening connections to each other even over loopback.
  networking.nftables.tables.service_isolation = {
    family = "inet";
    content = ''
      chain output {
        type filter hook output priority 0; policy accept;

        ct state established,related accept

        # Only nebula-registry may connect to the Nebula debug SSH console.
        oifname "lo" ct state new tcp dport 2222 meta skuid != ${toString nebulaRegistryUid} drop

        # Nebula lighthouse processes must never connect to vakhta/ntfy/PG/OpenBao.
        oifname "lo" ct state new meta skuid ${toString nebulaMyceliumUid} drop
        oifname "lo" ct state new meta skuid ${toString nebulaVakhtaUid} ip daddr 127.0.0.0/8 drop
        oifname "lo" ct state new meta skuid ${toString nebulaVakhtaUid} meta l4proto != udp drop
        oifname "lo" ct state new meta skuid ${toString nebulaRegistryUid} tcp dport != 2222 drop

        # fsend-server must never initiate new outbound connections over loopback.
        oifname "lo" ct state new meta skuid ${toString fsendUid} drop

        # Caddy can connect only to vakhta-relay (8444), ntfy-sh (8445), and fsend-server (8446) on lo.
        oifname "lo" ct state new meta skuid ${toString caddyUid} tcp dport != { 8444, 8445, 8446 } drop

        # DynamicUser services (vakhtad, vakhta-relay, vakhta-openbao, ntfy-sh,
        # vakhtad-*-proxy) and Caddy/PG/fsend must never initiate new connections
        # into either Nebula overlay. Replies to accepted :8443 sockets
        # already matched ct state established,related above.
        oifname { "nebula.mycelium", "nebula.vakhta" } ct state new meta skuid { ${toString caddyUid}, ${toString postgresUid}, ${toString fsendUid} } drop
        oifname { "nebula.mycelium", "nebula.vakhta" } ct state new meta skuid 61184-65519 drop
      }
    '';
  };

  # Host-level memory & kernel hardening for the 2 GiB droplet.
  zramSwap = {
    enable = true;
    memoryPercent = 50;
  };

  boot.kernel.sysctl = {
    "kernel.unprivileged_bpf_disabled" = 1;
    "kernel.kptr_restrict" = 2;
    "kernel.dmesg_restrict" = 1;
    "kernel.yama.ptrace_scope" = 2;
    "kernel.perf_event_paranoid" = 3;
    "net.core.bpf_jit_harden" = 2;
    "fs.protected_hardlinks" = 1;
    "fs.protected_symlinks" = 1;
    "fs.protected_fifos" = 2;
    "fs.protected_regular" = 2;
    "fs.suid_dumpable" = 0;
    "net.ipv4.conf.all.rp_filter" = 1;
    "net.ipv4.conf.default.rp_filter" = 1;
    "net.ipv4.tcp_syncookies" = 1;
  };
}
