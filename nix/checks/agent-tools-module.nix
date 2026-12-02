{
  inputs,
  lib,
  pkgs,
}:
let
  evaluate =
    agentTools:
    lib.nixosSystem {
      specialArgs = { inherit inputs; };
      modules = [
        (import ../../nixos-modules { inherit inputs lib; })
        {
          nixpkgs.hostPlatform = "x86_64-linux";
          nixpkgs.overlays = [ (import ../../overlays inputs).default ];
          system.stateVersion = "24.05";
          dev.johnrinehart.agentTools = agentTools;
        }
      ];
    };
  profile = (evaluate { enable = true; }).config;
  piOnly = (evaluate { pi.enable = true; }).config;
  ompOnly = (evaluate { omp.enable = true; }).config;
  cursorAgentOnly = (evaluate { cursorAgent.enable = true; }).config;
  psiOnly = (evaluate { psi.enable = true; }).config;
  primeAgentOnly = (evaluate { primeAgent.enable = true; }).config;
  codexOnly = (evaluate { codexCli.enable = true; }).config;
  claudeOnly = (evaluate { claudeCodeCli.enable = true; }).config;
  agyOnly = (evaluate { agy.enable = true; }).config;
  omxProfile = (evaluate { "oh-my-codex".enable = true; }).config;
  invalidOmxProfile =
    (evaluate {
      "oh-my-codex".enable = true;
      codexCli.enable = false;
    }).config;
  dedicatedUsers =
    (evaluate {
      pi = {
        enable = true;
        createWheelUser = true;
      };
      primeAgent = {
        enable = true;
        createWheelUser = true;
      };
      codexCli = {
        enable = true;
        createWheelUser = true;
      };
      claudeCodeCli = {
        enable = true;
        createWheelUser = true;
      };
    }).config;
  packageNames = config: map lib.getName config.environment.systemPackages;
  findOmpPackage =
    config:
    lib.findFirst (package: lib.getName package == "omp") null config.environment.systemPackages;
  findCursorAgentPackage =
    config:
    lib.findFirst (
      package: lib.getName package == "cursor-agent"
    ) null config.environment.systemPackages;
  findPsiPackage =
    config:
    lib.findFirst (
      package: lib.getName package == "psi-with-plugins"
    ) null config.environment.systemPackages;
  failedAssertions = config: builtins.filter (entry: !entry.assertion) config.assertions;
  hasWheelUser =
    name: config:
    config.users.users.${name}.isNormalUser
    && builtins.elem "wheel" config.users.users.${name}.extraGroups;
in
assert builtins.all (name: builtins.elem name (packageNames profile)) [
  "pi"
  "omp"
  "cursor-agent"
  "psi-with-plugins"
  "prime-agent"
  "codex-cli-nix"
  "claude-code-nix"
  "agy"
];
assert profile.environment.sessionVariables.AGY_CLI_FORCE_FILE_TOKEN_STORAGE == "true";
assert profile.home-manager.users.john.home.activation ? ompConfig;
assert lib.hasInfix "runtime-config.yml"
  profile.home-manager.users.john.home.activation.ompConfig.data;
assert lib.hasInfix "keybindings.yml"
  profile.home-manager.users.john.home.activation.ompConfig.data;
assert lib.hasInfix "mcp.json" profile.home-manager.users.john.home.activation.ompConfig.data;
assert lib.hasInfix "context-mode" profile.home-manager.users.john.home.activation.ompConfig.data;
assert
  profile.home-manager.users.john.home.sessionVariables.PI_CONFIG_FILES
  == "/home/john/.omp/agent/runtime-config.yml";
assert
  profile.home-manager.users.john.programs.kitty.keybindings."ctrl+shift+backspace"
  == "send_text all \\x1b[127;6u";
assert lib.hasInfix (builtins.unsafeDiscardStringContext ''
  [omp]
  command = "${lib.getExe (findOmpPackage profile)}"
'') profile.home-manager.users.john.home.file.".agent-deck/config.toml".text;
assert !(profile.users.users ? pi);
assert !(builtins.hasAttr "prime-agent" profile.users.users);
assert !(profile.users.users ? codex);
assert !(profile.users.users ? claude);
assert builtins.elem "pi" (packageNames piOnly);
assert !(builtins.elem "prime-agent" (packageNames piOnly));
assert !(builtins.elem "codex-cli-nix" (packageNames piOnly));
assert !(builtins.elem "claude-code-nix" (packageNames piOnly));
assert !(builtins.elem "agy" (packageNames piOnly));
assert !(piOnly.environment.sessionVariables ? AGY_CLI_FORCE_FILE_TOKEN_STORAGE);
assert !(piOnly.home-manager.users.john.home.file ? ".gemini/config/plugins/sleep-inhibit");
assert builtins.elem "omp" (packageNames ompOnly);
assert builtins.elem "python3" (map lib.getName (findOmpPackage ompOnly).runtimeInputs);
assert builtins.elem "context-mode" (map lib.getName (findOmpPackage ompOnly).plugins);
assert builtins.elem "pi-optmem" (map lib.getName (findOmpPackage ompOnly).plugins);
assert
  map lib.getName (findOmpPackage ompOnly).pluginRuntimeInputs == [
    "bun"
    "cargo"
    "rustc"
  ];
assert builtins.elem "context-mode" ompOnly.dev.johnrinehart.nix.allowedUnfreePackages;
assert !(builtins.elem "pi" (packageNames ompOnly));
assert !(builtins.elem "cursor-agent" (packageNames ompOnly));
assert !(builtins.elem "psi-with-plugins" (packageNames ompOnly));
assert !(builtins.elem "prime-agent" (packageNames ompOnly));
assert !(builtins.elem "codex-cli-nix" (packageNames ompOnly));
assert !(builtins.elem "claude-code-nix" (packageNames ompOnly));
assert builtins.elem "cursor-agent" (packageNames cursorAgentOnly);
assert builtins.elem "python3" (
  map lib.getName (findCursorAgentPackage cursorAgentOnly).runtimeInputs
);
assert builtins.elem "pi-optmem" (map lib.getName (findCursorAgentPackage cursorAgentOnly).plugins);
assert !(builtins.elem "pi" (packageNames cursorAgentOnly));
assert !(builtins.elem "omp" (packageNames cursorAgentOnly));
assert !(builtins.elem "psi-with-plugins" (packageNames cursorAgentOnly));
assert !(builtins.elem "prime-agent" (packageNames cursorAgentOnly));
assert !(builtins.elem "codex-cli-nix" (packageNames cursorAgentOnly));
assert !(builtins.elem "claude-code-nix" (packageNames cursorAgentOnly));
assert !(builtins.elem "agy" (packageNames cursorAgentOnly));
assert builtins.elem "psi-with-plugins" (packageNames psiOnly);
assert builtins.elem "psi-plugin-claude-pro-max" (map lib.getName (findPsiPackage psiOnly).plugins);
assert !(builtins.elem "pi" (packageNames psiOnly));
assert !(builtins.elem "omp" (packageNames psiOnly));
assert !(builtins.elem "agy" (packageNames psiOnly));
assert builtins.elem "prime-agent" (packageNames primeAgentOnly);
assert !(builtins.elem "pi" (packageNames primeAgentOnly));
assert !(builtins.elem "codex-cli-nix" (packageNames primeAgentOnly));
assert !(builtins.elem "claude-code-nix" (packageNames primeAgentOnly));
assert builtins.elem "codex-cli-nix" (packageNames codexOnly);
assert !(builtins.elem "pi" (packageNames codexOnly));
assert !(builtins.elem "prime-agent" (packageNames codexOnly));
assert !(builtins.elem "claude-code-nix" (packageNames codexOnly));
assert codexOnly.environment.etc ? "codex/config.toml";
assert builtins.elem "claude-code-nix" (packageNames claudeOnly);
assert !(builtins.elem "pi" (packageNames claudeOnly));
assert !(builtins.elem "prime-agent" (packageNames claudeOnly));
assert !(builtins.elem "codex-cli-nix" (packageNames claudeOnly));
assert !(builtins.elem "agy" (packageNames claudeOnly));
assert !(claudeOnly.environment.sessionVariables ? AGY_CLI_FORCE_FILE_TOKEN_STORAGE);
assert builtins.elem "agy" (packageNames agyOnly);
assert !(builtins.elem "pi" (packageNames agyOnly));
assert !(builtins.elem "omp" (packageNames agyOnly));
assert !(builtins.elem "prime-agent" (packageNames agyOnly));
assert !(builtins.elem "codex-cli-nix" (packageNames agyOnly));
assert !(builtins.elem "claude-code-nix" (packageNames agyOnly));
assert agyOnly.environment.sessionVariables.AGY_CLI_FORCE_FILE_TOKEN_STORAGE == "true";
assert agyOnly.environment.variables.AGY_CLI_FORCE_FILE_TOKEN_STORAGE == "true";
assert lib.hasInfix "AGY_CLI_FORCE_FILE_TOKEN_STORAGE"
  agyOnly.environment.etc."pam/environment".text;
assert agyOnly.home-manager.users.john.home.file ? ".gemini/config/plugins/sleep-inhibit";
assert
  lib.getName agyOnly.home-manager.users.john.home.file.".gemini/config/plugins/sleep-inhibit".source
  == "agy-sleep-inhibit";
assert builtins.elem "codex-cli-nix" (packageNames omxProfile);
assert builtins.elem "oh-my-codex" (packageNames omxProfile);
assert omxProfile.environment.etc ? "codex/config.toml";
assert omxProfile.environment.etc ? "codex/hooks.json";
assert builtins.any (
  entry:
  entry.message
  == "dev.johnrinehart.agentTools.oh-my-codex.enable requires dev.johnrinehart.agentTools.codexCli.enable"
) (failedAssertions invalidOmxProfile);
assert !(invalidOmxProfile.environment.etc ? "codex/config.toml");
assert !(invalidOmxProfile.environment.etc ? "codex/hooks.json");
assert hasWheelUser "pi" dedicatedUsers;
assert hasWheelUser "prime-agent" dedicatedUsers;
assert hasWheelUser "codex" dedicatedUsers;
assert hasWheelUser "claude" dedicatedUsers;
pkgs.runCommand "agent-tools-module-evaluation" { } ''
  touch $out
''
