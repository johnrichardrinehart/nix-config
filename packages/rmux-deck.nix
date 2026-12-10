# Builds rmux (without its web/HTTP server feature) and rmux-deck from pinned
# flake inputs. MixOS passes withSystemd = false to keep systemd and bash out
# of the UZ801 closure; src/accounting.rs falls back when systemd-run is absent.
{
  alsa-lib,
  buildPackages,
  lib,
  makeBinaryWrapper,
  pkg-config,
  rmuxDeckSrc,
  rmuxSrc,
  rustPlatform,
  sqlite,
  stdenv,
  systemd ? null,
  withSystemd ? stdenv.hostPlatform.isLinux,
}:
let
  rmuxManifest = builtins.fromTOML (builtins.readFile "${rmuxSrc}/Cargo.toml");
  rmuxDeckManifest = builtins.fromTOML (builtins.readFile "${rmuxDeckSrc}/Cargo.toml");
  rmuxClientDep = rmuxDeckManifest.workspace.dependencies."rmux-client";
  rmuxGitUrl = rmuxClientDep.git;
  rmuxGitRev = rmuxClientDep.rev;

  rmux = rustPlatform.buildRustPackage {
    pname = rmuxManifest.package.name;
    inherit (rmuxManifest.workspace.package) version;
    src = rmuxSrc;

    cargoLock.lockFile = "${rmuxSrc}/Cargo.lock";
    # Disable the default "web" feature so no HTTP server is built or included.
    buildNoDefaultFeatures = true;
    doCheck = false;
  };

  # Strip git source lines for rmux workspace crates from Cargo.lock so
  # importCargoLock resolves them as local path dependencies from rmuxSrc
  # without reaching out over the network during pure flake builds.
  rmuxLockUrl = "source = \"git+${rmuxGitUrl}?rev=${rmuxGitRev}#${rmuxGitRev}\"";
  patchedCargoLock = builtins.replaceStrings [ "${rmuxLockUrl}\n" ] [ "" ] (
    builtins.readFile "${rmuxDeckSrc}/Cargo.lock"
  );

  patchedCargoLockFile = buildPackages.writeText "rmux-deck-Cargo.lock" patchedCargoLock;

  patchedSrc = buildPackages.runCommand "rmux-deck-src" { } ''
    mkdir -p $out
    cp -r \
      ${rmuxDeckSrc}/Cargo.toml \
      ${rmuxDeckSrc}/assets \
      ${rmuxDeckSrc}/crates \
      ${rmuxDeckSrc}/examples \
      ${rmuxDeckSrc}/plugins \
      ${rmuxDeckSrc}/src \
      $out/
    chmod -R u+w $out
    cp ${patchedCargoLockFile} $out/Cargo.lock
    substituteInPlace $out/Cargo.toml \
      --replace-fail 'rmux-client = { git = "${rmuxGitUrl}", rev = "${rmuxGitRev}" }' \
                     'rmux-client = { path = "${rmuxSrc}/crates/rmux-client" }' \
      --replace-fail 'rmux-os = { git = "${rmuxGitUrl}", rev = "${rmuxGitRev}" }' \
                     'rmux-os = { path = "${rmuxSrc}/crates/rmux-os" }' \
      --replace-fail 'rmux-proto = { git = "${rmuxGitUrl}", rev = "${rmuxGitRev}" }' \
                     'rmux-proto = { path = "${rmuxSrc}/crates/rmux-proto" }' \
      --replace-fail 'rmux-sdk = { git = "${rmuxGitUrl}", rev = "${rmuxGitRev}" }' \
                     'rmux-sdk = { path = "${rmuxSrc}/crates/rmux-sdk" }'
  '';

  runtimePath = [
    rmux
  ]
  ++ lib.optionals (withSystemd && stdenv.hostPlatform.isLinux && systemd != null) [
    systemd
  ];
in
rustPlatform.buildRustPackage {
  pname = rmuxDeckManifest.package.name;
  inherit (rmuxDeckManifest.workspace.package) version;
  src = patchedSrc;

  cargoLock.lockFileContents = patchedCargoLock;
  nativeBuildInputs = [
    makeBinaryWrapper
    pkg-config
  ];
  buildInputs = [ sqlite ] ++ lib.optional stdenv.hostPlatform.isLinux alsa-lib;
  LIBSQLITE3_SYS_USE_PKG_CONFIG = "1";
  doCheck = false;

  # Target C compiler for vendored C crates (such as mlua's lua54) when
  # cross-compiling.
  CC_aarch64_unknown_linux_gnu = lib.optionalString (
    stdenv.hostPlatform.system == "aarch64-linux"
  ) "${stdenv.cc.targetPrefix}cc";

  postInstall = ''
    mkdir -p $out/share/oxbow/plugins
    cp plugins/*.lua $out/share/oxbow/plugins/
    install -Dm644 examples/plugins.toml $out/share/oxbow/plugins.example.toml
    install -Dm644 examples/init.lua $out/share/oxbow/init.example.lua
    install -Dm644 examples/scripts/list-groups.lua $out/share/oxbow/scripts/list-groups.lua
    install -Dm644 examples/scripts/group-by-backend.lua $out/share/oxbow/scripts/group-by-backend.lua
    install -Dm644 assets/pi-status.mjs $out/share/oxbow/pi-status.mjs
    install -Dm644 assets/pi-voice.mjs $out/share/oxbow/pi-voice.mjs
    install -Dm644 assets/pi-pr.mjs $out/share/oxbow/pi-pr.mjs
    install -Dm644 assets/pi-control.mjs $out/share/oxbow/pi-control.mjs
    cat > $out/share/oxbow/pi-extension.js <<EOF
    import { autoStatus } from "./pi-status.mjs";
    export default (pi) => autoStatus(pi, { rmuxBinary: "${rmux}/bin/rmux" });
    EOF
    wrapProgram $out/bin/oxbow \
      --prefix PATH : ${lib.makeBinPath runtimePath}
  '';

  passthru = { inherit rmux; };

  meta = {
    description = "Oxbow — keyboard-driven control deck for coding agents";
    homepage = "https://forgejo.desktop.restivo.me/jrestivo/rmux-deck";
    license = with lib.licenses; [
      mit
      asl20
    ];
    mainProgram = "oxbow";
  };
}
