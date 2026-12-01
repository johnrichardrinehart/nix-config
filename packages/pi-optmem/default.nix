{
  fetchurl,
  lib,
  python3,
  stdenvNoCC,
}:
# OptMem: permanent, append-only agent memory. The npm package has no
# dependencies; its extension imports the pi API, which OMP provides. This
# package also ships a Cursor Agent plugin adapter reusing the same `memo`
# storage engine and `~/.optmem/memory` store.
stdenvNoCC.mkDerivation (finalAttrs: {
  pname = "pi-optmem";
  version = "1.0.0";

  src = fetchurl {
    url = "https://registry.npmjs.org/pi-optmem/-/pi-optmem-${finalAttrs.version}.tgz";
    hash = "sha512-xfMAaqIUUHOt3qr+EMechZ/kdK7NNoSW9qCeE2wNvP2gAaeiivMEK8hqmiFp26bcFj8Ult7BNo1PT56rEAeVkw==";
  };

  # The fixup phase points the shebangs of `memo` and the Cursor adapter at
  # this Python.
  buildInputs = [ python3 ];

  dontBuild = true;

  # OMP loads lib/node_modules/pi-optmem as an extension through the "pi"
  # field of package.json. Cursor Agent loads share/cursor-plugins/pi-optmem
  # via --plugin-dir; Cursor refuses symlinks inside plugin directories, so
  # every file under share/cursor-plugins/pi-optmem is a regular file. The
  # store lives in ~/.optmem/memory, or in $MEMORY_DIR when it is set.
  installPhase =
    let
      pluginManifest = builtins.toJSON {
        name = finalAttrs.pname;
        inherit (finalAttrs) version;
        description = "Permanent, append-only agent memory (OptMem)";
      };
      mcpConfig = builtins.toJSON {
        mcpServers.optmem = {
          command = "\${CURSOR_PLUGIN_ROOT}/bin/optmem-cursor";
          args = [ "mcp" ];
          env.MEMORY_DIR = "\${MEMORY_DIR:-}";
        };
      };
      hooksConfig = builtins.toJSON {
        version = 1;
        hooks.sessionStart = [
          {
            command = "\${CURSOR_PLUGIN_ROOT}/bin/optmem-cursor session-start";
          }
        ];
      };
    in
    ''
      runHook preInstall

      pkgRoot="$out/lib/node_modules/pi-optmem"
      mkdir -p "$pkgRoot" "$out/bin"
      cp -r . "$pkgRoot"
      ln -s "$pkgRoot/memo" "$out/bin/memo"

      cursorPlugin="$out/share/cursor-plugins/pi-optmem"
      mkdir -p "$cursorPlugin/.cursor-plugin" "$cursorPlugin/bin" "$cursorPlugin/hooks"
      install -m 0755 ${./cursor_optmem.py} "$cursorPlugin/bin/optmem-cursor"
      printf '%s\n' ${lib.escapeShellArg pluginManifest} > "$cursorPlugin/.cursor-plugin/plugin.json"
      printf '%s\n' ${lib.escapeShellArg mcpConfig} > "$cursorPlugin/.mcp.json"
      printf '%s\n' ${lib.escapeShellArg hooksConfig} > "$cursorPlugin/hooks/hooks.json"

      runHook postInstall
    '';

  doInstallCheck = true;
  installCheckPhase = ''
        runHook preInstallCheck

        MEMORY_DIR="$TMPDIR/optmem-check" "$out/bin/memo" init
        MEMORY_DIR="$TMPDIR/optmem-check" "$out/bin/memo" note "install check"
        MEMORY_DIR="$TMPDIR/optmem-check" "$out/bin/memo" recall "install check" | grep -q "install check"

        cursorPlugin="$out/share/cursor-plugins/pi-optmem"
        test -z "$(find "$cursorPlugin" -type l)"

        MEMORY_DIR="$TMPDIR/cursor-check" "$cursorPlugin/bin/optmem-cursor" session-start < /dev/null \
          | ${lib.getExe python3} -c '
    import json, sys
    payload = json.load(sys.stdin)
    assert payload["continue"] is True
    ctx = payload["additional_context"]
    assert "## OptMem" in ctx
    assert "You are awake." in ctx
    '

        MEMORY_DIR="$TMPDIR/cursor-check" ${lib.getExe python3} - "$cursorPlugin/bin/optmem-cursor" <<'PY'
    import json, subprocess, sys

    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "optmem", "arguments": {"action": "note", "text": "cursor mcp check"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "optmem", "arguments": {"action": "recall", "query": "cursor mcp check"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "optmem", "arguments": {"action": "wake", "snapshot": 0}}},
    ]
    proc = subprocess.run(
        [sys.argv[1], "mcp"],
        input="\n".join(json.dumps(r) for r in requests) + "\n",
        capture_output=True,
        text=True,
        check=True,
    )
    responses = {msg["id"]: msg for msg in map(json.loads, proc.stdout.splitlines())}
    assert responses[1]["result"]["serverInfo"]["name"] == "optmem"
    assert [t["name"] for t in responses[2]["result"]["tools"]] == ["optmem"]
    assert responses[3]["result"]["isError"] is False
    assert responses[4]["result"]["isError"] is False
    assert "cursor mcp check" in responses[4]["result"]["content"][0]["text"]
    assert responses[5]["result"]["isError"] is True
    PY

        runHook postInstallCheck
  '';

  meta = {
    description = "Permanent, append-only memory for pi, OMP, and Cursor Agent";
    homepage = "https://github.com/pi-pod/pi-optmem";
    # Upstream publishes no license.
    mainProgram = "memo";
    platforms = lib.platforms.linux ++ lib.platforms.darwin;
  };
})
