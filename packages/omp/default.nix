{
  bash,
  context-mode,
  lib,
  nix,
  nodejs,
  pi-optmem,
  python3,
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
  pluginSet = {
    inherit context-mode pi-optmem;
  };
  pluginFlag = "--extension";
  pluginPath = plugin: "${plugin}/lib/node_modules/${lib.getName plugin}";
  pluginRuntimeInputsAttr = "ompRuntimeInputs";
}
