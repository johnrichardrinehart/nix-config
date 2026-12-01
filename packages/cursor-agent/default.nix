{
  lib,
  nix,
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
  name = "cursor-agent";
  description = "Shell wrapper that runs Cursor Agent through llm-agents.nix";
  baseRuntimeInputs = [ python3 ];
  pluginSet = {
    inherit pi-optmem;
  };
  pluginFlag = "--plugin-dir";
  pluginPath = plugin: "${plugin}/share/cursor-plugins/${lib.getName plugin}";
  pluginRuntimeInputsAttr = "cursorRuntimeInputs";
}
