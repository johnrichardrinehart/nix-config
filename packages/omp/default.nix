{
  bash,
  chromium,
  context-mode,
  lib,
  nix,
  nodejs,
  pi-optmem,
  python3,
  stdenv,
  writeShellApplication,
}:
let
  mkLlmAgentWrapper = import ../../lib/mk-llm-agent-wrapper.nix {
    inherit lib nix writeShellApplication;
  };
in
mkLlmAgentWrapper {
  name = "omp";
  description = "Shell wrapper that runs OMP through llm-agents.nix";
  baseRuntimeInputs = [
    bash
    nodejs
    python3
  ];
  # Puppeteer's downloaded Chrome cannot use the NixOS dynamic linker.
  runtimeEnv = lib.optionalAttrs stdenv.hostPlatform.isLinux {
    PUPPETEER_EXECUTABLE_PATH = lib.getExe chromium;
  };
  pluginSet = {
    inherit context-mode pi-optmem;
  };
  pluginFlag = "--extension";
  pluginPath = plugin: "${plugin}/lib/node_modules/${lib.getName plugin}";
  pluginRuntimeInputsAttr = "ompRuntimeInputs";
}
