{
  bash,
  chromium,
  context-mode,
  fetchpatch2,
  lib,
  nix,
  nodejs,
  pi-optmem,
  python3,
  stdenv,
  writeShellApplication,
  writeText,
}:
let
  mkLlmAgentWrapper = import ../../lib/mk-llm-agent-wrapper.nix {
    inherit
      lib
      nix
      writeShellApplication
      writeText
      ;
  };
  # https://github.com/can1357/oh-my-pi/pull/24841: fall back to Cursor RunSSE
  # on NGHTTP2_INTERNAL_ERROR, resolve completed turns on HTTP/2 resets, and
  # expose providers.cursor.transport. CHANGELOG hunks conflict with released
  # omp, so exclude them.
  cursorHttp2FallbackPatch = fetchpatch2 {
    name = "omp-cursor-http2-fallback.patch";
    url = "https://github.com/johnrichardrinehart/oh-my-pi/compare/114a051c3b4411f44214cdd8bde66e3f009ed968...a9d628184ed72538967c10daf179fda8157b2da3.diff?full_index=1";
    excludes = [
      "packages/ai/CHANGELOG.md"
      "packages/coding-agent/CHANGELOG.md"
    ];
    hash = "sha256-WuwEprP4qBLpzj1RiRqryeCZtP2ft5I87oLy+8riD0c=";
  };
in
mkLlmAgentWrapper {
  name = "omp";
  description = "Shell wrapper that runs patched OMP through llm-agents.nix";
  baseRuntimeInputs = [
    bash
    nodejs
    python3
  ];
  # Puppeteer's downloaded Chrome cannot use the NixOS dynamic linker.
  runtimeEnv = lib.optionalAttrs stdenv.hostPlatform.isLinux {
    PUPPETEER_EXECUTABLE_PATH = lib.getExe chromium;
  };
  patches = [ cursorHttp2FallbackPatch ];
  pluginSet = {
    inherit context-mode pi-optmem;
  };
  pluginFlag = "--extension";
  pluginPath = plugin: "${plugin}/lib/node_modules/${lib.getName plugin}";
  pluginRuntimeInputsAttr = "ompRuntimeInputs";
}
