{
  lib,
  openvino,
  fetchFromGitHub,
}:

openvino.overrideAttrs (
  finalAttrs: old: {
    version = "2026.5.1";

    src = fetchFromGitHub {
      owner = "openvinotoolkit";
      repo = "openvino";
      tag = finalAttrs.version;
      fetchSubmodules = true;
      hash = "sha256-NF36trlLQcF5+o/snzmdqduzPyN5L7BH94d9+GAyzPg=";
    };

    # 2026.5.1 includes the GCC 16 aarch64 autovec fix.
    patches = lib.filter (p: baseNameOf p != "gcc-16-fix.patch") (old.patches or [ ]);
  }
)
