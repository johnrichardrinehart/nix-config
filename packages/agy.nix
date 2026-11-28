{
  lib,
  nix,
  writeShellApplication,
}:
writeShellApplication {
  name = "agy";
  runtimeInputs = [ nix ];
  text = ''
    exec nix --tarball-ttl 86400 run github:numtide/llm-agents.nix#antigravity-cli -- "$@"
  '';

  meta = {
    description = "Shell wrapper that runs Antigravity CLI (agy) through llm-agents.nix";
    license = lib.licenses.mit;
    mainProgram = "agy";
    maintainers = [ ];
    platforms = lib.platforms.linux ++ lib.platforms.darwin;
  };
}
