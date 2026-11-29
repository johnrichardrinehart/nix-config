# Cross-compiled siraben/psi coding agent using curl with mbedTLS to keep the
# runtime closure small and free of OpenSSL.
{
  argtable,
  buildPackages,
  cacert,
  callPackage,
  cjson,
  curl,
  gnumake,
  lib,
  libedit,
  lua5_5,
  mbedtls,
  pkg-config,
  psiSrc,
  stdenv,
  zlib,
}:
let
  isCross = stdenv.buildPlatform != stdenv.hostPlatform;

  # Backported from https://github.com/siraben/psi/pull/124 until merged
  # upstream; replace with "${psiSrc}/nix/with-plugins.nix" once landed.
  psiWrapper = callPackage ../nix/psi/with-plugins.nix { };

  mbedtlsLibOnly = mbedtls.overrideAttrs (old: {
    cmakeFlags = (old.cmakeFlags or [ ]) ++ [
      "-DENABLE_PROGRAMS=OFF"
      "-DENABLE_TESTING=OFF"
    ];
    postConfigure = "";
  });

  curlWithMbedtls =
    (curl.override {
      brotliSupport = false;
      http2Support = false;
      opensslSupport = false;
      idnSupport = false;
      http3Support = false;
      pslSupport = false;
      scpSupport = false;
      gssSupport = false;
      zstdSupport = false;
    }).overrideAttrs
      (old: {
        configureFlags = (lib.remove "--without-ssl" old.configureFlags) ++ [
          "--with-mbedtls=${lib.getDev mbedtlsLibOnly}"
          "--with-ca-bundle=${cacert}/etc/ssl/certs/ca-bundle.crt"
        ];
        propagatedBuildInputs = old.propagatedBuildInputs ++ [ mbedtlsLibOnly ];
        nativeCheckInputs = lib.filter (x: (lib.getName x) != "openssl") (old.nativeCheckInputs or [ ]);
        # Drop the wcurl shell script so curl.bin does not pull bash into the image.
        postInstall = (old.postInstall or "") + ''
          rm -f "''${!outputBin}/bin/wcurl"
        '';
      });
in
psiWrapper.addWithPlugins (
  stdenv.mkDerivation {
    pname = "psi";
    version = "0.3.0";
    src = psiSrc;

    patches = [
      # https://github.com/siraben/psi/pull/117
      ../patches/psi/0001-perf-openrouter-cache.patch
      # https://github.com/siraben/psi/pull/118
      ../patches/psi/0002-perf-tui-input-lag.patch
      # https://github.com/siraben/psi/pull/119
      ../patches/psi/0003-perf-resume-scan.patch
      # https://github.com/siraben/psi/pull/120
      ../patches/psi/0004-feat-remember-model.patch
      # https://github.com/siraben/psi/pull/121
      ../patches/psi/0005-perf-large-paste.patch
      # https://github.com/siraben/psi/pull/123
      ../patches/psi/0006-perf-resume-picker-diff.patch
      # https://github.com/siraben/psi/pull/124
      ../patches/psi/0007-nix-with-plugins.patch
    ];

    nativeBuildInputs = [
      gnumake
      pkg-config
    ];

    # Build-platform compiler and zlib for the Lua bytecode embed helper.
    depsBuildBuild = [
      buildPackages.stdenv.cc
    ]
    ++ lib.optionals isCross [ buildPackages.zlib ];

    buildInputs = [
      argtable
      cjson
      curlWithMbedtls
      libedit
      lua5_5
      zlib
    ];

    enableParallelBuilding = true;
    strictDeps = true;

    makeFlags = [
      "CC=${stdenv.cc.targetPrefix}cc"
      "HOST_CC=${buildPackages.stdenv.cc}/bin/cc"
      "PKG_CONFIG=${stdenv.cc.targetPrefix}pkg-config"
      "CA_BUNDLE_FILE=${cacert}/etc/ssl/certs/ca-bundle.crt"
      "LUA_BOOT_FILE=$(out)/share/psi/boot.lua"
    ];

    installFlags = [ "PREFIX=$(out)" ];
    stripAllList = [ "bin" ];

    preBuild = lib.optionalString isCross ''
      makeFlagsArray+=(
        "HOST_CFLAGS_ZLIB=-I${buildPackages.zlib.dev}/include"
        "HOST_LIBS_ZLIB=-L${buildPackages.zlib.out}/lib -lz"
      )
    '';

    passthru = {
      curl = curlWithMbedtls;
    };

    meta = {
      description = "Minimal C and Lua coding agent";
      homepage = "https://github.com/siraben/psi";
      license = lib.licenses.mit;
      mainProgram = "psi";
    };
  }
)
