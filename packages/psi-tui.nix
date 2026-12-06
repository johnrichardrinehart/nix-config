# Cross-compiled Zig rewrite of psi with TUI enabled (`-Dtui=true`,
# libghostty-vt, Lua 5.5, LTO) exposed as `psi-tui` on PATH. Reuses the
# target system's glibc, cacert, and mbedTLS libcurl so UZ801 images do not
# duplicate runtime libraries.
{
  buildPackages,
  cacert,
  callPackage,
  curlWithMbedtls,
  glibc,
  lib,
  psiZigSrc,
  stdenv,
  zigCpu ? if stdenv.hostPlatform.isAarch64 then "cortex_a53+crc-crypto" else null,
  zigTarget ? if stdenv.hostPlatform.isAarch64 then "aarch64-linux-gnu.2.38" else null,
}:
let
  isCross = stdenv.buildPlatform != stdenv.hostPlatform;

  psiWrapper = callPackage "${psiZigSrc}/nix/with-plugins.nix" { };

  luaSrcDir = buildPackages.runCommand "lua-5.5-src" { } ''
    mkdir -p "$out"
    tar -xf "${buildPackages.lua5_5.src}" --strip-components=1 -C "$out"
  '';

  ghosttyVtPkg =
    if !isCross && zigCpu == null then
      buildPackages.libghostty-vt
    else
      buildPackages.libghostty-vt.overrideAttrs (old: {
        pname = "libghostty-vt-uz801";
        dontFixup = isCross;
        zigBuildFlags = [
          "--system"
          "${old.deps}"
          "-Dlib-version-string=${old.version}"
          "-Doptimize=ReleaseFast"
          "-Dapp-runtime=none"
          "-Demit-lib-vt=true"
          "-Dsimd=true"
        ]
        ++ lib.optionals isCross [ "-Dtarget=aarch64-linux-gnu" ]
        ++ lib.optionals (zigCpu != null) [ "-Dcpu=${zigCpu}" ];
      });

  curlSoname = "${lib.getLib curlWithMbedtls}/lib/libcurl.so.4";
  runtimeLibPath = lib.makeLibraryPath [ glibc ];
  elfInterp = "${glibc}/lib/${
    if stdenv.hostPlatform.isAarch64 then "ld-linux-aarch64.so.1" else "ld-linux-x86-64.so.2"
  }";

  unwrapped = buildPackages.stdenvNoCC.mkDerivation (finalAttrs: {
    pname = "psi-tui";
    version = "0.4.0";
    src = psiZigSrc;

    nativeBuildInputs = [
      buildPackages.zig_0_16
      buildPackages.lua5_5
      buildPackages.patchelf
    ];

    dontConfigure = true;
    dontFixup = isCross;

    buildPhase = ''
      runHook preBuild
      export ZIG_GLOBAL_CACHE_DIR="$TMPDIR/zig-global-cache"
      export ZIG_LOCAL_CACHE_DIR="$TMPDIR/zig-local-cache"
      mkdir -p "$ZIG_GLOBAL_CACHE_DIR" "$ZIG_LOCAL_CACHE_DIR"

      ghostty_inc="${lib.getDev ghosttyVtPkg}/include"
      if [ ! -d "$ghostty_inc" ]; then
        ghostty_inc="${ghosttyVtPkg}/include"
      fi

      zig build \
        --prefix "$out" \
        -Doptimize=ReleaseFast \
        -Dlto=true \
        -Dtui=true \
        ${lib.optionalString (zigTarget != null) "-Dtarget=${zigTarget}"} \
        ${lib.optionalString (zigCpu != null) "-Dcpu=${zigCpu}"} \
        -Dversion="${finalAttrs.version}" \
        -Dgit-commit="${psiZigSrc.shortRev or "unknown"}" \
        -Dlua-boot-file="" \
        -Dca-bundle-file="${cacert}/etc/ssl/certs/ca-bundle.crt" \
        -Dluac="${buildPackages.lua5_5}/bin/luac" \
        -Dlua-src="${luaSrcDir}/src" \
        -Dghostty-vt-include="$ghostty_inc" \
        -Dghostty-vt-static-lib="${lib.getDev ghosttyVtPkg}/lib/libghostty-vt.a" \
        -Dcurl-include="${lib.getDev curlWithMbedtls}/include" \
        -Dcurl-soname="${curlSoname}"
      runHook postBuild
    '';

    installPhase = ''
      runHook preInstall
      mkdir -p "$out/share/psi"
      cp lua/boot.lua "$out/share/psi/boot.lua"
      cp -r lua/psi "$out/share/psi/psi"

      patchelf \
        --set-interpreter "${elfInterp}" \
        --set-rpath "${runtimeLibPath}" \
        "$out/bin/psi"
      runHook postInstall
    '';

    meta = {
      description = "Zig rewrite of psi coding agent with TUI enabled (libghostty-vt + Lua 5.5)";
      homepage = "https://github.com/johnrichardrinehart/psi";
      license = lib.licenses.mit;
      mainProgram = "psi-tui";
    };
  });
in
psiWrapper.addWithPlugins unwrapped
