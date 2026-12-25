# Shared builder for floating llm-agents.nix CLI wrappers with `withPlugins`.
{
  lib,
  nix,
  writeShellApplication,
}:
{
  name,
  flakeAttr ? name,
  description,
  baseRuntimeInputs ? [ ],
  runtimeEnv ? { },
  pluginSet ? { },
  pluginFlag,
  pluginPath,
  pluginRuntimeInputsAttr ? null,
}:
let
  pluginRuntimeInputs =
    plugins:
    if pluginRuntimeInputsAttr == null then
      [ ]
    else
      lib.unique (lib.concatMap (plugin: plugin.${pluginRuntimeInputsAttr} or [ ]) plugins);

  makeWrapper =
    plugins:
    let
      runtimeInputs = [ nix ] ++ baseRuntimeInputs ++ pluginRuntimeInputs plugins ++ plugins;
      pluginArgs = lib.concatMap (plugin: [
        pluginFlag
        (pluginPath plugin)
      ]) plugins;
      escapedPluginArgs = lib.optionalString (pluginArgs != [ ]) " ${lib.escapeShellArgs pluginArgs}";
    in
    (writeShellApplication {
      inherit name runtimeEnv runtimeInputs;
      # Runs the current llm-agents.nix package, resolved at start-up.
      text = ''
        exec nix --tarball-ttl 86400 run github:numtide/llm-agents.nix#${flakeAttr} --${escapedPluginArgs} "$@"
      '';

      meta = {
        inherit description;
        license = lib.licenses.mit;
        mainProgram = name;
        maintainers = [ ];
        platforms = lib.platforms.linux ++ lib.platforms.darwin;
      };
    }).overrideAttrs
      (old: {
        passthru = (old.passthru or { }) // {
          inherit plugins runtimeInputs;
          pluginRuntimeInputs = pluginRuntimeInputs plugins;
          withPlugins = select: makeWrapper (lib.unique (plugins ++ select pluginSet));
        };
      });
in
makeWrapper [ ]
