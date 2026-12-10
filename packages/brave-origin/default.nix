# Brave Origin: Brave without rewards, wallet, and AI features. It ships from
# the same brave/brave-browser release as brave; keep the versions equal.
import ../brave/make-brave.nix rec {
  pname = "brave-origin";
  version = "1.101.63";

  archives = {
    aarch64-linux = {
      url = "https://github.com/brave/brave-browser/releases/download/v${version}/brave-origin_${version}_arm64.deb";
      hash = "sha256-QXBRHjYRTdcAHW5CMj/B2QMwzmqiQ35uy4GMk+DjCYU=";
    };
    x86_64-linux = {
      url = "https://github.com/brave/brave-browser/releases/download/v${version}/brave-origin_${version}_amd64.deb";
      hash = "sha256-xLr7QrwVnuSV4TQlmzKdY3wvvS5dLPWGG4YxfrX59kg=";
    };
    aarch64-darwin = {
      url = "https://github.com/brave/brave-browser/releases/download/v${version}/Brave-Origin-arm64.dmg";
      hash = "sha256-DkpGUODYvlvy2YIbwuMk4H2pRE7px0v8l5HxoLdCXpQ=";
    };
  };

  flavor = "origin";
  optStem = "brave-origin";
  fileStem = "brave-origin";
  appIdStem = "com.brave.Origin";
  darwinStem = "Brave Origin";
  changelogFile = "CHANGELOG_DESKTOP_ORIGIN.md";
  homepage = "https://brave.com/origin/";
  innerBinary = "brave";
}
