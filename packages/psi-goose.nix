# Cross-compiled custom Goose rewrite of psi (Goose -> C11 + Clang 21 Full LTO
# + 2-stage PGO via qemu-user + libghostty-vt + Lua 5.5 + lazy mbedTLS libcurl).
# Built for Yiming UZ801 Cortex-A53 (+crc+nocrypto) as the default `psi` binary
# on all UZ801 instances.
{
  buildPackages,
  cacert,
  callPackage,
  curl,
  glibc,
  gnumake,
  lib,
  llvmPackages_21,
  mbedtls,
  pkg-config,
  psiGooseSrc,
  stdenv,
  enablePgo ? true,
}:
let
  isCross = stdenv.buildPlatform != stdenv.hostPlatform;
  isAarch64 = stdenv.hostPlatform.isAarch64;

  psiWrapper = callPackage "${psiGooseSrc}/nix/with-plugins.nix" { };
  psiLock = builtins.fromJSON (builtins.readFile "${psiGooseSrc}/flake.lock");
  gooseNode = psiLock.nodes.goose-src.locked;
  gooseSrc = buildPackages.fetchFromGitHub {
    inherit (gooseNode) owner repo rev;
    hash = gooseNode.narHash;
  };
  goosePkg = buildPackages.callPackage "${psiGooseSrc}/nix/goose.nix" {
    goose-src = gooseSrc // {
      shortRev = builtins.substring 0 7 gooseNode.rev;
    };
  };

  mbedtlsLibOnly = mbedtls.overrideAttrs (old: {
    cmakeFlags = (old.cmakeFlags or [ ]) ++ [
      "-DENABLE_PROGRAMS=OFF"
      "-DENABLE_TESTING=OFF"
    ];
    postConfigure = "";
  });

  curlWithMbedtls =
    (curl.override {
      brotliSupport = false;
      http2Support = false;
      opensslSupport = false;
      idnSupport = false;
      http3Support = false;
      pslSupport = false;
      scpSupport = false;
      gssSupport = false;
      zstdSupport = false;
    }).overrideAttrs
      (old: {
        configureFlags = (lib.remove "--without-ssl" old.configureFlags) ++ [
          "--with-mbedtls=${lib.getDev mbedtlsLibOnly}"
          "--with-ca-bundle=${cacert}/etc/ssl/certs/ca-bundle.crt"
        ];
        propagatedBuildInputs = old.propagatedBuildInputs ++ [ mbedtlsLibOnly ];
        nativeCheckInputs = lib.filter (x: (lib.getName x) != "openssl") (old.nativeCheckInputs or [ ]);
        # Drop the wcurl shell script so curl.bin does not pull bash into the image.
        postInstall = (old.postInstall or "") + ''
          rm -f "''${!outputBin}/bin/wcurl"
        '';
      });

  ghosttyVtPkg =
    if !isCross && !isAarch64 then
      buildPackages.libghostty-vt
    else
      buildPackages.libghostty-vt.overrideAttrs (old: {
        pname = "libghostty-vt-uz801";
        dontFixup = isCross;
        dontStrip = true;
        zigBuildFlags = [
          "--system"
          "${old.deps}"
          "-Dlib-version-string=${old.version}"
          "-Doptimize=ReleaseFast"
          "-Dapp-runtime=none"
          "-Demit-lib-vt=true"
          "-Dsimd=true"
        ]
        ++ lib.optionals isCross [ "-Dtarget=aarch64-linux-gnu" ]
        ++ lib.optionals isAarch64 [ "-Dcpu=cortex_a53+crc-crypto" ];
      });

  targetCpuFlags = lib.optionalString isAarch64 "-mcpu=cortex-a53+crc+nocrypto -mtune=cortex-a53 -mfix-cortex-a53-835769";
  targetLdFlags =
    "-fuse-ld=lld"
    + lib.optionalString isAarch64 " -mcpu=cortex-a53+crc+nocrypto -Wl,--fix-cortex-a53-843419";

  libcurlBakedPath = "${lib.getLib curlWithMbedtls}/lib/libcurl.so.4";
  clangStdenv = llvmPackages_21.stdenv;

  pgoTrainLua = ''
    local ok_ver = psi.version()
    assert(type(ok_ver) == "string")
    local info = psi.runtime_info()
    assert(info["ghostty-vt"] == true)

    -- 1. JSON encode / decode / preserve / session index
    local obj = {
      type = "message",
      timestamp = "2026-12-09T12:00:00Z",
      id = "sess-pgo-0001",
      role = "assistant",
      content = {
        { type = "text", text = "Hello \"world\"\nLine 2\twith\\escapes and unicode: 界 🚀 क्ष" },
        { type = "tool_use", id = "call_1", name = "read", input = { path = "src/goose/main.goose", offset = 0, limit = 100 } },
      },
      usage = { input_tokens = 12345, output_tokens = 678, cache_read = 9000, cost = 0.0125 },
      flags = { true, false, psi.json_null },
    }
    local encoded = ""
    for i = 1, 250 do
      obj.usage.output_tokens = i
      encoded = psi.json_encode(obj)
      local dec = psi.json_decode(encoded)
      assert(dec.type == "message")
      local dec_p = psi.json_decode(encoded, true)
      assert(dec_p.timestamp == "2026-12-09T12:00:00Z")
      local ok, typ, ts = psi._json_session_index(encoded)
      assert(ok and typ == "message" and ts == "2026-12-09T12:00:00Z")
    end

    -- 2. TUI text width, strip ANSI, pad, byte index, wrap
    local samples = {
      "Plain ASCII line with enough words to exercise fast paths across several 16-byte chunks.",
      "\27[38;2;120;200;255m\27[4:3mColored curly-underlined\27[4:0m text with \27]8;;https://example.com\7hyperlink\27]8;;\7 and resets\27[0m.",
      "Mixed UTF-8: café résumé 日本語テスト 👩‍💻 🇺🇸 क्ष क्ष्ण \27[1;31mbold red\27[0m tail.",
    }
    for _ = 1, 150 do
      for _, s in ipairs(samples) do
        local w = psi.tui_text_visible_width(s)
        local stripped = psi.tui_text_strip_ansi(s)
        assert(#stripped > 0 and w > 0)
        local idx = psi.tui_text_byte_index_for_width(s, 24)
        assert(idx > 0)
        local padded = psi.tui_text_pad_line(s, 100)
        assert(#padded >= #s)
        local wrapped = psi.tui_text_wrap_ansi(s, 36)
        assert(#wrapped >= 1)
        local wrapped_p = psi.tui_text_wrap_ansi(s, 36, { preserve_whitespace = true })
        assert(#wrapped_p >= 1)
      end
    end

    -- 3. Markdown streaming
    local md = psi.markdown.new_stream()
    local md_chunk = "# Heading\n\nSome **bold** and `inline code` text.\n\n```lua\nlocal x = 42\nprint(x)\n```\n\n- item one\n- item two\n"
    for _ = 1, 60 do
      md:feed(md_chunk)
      md:flush()
    end

    -- 4. Session append / save / load / token estimate
    local tmp_dir = os.getenv("PSI_PGO_WORK")
    local sess_path = tmp_dir .. "/pgo-session.jsonl"
    psi.session_clear()
    for i = 1, 40 do
      psi.session.append_user("Question #" .. i .. " with some prompt content for token estimation.")
      psi.session.append_assistant("Answer #" .. i .. " with detailed explanation and code.")
    end
    assert(psi.session_token_estimate_from(1) > 0)
    assert(psi.session_keep_recent_by_tokens(200) > 0)
    assert(psi.session.save(sess_path))
    psi.session_clear()
    assert(psi.session.load(sess_path))
    assert(psi.session_message_count() >= 40)

    -- 5. read_file_slice + ls tool
    local big_path = tmp_dir .. "/big-lines.txt"
    local lines = {}
    for i = 1, 2000 do
      lines[i] = string.format("line %04d: the quick brown fox jumps over the lazy dog", i)
    end
    assert(psi.file_write(big_path, table.concat(lines, "\n") .. "\n"))
    for off = 0, 1800, 200 do
      local sl = psi.read_file_slice(big_path, off, 120, 65536)
      assert(sl and sl.total_lines == 2000)
    end

    -- 6. TUI chrome layout + fragmented SSE + Lua VM loop
    local tui_st = require("psi.tui_status")
    local tui_lay = require("psi.tui_layout")
    local status_arg = psi.json_encode({ width = 80, model = "claude-sonnet-4-5", provider = "anthropic", tokens = 12345, cost = 0.12, cwd = "/tmp" })
    local input_arg = psi.json_encode({ width = 80, height = 24, text = "PGO training prompt text for input layout.", cursor = 16 })
    for _ = 1, 80 do
      local s = tui_st.status_bar(status_arg)
      local g = tui_lay.geometry(80, 24)
      local l = tui_lay.input_layout(input_arg)
      assert(s and g and l)
    end
    local sp = require("psi.stream_parser")
    local sse_p = sp.sse_parser()
    local sse_seen = 0
    for _ = 1, 20 do
      sp.push_sse(sse_p, "event: delta\ndata: {\"text\":\"hello\"}\n\n", {
        multi_data = true,
        on_event = function(_, d) if psi.json_decode(d) then sse_seen = sse_seen + 1 end end,
      })
    end
    assert(sse_seen == 20)
    local vm_acc = 0
    for i = 1, 150000 do
      vm_acc = vm_acc + (i * 3) % 97
    end
    assert(vm_acc > 0)
    local ls_res = psi.tool_call("ls", { path = tmp_dir })
    assert(type(ls_res) == "table")
    return "pgo-train-ok"
  '';

  unwrapped = clangStdenv.mkDerivation {
    pname = "psi";
    version = "0.4.0";
    src = psiGooseSrc;

    nativeBuildInputs = [
      gnumake
      pkg-config
      goosePkg
      buildPackages.lua5_5
      buildPackages.llvmPackages_21.llvm
      buildPackages.llvmPackages_21.lld
    ]
    ++ lib.optionals (enablePgo && isCross) [
      buildPackages.qemu-user
    ];

    depsBuildBuild = [
      buildPackages.stdenv.cc
    ];

    buildInputs = [
      curlWithMbedtls
    ];

    enableParallelBuilding = true;
    strictDeps = true;
    stripAllList = [ "bin" ];

    buildPhase = ''
      runHook preBuild

      lua_src_tar="${buildPackages.lua5_5.src}"
      cc_bin="${clangStdenv.cc}/bin/${clangStdenv.cc.targetPrefix}clang"
      ar_bin="${buildPackages.llvmPackages_21.llvm}/bin/llvm-ar"
      ranlib_bin="${buildPackages.llvmPackages_21.llvm}/bin/llvm-ranlib"

      ghostty_inc="${lib.getDev ghosttyVtPkg}/include"
      if [ ! -d "$ghostty_inc" ]; then
        ghostty_inc="${ghosttyVtPkg}/include"
      fi
      ghostty_lib="${lib.getDev ghosttyVtPkg}/lib/libghostty-vt.a"
      if [ ! -f "$ghostty_lib" ]; then
        ghostty_lib="${ghosttyVtPkg}/lib/libghostty-vt.a"
      fi

      build_lua_lto() {
        local out_dir="$1"
        local extra_cflags="$2"
        rm -rf "$out_dir"
        mkdir -p "$out_dir"
        tar -xzf "$lua_src_tar" -C "$out_dir" --strip-components=1
        substituteInPlace "$out_dir/src/luaconf.h" \
          --replace-fail '#define LUA_ROOT	"/usr/local/"' \
                         '#define LUA_ROOT	"./"'
        make -C "$out_dir/src" -j"$NIX_BUILD_CORES" liblua.a \
          CC="$cc_bin -std=gnu99" \
          AR="$ar_bin rcu" \
          RANLIB="$ranlib_bin" \
          SYSCFLAGS="-DLUA_USE_LINUX -DMINSTRTABSIZE=4096 -fPIC" \
          MYCFLAGS="-O3 -flto=full ${targetCpuFlags} $extra_cflags"
      }

      common_make_flags=(
        "CC=$cc_bin"
        "HOST_CC=${buildPackages.stdenv.cc}/bin/cc"
        "GOOSE=${goosePkg}/bin/goose"
        "LUAC=${buildPackages.lua5_5}/bin/luac"
        "LTO=1"
        "PKG_CONFIG=${clangStdenv.cc.targetPrefix}pkg-config"
        "LUA_BOOT_FILE="
        "CA_BUNDLE_FILE=${cacert}/etc/ssl/certs/ca-bundle.crt"
        "LIBCURL_PATH=${libcurlBakedPath}"
        "PSI_CFLAGS_CURL=-I${lib.getDev curlWithMbedtls}/include"
        "PSI_LIBS_CURL="
        "PSI_CFLAGS_GHOSTTY_VT=-I$ghostty_inc"
        "PSI_LIBS_GHOSTTY_VT=$ghostty_lib"
        "GIT_COMMIT=${psiGooseSrc.shortRev or "unknown"}"
      )

      ${
        if enablePgo then
          ''
            echo "=== PGO Stage 1: instrumented Clang 21 Full LTO build (Goose + Lua 5.5) ==="
            pgo_dir="$TMPDIR/pgo"
            mkdir -p "$pgo_dir/work" "$pgo_dir/home" "$pgo_dir/config" "$pgo_dir/state" "$pgo_dir/cache"

            build_lua_lto "$TMPDIR/lua-pgo1" "-fprofile-instr-generate"

            make -j"$NIX_BUILD_CORES" \
              "''${common_make_flags[@]}" \
              BUILD_DIR=build-pgo1 \
              "PSI_CFLAGS_LUA=-I$TMPDIR/lua-pgo1/src" \
              "PSI_LIBS_LUA=$TMPDIR/lua-pgo1/src/liblua.a" \
              "CFLAGS=-O3 -fprofile-instr-generate ${targetCpuFlags}" \
              "LDFLAGS=-fprofile-instr-generate ${targetLdFlags}"

            echo "=== PGO Training: offline deterministic workload ==="
            cat > "$pgo_dir/train.lua" <<'EOF_PGO_TRAIN'
            ${pgoTrainLua}
            EOF_PGO_TRAIN

            run_train() {
              ${
                if isCross then
                  ''"${buildPackages.qemu-user}/bin/qemu-aarch64" "${glibc}/lib/ld-linux-aarch64.so.1" --library-path "${glibc}/lib" ./build-pgo1/psi "$@"''
                else
                  ''./build-pgo1/psi "$@"''
              }
            }

            (
              export LLVM_PROFILE_FILE="$pgo_dir/psi-%p.profraw"
              export HOME="$pgo_dir/home"
              export XDG_CONFIG_HOME="$pgo_dir/config"
              export XDG_STATE_HOME="$pgo_dir/state"
              export XDG_CACHE_HOME="$pgo_dir/cache"
              export PSI_PGO_WORK="$pgo_dir/work"
              export TERM="xterm-256color"

              for _ in 1 2 3 4 5; do
                run_train --version >/dev/null
              done
              for _ in 1 2 3 4 5 6 7 8 9 10; do
                run_train --no-extensions --no-prompt-templates --no-context-files --no-trust \
                  --eval 'return 1' >/dev/null
              done
              train_out="$(run_train --no-extensions --no-prompt-templates --no-context-files --no-trust \
                --eval "return dofile('$pgo_dir/train.lua')")"
              test "$train_out" = "pgo-train-ok"
            )

            profraw_count=$(ls -1 "$pgo_dir"/*.profraw 2>/dev/null | wc -l)
            echo "PGO training emitted $profraw_count profraw file(s)"
            test "$profraw_count" -gt 0
            llvm-profdata merge -o "$pgo_dir/psi.profdata" "$pgo_dir"/*.profraw
            test -s "$pgo_dir/psi.profdata"

            echo "=== PGO Stage 2: profile-guided Clang 21 Full LTO build (Goose + Lua 5.5) ==="
            pgo_use_flags="-fprofile-instr-use=$pgo_dir/psi.profdata -Wno-profile-instr-unprofiled -Wno-profile-instr-out-of-date"
            build_lua_lto "$TMPDIR/lua-final" "$pgo_use_flags"

            make -j"$NIX_BUILD_CORES" \
              "''${common_make_flags[@]}" \
              BUILD_DIR=build \
              "PSI_CFLAGS_LUA=-I$TMPDIR/lua-final/src" \
              "PSI_LIBS_LUA=$TMPDIR/lua-final/src/liblua.a" \
              "CFLAGS=-O3 $pgo_use_flags ${targetCpuFlags}" \
              "LDFLAGS=${targetLdFlags}"
          ''
        else
          ''
            echo "=== Clang 21 Full LTO build (Goose + Lua 5.5) ==="
            build_lua_lto "$TMPDIR/lua-final" ""

            make -j"$NIX_BUILD_CORES" \
              "''${common_make_flags[@]}" \
              BUILD_DIR=build \
              "PSI_CFLAGS_LUA=-I$TMPDIR/lua-final/src" \
              "PSI_LIBS_LUA=$TMPDIR/lua-final/src/liblua.a" \
              "CFLAGS=-O3 ${targetCpuFlags}" \
              "LDFLAGS=${targetLdFlags}"
          ''
      }

      runHook postBuild
    '';

    installPhase = ''
      runHook preInstall
      install -Dm755 build/psi "$out/bin/psi"
      install -Dm644 lua/boot.lua "$out/share/psi/boot.lua"
      mkdir -p "$out/share/psi/psi"
      cp -r lua/psi/. "$out/share/psi/psi/"
      install -Dm644 psi.1 "$out/share/man/man1/psi.1"
      runHook postInstall
    '';

    passthru = {
      curl = curlWithMbedtls;
    };

    meta = {
      description = "Custom Goose rewrite of psi coding agent (Clang 21 Full LTO + PGO + libghostty-vt + Lua 5.5)";
      homepage = "https://github.com/johnrichardrinehart/psi";
      license = lib.licenses.mit;
      mainProgram = "psi";
    };
  };
in
psiWrapper.addWithPlugins unwrapped
