{ pkgs, ... }:
let
  nebulaVakhtaConfig = pkgs.writeText "nebula-vakhta-framie.yml" ''
    pki:
      ca: /var/lib/vakhta-nebula/ca.crt
      cert: /var/lib/vakhta-nebula/host.crt
      key: /var/lib/vakhta-nebula/host.key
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
        - proto: icmp
          host: any
      inbound:
        - port: 22
          proto: tcp
          groups:
            - runners
        - proto: icmp
          groups:
            - control-plane
            - runners
  '';
in
{
  dev.johnrinehart.mycelium = {
    enable = true;
    sopsFile = ../../secrets/nebula-framework.yaml;
    firewall.allowPeerHTTPS = true;
  };

  systemd.tmpfiles.rules = [
    "d /var/lib/vakhta-nebula 0700 root root -"
  ];

  # Dedicated vakhta Nebula VPN peer for framie (10.78.0.2/16, groups: operators, runners).
  systemd.services.nebula-vakhta = {
    description = "Dedicated Vakhta Nebula VPN peer (nebula.vakhta)";
    wantedBy = [ "multi-user.target" ];
    after = [ "network-online.target" ];
    wants = [ "network-online.target" ];
    unitConfig.ConditionPathExists = [
      "/var/lib/vakhta-nebula/ca.crt"
      "/var/lib/vakhta-nebula/host.crt"
      "/var/lib/vakhta-nebula/host.key"
    ];
    serviceConfig = {
      Type = "simple";
      ExecStart = "${pkgs.dev.johnrinehart.nebula}/bin/nebula -config ${nebulaVakhtaConfig}";
      Restart = "on-failure";
      RestartSec = "2s";
    };
  };
}
