# Cross-compilable vakhta host execution runner (`vakhta-runner` crate only).
{
  aws-lc,
  buildPackages,
  lib,
  pkg-config,
  rustPlatform,
  stdenv,
  vakhtaSrc,
}:
let
  isCrossAarch64 =
    stdenv.hostPlatform.system == "aarch64-linux"
    && stdenv.buildPlatform.system != stdenv.hostPlatform.system;

  # nixpkgs aws-lc invokes host `go run` during CMake code generation while the
  # cross-stdenv exports CC=<target>-gcc, causing cgo to fail with `-m64`.
  # Wrap host go with CGO_ENABLED=0 and build static aws-lc archives so the
  # resulting aarch64 vakhta-runner binary needs no extra shared libraries on UZ801.
  goNoCgo = buildPackages.writeShellScriptBin "go" ''
    export CGO_ENABLED=0
    export GOOS="${stdenv.buildPlatform.go.GOOS}"
    export GOARCH="${stdenv.buildPlatform.go.GOARCH}"
    export CC="${buildPackages.stdenv.cc}/bin/cc"
    export PATH="${buildPackages.stdenv.cc}/bin:$PATH"
    exec ${buildPackages.go}/bin/go "$@"
  '';

  awsLcUnprefixed = aws-lc.override {
    go = goNoCgo;
    useSharedLibraries = false;
    symbolPrefix = null;
  };

  awsLcPkg =
    if isCrossAarch64 then
      aws-lc.override {
        go = goNoCgo;
        useSharedLibraries = false;
        aws-lc = awsLcUnprefixed;
      }
    else
      aws-lc;
in
rustPlatform.buildRustPackage {
  pname = "vakhta-runner";
  version = "0.1.0";
  src = vakhtaSrc;

  cargoLock.lockFile = "${vakhtaSrc}/Cargo.lock";
  cargoBuildFlags = [
    "-p"
    "vakhta-runner"
    "--bin"
    "vakhta-runner"
  ];

  nativeBuildInputs = [
    pkg-config
  ];
  buildInputs = [
    awsLcPkg
  ];

  AWS_LC_SYS_STATIC = lib.optionalString isCrossAarch64 "1";

  # UZ801 Cortex-A53 lacks optional ARMv8 crypto extensions; enforce -crypto in
  # Rust codegen and supply the cross C compiler for any build scripts.
  CC_aarch64_unknown_linux_gnu = lib.optionalString (
    stdenv.hostPlatform.system == "aarch64-linux"
  ) "${stdenv.cc.targetPrefix}cc";
  CARGO_TARGET_AARCH64_UNKNOWN_LINUX_GNU_RUSTFLAGS = lib.optionalString (
    stdenv.hostPlatform.system == "aarch64-linux"
  ) "-C target-cpu=cortex-a53 -C target-feature=-crypto";

  doCheck = false;

  meta = {
    description = "Host execution runner daemon for the vakhta control plane";
    license = lib.licenses.mit;
    mainProgram = "vakhta-runner";
  };
}
