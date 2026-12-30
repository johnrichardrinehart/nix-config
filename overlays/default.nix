inputs: {
  default =
    final: prev:
    let
      inherit (inputs.nixpkgs) lib;
      packageRoot = ../packages;
      packageEntries = builtins.readDir packageRoot;
      configurationPackageEntries = [
        "display-mode"
        "display-seams"
        "mbp-apple-silicon-qemu-vm.nix"
        "nixos-installer-boot.nix"
        "provision-mac.nix"
        "psi-goose.nix"
        "secretspec"
        "serial-provisioner.nix"
        "shotedit"
        "spice-quartz-overlay.nix"
        "spice-vdagent-wayland.nix"
        "vakhta-runner.nix"
      ];
      isReusablePackage = name: !builtins.elem name configurationPackageEntries;
      packageFiles = lib.filterAttrs (
        name: type:
        isReusablePackage name && type == "regular" && lib.hasSuffix ".nix" name && name != "default.nix"
      ) packageEntries;
      packageDirs = lib.filterAttrs (
        name: type:
        isReusablePackage name
        && type == "directory"
        && builtins.pathExists (packageRoot + "/${name}/default.nix")
      ) packageEntries;
      packagePaths =
        lib.mapAttrs' (
          name: _: lib.nameValuePair (lib.removeSuffix ".nix" name) (packageRoot + "/${name}")
        ) packageFiles
        // lib.mapAttrs (name: _: packageRoot + "/${name}") packageDirs;
      packageArgs = {
        amdgpu = {
          inherit (final.linuxPackages_latest) kernel kernelModuleMakeFlags;
        };
        brightness-sync.brightness-notify = johnPkgs.brightness-notify;
        clipboard-store-notify.cliphist = johnPkgs.cliphist-master;
        clipboard-watch.clipboard-store-notify = johnPkgs.clipboard-store-notify;
        cliphist-master.cliphist = prev.cliphist;
        cliphist-picker.cliphist = johnPkgs.cliphist-master;
        codex-config-merged = {
          name = "codex-config-merged.toml";
          layers = [ ];
          header = final.writeText "codex-config-merged-empty-header.toml" "";
        };
        codex-omx-layer.oh-my-codex = johnPkgs.oh-my-codex;
        confirm-ssh-activity-before-suspend.promptTimeoutSeconds = 15 * 60;
        cursor-agent = {
          inherit (johnPkgs) pi-optmem;
        };
        display-layout = {
          inherit (inputs) display-layout;
          system = final.stdenv.hostPlatform.system;
        };
        droidcam-v4l2loopback.kernel = final.linuxPackages_latest.kernel;
        git-meld = {
          inherit (inputs) git-meld;
          system = final.stdenv.hostPlatform.system;
        };
        keepassxc = {
          inherit (prev) keepassxc;
          inherit (inputs) keepassxc-hybrid;
        };
        keepassxc-hybrid = {
          inherit (inputs) keepassxc-hybrid;
          system = final.stdenv.hostPlatform.system;
        };
        kitkat-rs-faster = {
          inherit (inputs) kitkat-rs;
          system = final.stdenv.hostPlatform.system;
        };
        kitkat-rs-fastest = {
          inherit (inputs) kitkat-rs;
          system = final.stdenv.hostPlatform.system;
        };
        kitkat-rs-low-rss = {
          inherit (inputs) kitkat-rs;
          system = final.stdenv.hostPlatform.system;
        };
        focus-or-spawn.fuzzel = final.fuzzel;
        fprintd.fprintd = prev.fprintd;
        framework-ec-flash = {
          inherit (johnPkgs) framework-ec;
          frameworkTool = final.framework-tool;
        };
        fuzzel-dmenu = {
          inherit (final) fuzzel niri;
        };
        impala.impala = prev.impala;
        iwlwifi = {
          inherit (final.linuxPackages_latest) kernel kernelModuleMakeFlags;
        };
        kill-idle-group.onIdlePackage = johnPkgs.on-idle;
        libmoonshine = {
          diarizationModels = johnPkgs.moonshine-diarization-models;
          onnxruntime = johnPkgs.onnxruntime-openvino;
          inherit (johnPkgs) openvino;
        };
        lock-idle-ssh-sessions = {
          idleTimeoutSeconds = 5 * 60;
          terminalMultiplexer = "tmux";
          inherit (johnPkgs) tmux;
        };
        ssh-session.tmux = johnPkgs.tmux;
        monstar = {
          inherit (inputs) monstar;
          system = final.stdenv.hostPlatform.system;
        };
        moonshine-models-onnx = {
          inherit (final) python3;
          modelDir = johnPkgs.moonshine-models-source;
        };
        moonshine-voice = {
          inherit (johnPkgs) libmoonshine;
        };
        mt76 = {
          inherit (final.linuxPackages_latest) kernel kernelModuleMakeFlags;
        };
        nebula.nebula = prev.nebula;
        niri-cycle-display-mode = {
          inherit (final) fuzzel niri;
        };
        niri-gather-windows.niri = final.niri;
        niri-session-resurrect.niri = final.niri;
        niri-screenshot = {
          inherit (final) fuzzel niri;
          inherit (johnPkgs) wormhole-send;
        };
        omx-agent-tools = {
          inherit (johnPkgs) codex-cli-nix;
          inherit (johnPkgs) oh-my-codex;
        };
        omp = {
          inherit (johnPkgs) context-mode pi-optmem;
        };
        on-idle.idleTimeoutSeconds = 5 * 60;
        onnxruntime-openvino.openvino = johnPkgs.openvino;
        psi = {
          psiSrc = inputs.psi;
        };
        repo-manager = {
          inherit (inputs) repo-manager;
          system = final.stdenv.hostPlatform.system;
        };
        repod = {
          inherit (inputs) repo-manager;
          system = final.stdenv.hostPlatform.system;
        };
        rmux-deck = {
          rmuxDeckSrc = inputs.rmux-deck;
          rmuxSrc = inputs.rmux;
        };
        hibernate-energy = {
          inherit (final.linuxPackages_latest) kernel kernelModuleMakeFlags;
        };
        sleep-deadman = {
          inherit (final.linuxPackages_latest) kernel kernelModuleMakeFlags;
        };
        slicemk-update.slicemk-firmware = johnPkgs.slicemk-firmware;
        thunderbolt = {
          inherit (final.linuxPackages_latest) kernel kernelModuleMakeFlags;
        };
        whisper-voice-type = {
          moonshineVoice = johnPkgs.moonshine-voice;
          model = johnPkgs.moonshine-models-onnx;
        };
        tmux.tmux = prev.tmux;
        tuigreet.tuigreet = prev.tuigreet;
        wl-gammarelay-rs.wl-gammarelay-rs = prev.wl-gammarelay-rs;
        wl-kbptr.wl-kbptr = prev.wl-kbptr;
        wl-kbptr-region.wl-kbptr = johnPkgs.wl-kbptr;
        util-linux.util-linux = prev.util-linux;
      };
      johnPkgs = lib.mapAttrs (
        name: path: final.callPackage path (packageArgs.${name} or { })
      ) packagePaths;
    in
    {
      dev = (prev.dev or { }) // {
        johnrinehart = johnPkgs // {
          psi-plugins = inputs.psi-plugins.packages.${final.stdenv.buildPlatform.system};
        };
      };
    };
}
