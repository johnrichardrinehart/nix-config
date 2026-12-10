{ util-linux }:

util-linux.overrideAttrs (old: {
  patches = (old.patches or [ ]) ++ [ ../patches/util-linux.patch ];
})
