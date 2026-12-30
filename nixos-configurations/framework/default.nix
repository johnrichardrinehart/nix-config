{
  config,
  inputs,
  pkgs,
  ...
}:
{
  imports = [
    ./framie.nix
    ./framework.nix
    ./fsend.nix
    ./git-send-email.nix
    ./nebula.nix
    ./neocache.nix
    ./share-webdav.nix
    ./tailscale-nix-builders.nix
  ];

  nixpkgs.hostPlatform = "x86_64-linux";

  # Kernels and initrds live on the 3 GiB XBOOTLDR partition (/boot); the
  # ESP (/efi, a 510 MiB file system) holds systemd-boot only. Each
  # maintenance initrd takes 230 MB.
  dev.johnrinehart.boot.loader.systemd-boot = {
    enable = true;
    configurationLimit = 3;
  };

  boot.loader = {
    efi.canTouchEfiVariables = true;
    efi.efiSysMountPoint = "/efi";
    systemd-boot.xbootldrMountPoint = "/boot";
    timeout = 1;
  };

  dev.johnrinehart.profiles.framework.enable = true;

  # Fetch cached outputs of derivations that set allowSubstitutes = false,
  # such as the bun2nix packages of omp.
  nix.settings.always-allow-substitutes = true;

  dev.johnrinehart.firmware.framework-ec.features = [ "F9-display-toggle" ];
  dev.johnrinehart.firmware.framework-ec.flashService.enable = true;

  # `root-shell` opens a root shell without a password for root and wheel
  # members (nixos-modules/tmux-root-shell.nix).
  dev.johnrinehart.tmux.rootShell.enable = true;

  # The boot menu editor is on, so physical access can already change the
  # kernel command line. The maintenance shell therefore asks for no
  # password; the LUKS passphrase still guards root and swap.
  dev.johnrinehart.maintenanceInitrd = {
    enable = true;
    emergencyAccess = true;
    # The AX210 (ty-a0-gf-a0); iwlwifi loads iwlmvm on request.
    wifiKernelModules = [
      "iwlwifi"
      "iwlmvm"
    ];
  };

  # The built-in camera has no infrared sensor, so a photo can pass for a
  # face. The check can only reject an attempt. The password is always required.
  dev.johnrinehart.desktop.greetd_niri.face = {
    enable = true;
    device = "/dev/v4l/by-id/usb-Generic_Laptop_Camera_200901010001-video-index0";
    inputFormat = "mjpeg";
  };

  # thermal_zone0 is the INT3400 DPTF placeholder, stuck at 20 °C; read the
  # CPU package sensor instead.
  dev.johnrinehart.desktop.greetd_niri.waybar.temperatureSensor.hwmon = {
    pathAbs = "/sys/devices/platform/coretemp.0/hwmon";
    inputFilename = "temp1_input";
  };

  dev.johnrinehart.desktop.greetd_niri.niri.extraConfig = ''
    output "eDP-1" {
        mode "1920x1200@60.001"
        scale 1.0
        transform "normal"
        position x=3840 y=1800
    }
  '';

  # Trust short-lived OpenSSH Ed25519 user certificates minted by vakhta's
  # OpenBao SSH CA so edge runners (uz801-0/uz801-1/uz801-2) can lease direct
  # Tier 0 Nix builds on framie without static keys or control-plane proxying.
  dev.johnrinehart.vakhtaSshCa = {
    enable = true;
    caPublicKey = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIP5KGg+lkuu0gUzr4N2wfBW55LRYAExkip89V9imak+U";
    enableBuilderPrincipal = true;
  };

  environment.systemPackages = [
    inputs.vakhta.packages.${pkgs.stdenv.hostPlatform.system}.vakhta-cli
    pkgs.intel-gpu-tools
    pkgs.dev.johnrinehart.rmux-deck
    pkgs.dev.johnrinehart.rmux-deck.rmux
  ];

  # iwlwifi with debugfs and the requested scan dwell honoured, built out of
  # tree against this kernel (packages/iwlwifi).
  boot.extraModulePackages = [
    (pkgs.dev.johnrinehart.iwlwifi.override {
      inherit (config.boot.kernelPackages) kernel kernelModuleMakeFlags;
    })
  ];
}
