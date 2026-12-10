{ fetchFromGitHub, tmux }:

tmux.overrideAttrs (
  finalAttrs: _old: {
    version = "3.8a";

    src = fetchFromGitHub {
      owner = "tmux";
      repo = "tmux";
      tag = finalAttrs.version;
      hash = "sha256-mRgO/v2xjkkzmH5PjkQXJ3yjW4JzDM7ocHID/O/1cM8=";
    };
  }
)
