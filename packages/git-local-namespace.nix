{
  git,
  fetchpatch2,
}:
git.overrideAttrs (old: {
  pname = "git-local-namespace";
  version = "${old.version}-local-namespace";
  __intentionallyOverridingVersion = true;

  patches = (old.patches or [ ]) ++ [
    (fetchpatch2 {
      name = "git-local-namespace.patch";
      url = "https://github.com/johnrichardrinehart/git/compare/a018953688f1b10bddf91bff8747068f5f4746a4...17b364e79aba95a1eb2e95fd8797254cbc4ddc8a.patch?full_index=1";
      hash = "sha256-oKOh3Al9nZoBMGaeyq1N1vrs77O4KdTAfObRje5CvNw=";
    })
  ];

  # t0050 and t7527 depend on the build filesystem and fail on ZFS builders
  # with formD normalization, like the tests that nixpkgs already disables for ZFS.
  preInstallCheck = (old.preInstallCheck or "") + ''
    disable_test t0050-filesystem
    disable_test t7527-builtin-fsmonitor
  '';
})
