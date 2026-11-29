{
  coreutils,
  lib,
  nix,
  stdenv,
  writeShellApplication,
}:
let
  system = stdenv.hostPlatform.system;
  # app.neocache.io serves a tarball flake naming the newest complete static
  # client release in the public fuzzybear3965/neocache cache, for
  # x86_64-linux and aarch64-linux. `builtins.fetchClosure` copies it from
  # there, so this host must trust that cache's key (the neocache module's
  # default substitute caches include it).
  bootstrap = "tarball+https://app.neocache.io/bootstrap.nix";
in
writeShellApplication {
  name = "neocache";
  runtimeInputs = [
    coreutils
    nix
  ];
  # Runs the self-updated Neocache client pointed to by the per-user GC-root
  # symlink (`$XDG_STATE_HOME/neocache/current-client`). On first run (or if
  # the store path was garbage-collected), bootstraps once via app.neocache.io
  # and pins the result as an indirect Nix GC root; subsequent updates are
  # fetched in the background by `neocache` itself via `nix copy`.
  text = ''
    state_home="''${XDG_STATE_HOME:-''${HOME:-/tmp}/.local/state}"
    link="''${NEOCACHE_MANAGED_CLIENT_LINK:-$state_home/neocache/current-client}"

    export NEOCACHE_MANAGED_CLIENT_LINK="$link"
    export NEOCACHE_NIX_BIN="${nix}/bin/nix"
    export NEOCACHE_NIX_STORE_BIN="${nix}/bin/nix-store"

    if [ -x "$link/bin/neocache" ]; then
      exec "$link/bin/neocache" "$@"
    fi

    mkdir -p "$(dirname "$link")"
    client="$(nix --extra-experimental-features 'nix-command flakes fetch-closure' \
      --tarball-ttl 0 eval --raw ${lib.escapeShellArg "${bootstrap}#packages.${system}.default"})"
    if ! nix-store --add-root "$link" --indirect --realise "$client" >/dev/null 2>&1; then
      tmp_link="''${link}.tmp.$$"
      rm -f "$tmp_link"
      ln -s "$client" "$tmp_link"
      mv -Tf "$tmp_link" "$link"
    fi
    exec "$client/bin/neocache" "$@"
  '';

  meta = {
    description = "Self-updating launcher for the Neocache static client";
    mainProgram = "neocache";
    platforms = [
      "x86_64-linux"
      "aarch64-linux"
    ];
  };
}
