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
  # https://github.com/can1357/oh-my-pi/pull/25185: decode all WHATWG HTML5
  # named character references in pi-utils/dom/parser and pi-tui Markdown.
  # Exclude CHANGELOG and test files so floating omp releases apply cleanly.
  htmlNamedEntitiesPatch = fetchpatch2 {
    name = "omp-html-named-entities.patch";
    url = "https://github.com/johnrichardrinehart/oh-my-pi/compare/a1f4b2567db4f911da9f62486a7c2030d35055d2...8a5a96367844d827e3593122c9e4aaa688dd67b2.diff?full_index=1";
    excludes = [
      "packages/coding-agent/CHANGELOG.md"
      "packages/coding-agent/test/mcp/elicitation.test.ts"
      "packages/coding-agent/test/ui/forms/html-form.test.tsx"
      "packages/tui/CHANGELOG.md"
      "packages/tui/test/markdown/render.test.ts"
      "packages/utils/CHANGELOG.md"
      "packages/utils/test/dom.test.ts"
    ];
    hash = "sha256-oZkbwSx0r9SXV1Mh3ffFzOoMFnBbnQ98DK4OdSedMeg=";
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
  patches = [
    cursorHttp2FallbackPatch
    htmlNamedEntitiesPatch
  ];
  pluginSet = {
    inherit context-mode pi-optmem;
  };
  pluginFlag = "--extension";
  pluginPath = plugin: "${plugin}/lib/node_modules/${lib.getName plugin}";
  pluginRuntimeInputsAttr = "ompRuntimeInputs";
}
