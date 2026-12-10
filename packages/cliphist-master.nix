# Pinned to unreleased cliphist master for per-entry timestamps, so clipboard
# history shows when each entry was stored: `cliphist list -fields id,timestamp,preview`.
# Landed upstream in sentriz/cliphist@673311f ("feat: add entry metadata and
# configurable list fields"), plus `wipe -older-than` (31d536e, closes
# https://github.com/sentriz/cliphist/issues/100). No release since 0.7.0 ships it.
# Drop this override once nixpkgs carries a cliphist release > 0.7.0.
{ cliphist, fetchFromGitHub }:

cliphist.overrideAttrs (_old: {
  version = "0.7.0-unstable-2026-12-01";
  src = fetchFromGitHub {
    owner = "sentriz";
    repo = "cliphist";
    rev = "9dc71f4182400b38b92e5e6c877010a01bd70020";
    hash = "sha256-m7kJP2s8dpGF5zFHrch9fNaLPXeuVmkzhLJX9PN2PGc=";
  };
  vendorHash = "sha256-fDl+ul1t2Ux1w5WcCo6YMJtrcC20o+eUEO3NNycSNvI=";
})
