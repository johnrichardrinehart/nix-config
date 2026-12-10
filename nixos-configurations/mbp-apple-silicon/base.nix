{
  inputs,
  lib,
  ...
}:
{
  imports = [
    ./disko.nix
    inputs.disko.nixosModules.disko
  ];

  nixpkgs.hostPlatform = "aarch64-linux";

  networking = {
    hostName = lib.mkDefault "guest-nixos-vm";
    networkmanager.enable = lib.mkDefault true;
  };

  boot = {
    initrd.availableKernelModules = [
      "virtio_pci"
      "virtio_blk"
      "virtio_scsi"
    ];
    # Bring the display up in stage 1 so early boot is visible on the virtual
    # display.
    initrd.kernelModules = [ "virtio_gpu" ];
    kernelModules = [ "virtio_gpu" ];
    # tty0 puts the kernel log on the virtual display; hvc0 stays last so it
    # remains /dev/console and keeps the serial getty provisioning runs over.
    kernelParams = [
      "console=tty0"
      # GTK GL apps (satty) hand llvmpipe frames to niri as udmabufs, capped
      # at 64 MiB by default. A fullscreen canvas on the 5120-wide output at
      # integer scale 2 needs ~100 MiB; above the cap UDMABUF_CREATE fails
      # with EINVAL and the window draws white.
      "udmabuf.size_limit_mb=256"
      "console=hvc0"
    ];
    loader = {
      systemd-boot.enable = lib.mkDefault true;
      efi.canTouchEfiVariables = lib.mkDefault false;
    };
  };

  # virtio-gpu has no virglrenderer behind it on a macOS host, so Mesa only
  # offers llvmpipe. With this variable, niri keeps the render-drm-device
  # below as its render node. Pairs with the software-EGL patches in
  # niri-software-egl.nix (niri-wm/niri#3959 and niri-wm/niri#4614).
  systemd.user.settings.Manager.DefaultEnvironment = "NIRI_ALLOW_SOFTWARE_EGL=1";
  # Keys reach the guest already in Dvorak (see the niri input override
  # below). The Linux console takes its keymap from this xkb setting, and
  # the shared locale module selects Dvorak, so the VTs would remap a second
  # time.
  services.xserver.xkb.variant = lib.mkForce "";

  # niri's shared config ends with `include optional=true "/tmp/niri.kdl"`, so
  # this is where machine-local overrides go.
  #
  # debug: point niri's renderer at the primary node: virtio-gpu's render node
  # cannot back a software EGL renderer, and Smithay registers the GPU under
  # card0 instead. Pairs with the software-EGL patches in
  # niri-software-egl.nix (niri-wm/niri#3959 and niri-wm/niri#4614).

  # input: the Mac sends Dvorak key codes from both physical keyboards: the
  # built-in one through keyboard-remap, the SliceMK from its firmware. SPICE
  # combines them into one virtual keyboard. U.S. XKB preserves those codes.
  #
  # output: QEMU advertises the MacBook panel's native mode (3024x1898) to the
  # guest at scale 1, which leaves the bar, windows and text tiny. 1.5 gives a
  # logical 2016x1265 - readable, with more room than an integer 2x. The
  # launcher sizes every Virtual-N after the Mac's primary monitor, so this
  # assumes the panel is primary and only names the first head.
  environment.etc."niri/vm-overrides.kdl".text = ''
    debug {
        render-drm-device "/dev/dri/card0"
    }

    input {
        keyboard {
            xkb {
                layout "us"
            }
        }
    }

    output "Virtual-1" {
        scale 1.5
    }
  '';
  systemd.tmpfiles.rules = [ "L+ /tmp/niri.kdl - - - - /etc/niri/vm-overrides.kdl" ];

  # Lets a SPICE client resize the guest displays and share the clipboard;
  # inert when the guest is run without a SPICE channel.
  services.spice-vdagentd.enable = lib.mkDefault true;

  virtualisation.diskSize = lib.mkDefault (64 * 1024);
}
