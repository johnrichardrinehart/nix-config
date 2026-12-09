# nix-darwin configuration for Maryna's Apple Silicon MacBook Pro
# (`maryna-mbp`, Mycelium peer 10.77.0.16/24).
#
# Apply from scratch or update in place on the Mac with:
#   nix run github:johnrichardrinehart/nix-config#provision-maryna-mbp
#
# Keep this configuration minimal so macOS defaults, user dotfiles, and
# Determinate Nix stay untouched.
{ inputs }:
{
  imports = [
    inputs.sops-nix.darwinModules.sops
    ../../darwin-modules/mycelium
  ];

  nixpkgs.hostPlatform = "aarch64-darwin";

  system.stateVersion = 6;
  system.primaryUser = "marybrave";

  # Determinate Nix owns /etc/nix/nix.conf and systems.determinate.nix-daemon.
  nix.enable = false;

  # Preserve the user's existing macOS zsh prompt instead of setting `prompt suse`.
  programs.zsh.promptInit = "";

  # Decrypt SOPS secrets with the Mac's existing ED25519 SSH host key.
  # Disable GPG SSH key import so gnupg is not pulled into the closure.
  sops = {
    age.sshKeyPaths = [ "/etc/ssh/ssh_host_ed25519_key" ];
    gnupg.sshKeyPaths = [ ];
  };

  dev.johnrinehart.mycelium = {
    enable = true;
    sopsFile = ../../secrets/nebula-maryna-mbp.yaml;
    firewall.allowPeerHTTPS = true;
  };
}
