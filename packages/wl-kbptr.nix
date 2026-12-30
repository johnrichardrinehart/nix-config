# Pinned to unreleased wl-kbptr main for `--drag`, which holds the left button
# between two selections. Release 0.4.1 does not have the flag.
# Drop this override once nixpkgs carries a wl-kbptr release > 0.4.1.
{ wl-kbptr, fetchFromGitHub }:

wl-kbptr.overrideAttrs (_old: {
  version = "0.4.1-unstable-2026-10-01";
  src = fetchFromGitHub {
    owner = "moverest";
    repo = "wl-kbptr";
    rev = "6ef84f398816b7a007ba969047e43d095f332175";
    hash = "sha256-nprdHawJqZK0zL0XcHuxmJquDLPKjl1z0rx5cRbkDe0=";
  };
})
