{
  inputs,
  lib,
  modulesPath,
  pkgs,
  ...
}:
let
  # This lighthouse's address on the mycelium overlay, from its certificate.
  overlayAddress = "10.77.0.1";
in
{
  imports = [
    (modulesPath + "/virtualisation/digital-ocean-config.nix")
    inputs.disko.nixosModules.disko
    inputs.self.nixosModules.bluez
    inputs.self.nixosModules.mycelium
    ./disko.nix
    ./vakhta-stack.nix
  ];

  nixpkgs.hostPlatform = "x86_64-linux";
  nixpkgs.overlays = [ inputs.self.overlays.default ];
  networking = {
    hostName = "nebula-lighthouse";
    useDHCP = true;
    enableIPv6 = false;
    nameservers = [
      "1.1.1.1"
      "9.9.9.9"
    ];
    nftables.enable = true;
    firewall.allowedTCPPorts = [
      22
      80
      443
    ];
    # UDP 443 serves the fsend STUN and UDP relay. UDP 4243 serves the vakhta Nebula VPN. Mycelium uses UDP 4242.
    firewall.allowedUDPPorts = [
      443
      4243
    ];
    firewall.interfaces."nebula.vakhta".allowedTCPPorts = [
      8443
    ];
  };

  # Run latest mainline stable (7.3.8), which fixes CVE-2026-143532 (TCP port
  # hijack via SO_REUSEPORT bind cache) and recent networking/DRM CVEs.
  boot.kernelPackages = pkgs.linuxPackages_latest;

  # Droplet has no unprivileged interactive users; remove SUID/polkit attack
  # surface (also mitigates glibc CVE-2026-136270 and libdbus CVE-2026-143951).
  security.sudo.enable = false;
  security.polkit.enable = false;
  services.do-agent.enable = false;

  # The DigitalOcean guest profile enables partition and ext4 growth. Keep
  # both explicit: the 8 GiB image must grow on a 50 GiB Droplet's first boot.
  boot.growPartition = true;
  fileSystems."/".autoResize = true;

  disko.memSize = 2048;

  virtualisation.digitalOcean = {
    # Cloud-init reads the metadata keys; don't race it or rebuild from user data.
    setSshKeys = false;
    seedEntropy = false;
    rebuildFromUserData = false;
  };
  services.cloud-init = {
    enable = true;
    settings = {
      datasource_list = [
        "ConfigDrive"
        "DigitalOcean"
      ];
      # NixOS handles DHCP, the hostname, root growth and SSH host keys.
      network.config = "disabled";
      preserve_hostname = true;
      growpart.mode = "off";
      resize_rootfs = false;
      ssh_deletekeys = false;
      ssh_genkeytypes = [ ];
    };
    # ConfigDrive injects an empty script and an Ubuntu-only machine-ID script.
    # Neither applies to NixOS; keep the other cloud-init stages.
    settings.cloud_final_modules = lib.mkForce [
      "rightscale_userdata"
      "scripts-vendor"
      "scripts-per-once"
      "scripts-per-boot"
      "scripts-user"
      "ssh-authkey-fingerprints"
      "keys-to-console"
      "phone-home"
      "final-message"
      "power-state-change"
    ];
  };

  boot = {
    initrd.availableKernelModules = [
      "ahci"
      "virtio_pci"
      "virtio_blk"
      "virtio_scsi"
    ];
    loader.grub = {
      enable = true;
      # Both Disko and the DigitalOcean profile contribute this device.
      # Select it once for upgrades; the image builder overrides it in its VM.
      devices = lib.mkOverride 90 [ "/dev/vda" ];
    };
  };

  services.openssh = {
    enable = true;
    hostKeys = [
      {
        path = "/etc/ssh/ssh_host_ed25519_key";
        type = "ed25519";
      }
    ];
    settings = {
      PasswordAuthentication = false;
      KbdInteractiveAuthentication = false;
      PermitRootLogin = "prohibit-password";
    };
  };

  users.users.root.openssh.authorizedKeys.keys = [
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIJ61iahx0HtGVD0qtBFIr8nTPivNxQimrqaloBazYCPK john@nixos"
  ];

  systemd.tmpfiles.rules = [ "d /var/lib/nebula 0750 root nebula-mycelium -" ];

  # A fresh installation has no credentials yet. Skip Nebula (without a failed
  # service) until the operator installs all three files out of band.
  systemd.services."nebula@mycelium".unitConfig.ConditionPathExists = [
    "/var/lib/nebula/ca.crt"
    "/var/lib/nebula/host.crt"
    "/var/lib/nebula/host.key"
  ];

  dev.johnrinehart.mycelium = {
    enable = true;
    role = "lighthouse";
    trustCA.enable = false;
    ca = "/var/lib/nebula/ca.crt";
    cert = "/var/lib/nebula/host.crt";
    key = "/var/lib/nebula/host.key";
    lighthouse.address = overlayAddress;
    serverTLS = {
      enable = true;
      name = "lighthouse";
    };
    firewall.inbound = [
      {
        port = "8443";
        proto = "tcp";
      }
    ];
    registry = {
      # Mobile Nebula sends all queries here when it has no match domains.
      upstreamResolvers = [
        "1.1.1.1"
        "9.9.9.9"
      ];
      staticRecords = {
        vakhta = overlayAddress;
      };
    };
  };

  system.stateVersion = "26.05";
}
