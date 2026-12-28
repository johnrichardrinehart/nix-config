# Shared builder for floating llm-agents.nix CLI wrappers with `withPlugins`.
{
  lib,
  nix,
  writeShellApplication,
  writeText ? null,
}:
{
  name,
  flakeAttr ? name,
  description,
  baseRuntimeInputs ? [ ],
  runtimeEnv ? { },
  patches ? [ ],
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

  # Evaluates the current llm-agents.nix package at start-up and applies each
  # patch only when it applies cleanly, so a newer release that already ships
  # or conflicts with a patch still starts instead of failing in patchPhase.
  pkgExpr =
    assert writeText != null;
    writeText "${name}-llm-agent.nix" ''
      let
        pkg = (builtins.getFlake "github:numtide/llm-agents.nix").packages.''${builtins.currentSystem}.${flakeAttr};
        patches = [
          ${lib.concatMapStringsSep "\n          " (
            p:
            ''{ name = ${
              builtins.toJSON (p.name or (baseNameOf (toString p)))
            }; path = builtins.storePath "${p}"; }''
          ) patches}
        ];
      in
      pkg.overrideAttrs (old: {
        prePatch =
          (old.prePatch or "")
          + builtins.concatStringsSep "\n" (
            map (p: '''
              if patch -p1 --batch --forward --dry-run --silent < ''${p.path}; then
                patch -p1 --batch --forward < ''${p.path}
              else
                echo "warning: patch ''${p.name} does not apply to ${name} $version; skipping" >&2
              fi
            ''') patches
          );
      })
    '';

  runTarget =
    if patches == [ ] then
      "github:numtide/llm-agents.nix#${flakeAttr}"
    else
      ''--impure --file ${pkgExpr} ""'';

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
        exec nix --tarball-ttl 86400 run ${runTarget} --${escapedPluginArgs} "$@"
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
          inherit patches plugins runtimeInputs;
          pluginRuntimeInputs = pluginRuntimeInputs plugins;
          withPlugins = select: makeWrapper (lib.unique (plugins ++ select pluginSet));
        };
      });
in
makeWrapper [ ]
