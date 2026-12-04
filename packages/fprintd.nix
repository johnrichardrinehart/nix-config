# Pinned to unreleased fprintd master for libfprint/fprintd!88 (ad7cebcb,
# "device: Only interactively authorize if requested to do so"), so fprintd
# passes POLKIT_CHECK_AUTHORIZATION_FLAGS_ALLOW_USER_INTERACTION only when
# the D-Bus caller sets ALLOW_INTERACTIVE_AUTHORIZATION. Non-interactive
# callers such as Wayland lock screens otherwise deadlock waiting on a hidden
# polkit dialog after suspend/resume.
#
# Move away from this revision-pinned variant once an upstream fprintd tag
# includes ad7cebcb and nixpkgs ships that release.
{ fprintd, fetchFromGitLab }:

fprintd.overrideAttrs (_old: {
  version = "1.94.5-unstable-2026-12-03";
  src = fetchFromGitLab {
    domain = "gitlab.freedesktop.org";
    owner = "libfprint";
    repo = "fprintd";
    rev = "ad7cebcbad8e2536fb9ce41fc408e632fa6d600a";
    hash = "sha256-xkenjN1d/UUF1WF5W2lnjEK71x2N4cP6da0V80JPofY=";
  };
})
