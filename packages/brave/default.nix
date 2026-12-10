# nixpkgs removed brave and brave-origin ("brave: drop", nixpkgs#582838), so
# this repository packages them. make-brave.nix is the last nixpkgs
# expression. Keep version equal to brave-origin's. Track
# https://github.com/brave/brave-browser/releases/latest for security fixes.
import ./make-brave.nix rec {
  pname = "brave";
  version = "1.101.63";

  archives = {
    aarch64-linux = {
      url = "https://github.com/brave/brave-browser/releases/download/v${version}/brave-browser_${version}_arm64.deb";
      hash = "sha256-pn5eCfF91AvAJPc9joP0as/Op4i/CkoVevNAI7ywB8w=";
    };
    x86_64-linux = {
      url = "https://github.com/brave/brave-browser/releases/download/v${version}/brave-browser_${version}_amd64.deb";
      hash = "sha256-jbM7GhDiKXbR9f1fEN5DybnI3EWi3n/NJx4g5t5lA5Y=";
    };
    aarch64-darwin = {
      url = "https://github.com/brave/brave-browser/releases/download/v${version}/Brave-Browser-arm64.dmg";
      hash = "sha256-yIPwvDlmGvTognoXHFaKX8sj1TQ7uWjgQXZSU6mZJ5E=";
    };
  };

  flavor = "browser";
  optStem = "brave";
  fileStem = "brave-browser";
  appIdStem = "com.brave.Browser";
  darwinStem = "Brave Browser";
  changelogFile = "CHANGELOG_DESKTOP.md";
  homepage = "https://brave.com/";
  innerBinary = "brave";
}
