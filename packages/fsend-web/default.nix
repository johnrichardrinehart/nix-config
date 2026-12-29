{
  lib,
  stdenvNoCC,
  brotli,
  fsend,
  go_1_27,
  gzip,
  nodejs,
  pkgsCross,
  quirc,
  zstd,
}:

let
  wasiCC = pkgsCross.wasi32.stdenv.cc;
in
stdenvNoCC.mkDerivation (finalAttrs: {
  pname = "fsend-web";
  inherit (fsend) version src patches;

  nativeBuildInputs = [
    brotli
    go_1_27
    gzip
    nodejs
    wasiCC
    zstd
  ];

  postPatch = ''
    sed -i 's/^go .*/go 1.26/' go.mod
    ln -s ${fsend.goModules} vendor
    mkdir -p cmd/fsend-wasm
    cp ${./wasm/main.go} cmd/fsend-wasm/main.go
  '';

  buildPhase = ''
    runHook preBuild

    export HOME="$TMPDIR/go-home"
    export GOCACHE="$TMPDIR/go-cache"
    export GOTOOLCHAIN=local
    mkdir -p "$HOME" "$GOCACHE" dist

    GOOS=js GOARCH=wasm go build \
      -buildvcs=false \
      -mod=vendor \
      -trimpath \
      -ldflags="-s -w -X=github.com/polius/fsend/internal/version.Version=${finalAttrs.version}" \
      -o dist/fsend.wasm \
      ./cmd/fsend-wasm

    ${wasiCC}/bin/${wasiCC.targetPrefix}clang \
      -O3 \
      -mexec-model=reactor \
      -I${quirc.src}/lib \
      ${quirc.src}/lib/decode.c \
      ${quirc.src}/lib/identify.c \
      ${quirc.src}/lib/quirc.c \
      ${quirc.src}/lib/version_db.c \
      ${./quirc_wasm/quirc_wasm.c} \
      -lm \
      -Wl,--strip-all \
      -o dist/quirc.wasm

    cp ${go_1_27}/share/go/lib/wasm/wasm_exec.js dist/wasm_exec.js
    cp -r ${./web}/. dist/
    chmod -R u+w dist

    runHook postBuild
  '';

  doCheck = stdenvNoCC.buildPlatform.canExecute stdenvNoCC.hostPlatform;

  checkPhase = ''
    runHook preCheck

    for js_file in dist/app.js dist/worker.js dist/vfs.js ${./test/e2e.mjs}; do
      node --check "$js_file"
    done

    FSEND_BIN="${fsend}/bin/fsend" \
    FSEND_WASM="$PWD/dist/fsend.wasm" \
    QUIRC_WASM="$PWD/dist/quirc.wasm" \
    WASM_EXEC_JS="$PWD/dist/wasm_exec.js" \
    VFS_JS="$PWD/dist/vfs.js" \
      node ${./test/e2e.mjs}

    runHook postCheck
  '';

  installPhase = ''
    runHook preInstall

    mkdir -p "$out"
    cp -r dist/. "$out/"

    for asset in "$out"/*.wasm "$out"/*.js "$out"/*.css "$out"/*.html "$out"/*.svg "$out/.well-known"/*.json; do
      zstd -q -19 -k "$asset"
      brotli -q 11 -k "$asset"
      gzip -9 -n -k "$asset"
    done

    runHook postInstall
  '';

  meta = {
    description = "Zero-knowledge post-quantum browser client for fsend";
    homepage = "https://fsend.johnrinehart.dev";
    license = lib.licenses.mit;
    maintainers = with lib.maintainers; [ johnrichardrinehart ];
    platforms = lib.platforms.all;
  };
})
