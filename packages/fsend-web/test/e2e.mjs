import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import vm from "node:vm";

const fsendBin = process.env.FSEND_BIN;
const wasmPath = process.env.FSEND_WASM;
const quircWasmPath = process.env.QUIRC_WASM;
const wasmExecPath = process.env.WASM_EXEC_JS;
const vfsPath = process.env.VFS_JS;

assert.ok(fsendBin && fs.existsSync(fsendBin), `Missing FSEND_BIN: ${fsendBin}`);
assert.ok(wasmPath && fs.existsSync(wasmPath), `Missing FSEND_WASM: ${wasmPath}`);
assert.ok(quircWasmPath && fs.existsSync(quircWasmPath), `Missing QUIRC_WASM: ${quircWasmPath}`);
assert.ok(wasmExecPath && fs.existsSync(wasmExecPath), `Missing WASM_EXEC_JS: ${wasmExecPath}`);
assert.ok(vfsPath && fs.existsSync(vfsPath), `Missing VFS_JS: ${vfsPath}`);

function getFreePorts() {
  return new Promise((resolve, reject) => {
    const srv = net.createServer();
    srv.listen(0, "127.0.0.1", () => {
      const tcpPort = srv.address().port;
      srv.close((err) => {
        if (err) reject(err);
        else resolve(tcpPort);
      });
    });
    srv.on("error", reject);
  });
}

function sha256(buf) {
  return crypto.createHash("sha256").update(buf).digest("hex");
}

function waitForHealth(baseURL, timeoutMs = 10000) {
  const deadline = Date.now() + timeoutMs;
  return new Promise((resolve, reject) => {
    const tick = async () => {
      try {
        const res = await fetch(`${baseURL}/health`);
        if (res.ok) {
          resolve();
          return;
        }
      } catch (_e) {}
      if (Date.now() > deadline) {
        reject(new Error(`Timed out waiting for ${baseURL}/health`));
        return;
      }
      setTimeout(tick, 100);
    };
    tick();
  });
}

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), "fsend-web-e2e-"));
const serverPw = "test-server-secret-" + crypto.randomBytes(16).toString("hex");
const pwFile = path.join(tmpRoot, "server-password");
fs.writeFileSync(pwFile, serverPw + "\n", { mode: 0o600 });

const httpPort = await getFreePorts();
const udpPort = await getFreePorts();
const baseURL = `http://127.0.0.1:${httpPort}`;

const serverProc = spawn(fsendBin, ["server"], {
  env: {
    PATH: process.env.PATH || "/usr/bin:/bin",
    HOME: path.join(tmpRoot, "srv-home"),
    XDG_CONFIG_HOME: path.join(tmpRoot, "srv-cfg"),
    XDG_CACHE_HOME: path.join(tmpRoot, "srv-cache"),
    FSEND_SERVER_ADDR: `127.0.0.1:${httpPort}`,
    FSEND_RELAY_ADDR: `127.0.0.1:${udpPort}`,
    FSEND_SERVER_PASSWORD_FILE: pwFile,
  },
  stdio: ["ignore", "pipe", "pipe"],
});

let serverLogs = "";
serverProc.stdout.on("data", (d) => {
  serverLogs += d.toString();
});
serverProc.stderr.on("data", (d) => {
  serverLogs += d.toString();
});

try {
  await waitForHealth(baseURL);

  // Replace Node's globalThis.process with our browser-like VFS shim BEFORE loading wasm_exec.js
  // so Go's net/http uses WHATWG fetch() and Go's syscall/fs_js.go uses our POSIX VFS.
  vm.runInThisContext(fs.readFileSync(vfsPath, "utf8"), { filename: vfsPath });
  const vfs = globalThis.__createFsendVFS();
  Object.defineProperty(globalThis, "fs", { value: vfs.fs, configurable: true, writable: true });
  Object.defineProperty(globalThis, "process", {
    value: vfs.process,
    configurable: true,
    writable: true,
  });
  Object.defineProperty(globalThis, "path", {
    value: vfs.path,
    configurable: true,
    writable: true,
  });

  vm.runInThisContext(fs.readFileSync(wasmExecPath, "utf8"), { filename: wasmExecPath });

  const go = new globalThis.Go();
  go.env = {
    HOME: "/home/web",
    XDG_CONFIG_HOME: "/home/web/config",
    XDG_CACHE_HOME: "/home/web/cache",
    TMPDIR: "/tmp",
  };
  const wasmBytes = fs.readFileSync(wasmPath);
  const { instance } = await WebAssembly.instantiate(wasmBytes, go.importObject);
  go.run(instance);

  for (let i = 0; i < 100 && !globalThis.__fsendWasm; i++) {
    await new Promise((r) => setTimeout(r, 10));
  }
  const api = globalThis.__fsendWasm;
  assert.ok(api, "__fsendWasm failed to initialize");

  console.log("[1/5] Verifying server password gate (checkAuth)...");
  await assert.rejects(
    new Promise((resolve, reject) => {
      api.checkAuth(
        JSON.stringify({ baseURL, serverPassword: "wrong-password-123456" }),
        resolve,
        (e) => reject(new Error(e))
      );
    }),
    /Invalid server password/
  );

  const authOk = JSON.parse(
    await new Promise((resolve, reject) => {
      api.checkAuth(
        JSON.stringify({ baseURL, serverPassword: serverPw }),
        resolve,
        (e) => reject(new Error(e))
      );
    })
  );
  assert.equal(authOk.authenticated, true);
  assert.equal(authOk.passwordRequired, true);

  console.log("[2/5] Verifying Browser WASM Send File -> fsend CLI Receive...");
  const payloadBytes = crypto.randomBytes(384 * 1024 + 137);
  const expectedHash = sha256(payloadBytes);
  const browserBlob = new Blob([payloadBytes], { type: "application/octet-stream" });
  const mountedPaths = vfs.mountSendFiles([{ file: browserBlob, name: "quantum-report.bin" }]);

  let cliRecvDone = null;
  const recvOutDir = path.join(tmpRoot, "cli-recv");
  fs.mkdirSync(recvOutDir, { recursive: true });

  let capturedQrSvg = "";
  let capturedShareUrl = "";

  await new Promise((resolve, reject) => {
    api.startSend(
      101,
      JSON.stringify({
        baseURL,
        serverPassword: serverPw,
        paths: mountedPaths,
        deviceName: "Web Test Sender",
      }),
      (evJSON) => {
        const ev = JSON.parse(evJSON);
        if (ev.type === "code") {
          assert.ok(ev.qrSvg.startsWith('<svg class="qr-svg"'), "Expected QR SVG with qr-svg class");
          assert.ok(ev.qrSvg.includes('stroke="none"'), "Expected stroke=none on QR SVG paths");
          assert.ok(ev.qrSvg.includes("M3 3h7v1h-7z"), "Expected top-left 7-module QR finder pattern");
          assert.equal(ev.shareUrl, `${baseURL}/#${ev.code}`);
          capturedQrSvg = ev.qrSvg;
          capturedShareUrl = ev.shareUrl;
          // Also verify CLI accepts the full https/http web share URL!
          const cli = spawn(
            fsendBin,
            ["--yes", "--mode=relay", "--out", recvOutDir, ev.shareUrl],
            {
              env: {
                ... { PATH: "/usr/bin:/bin" },
                HOME: path.join(tmpRoot, "cli1-home"),
                XDG_CONFIG_HOME: path.join(tmpRoot, "cli1-cfg"),
                XDG_CACHE_HOME: path.join(tmpRoot, "cli1-cache"),
                FSEND_SERVER: `127.0.0.1:${httpPort}`,
                FSEND_SERVER_PASSWORD_FILE: pwFile,
              },
              stdio: ["ignore", "pipe", "pipe"],
            }
          );
          let cliErr = "";
          cli.stderr.on("data", (d) => {
            cliErr += d.toString();
          });
          cliRecvDone = new Promise((resCli, rejCli) => {
            cli.on("exit", (code) => {
              if (code === 0) resCli();
              else rejCli(new Error(`fsend CLI recv exited ${code}: ${cliErr}`));
            });
          });
        }
      },
      resolve,
      (e) => reject(new Error(e))
    );
  });
  await cliRecvDone;
  const cliReceivedBytes = fs.readFileSync(path.join(recvOutDir, "quantum-report.bin"));
  assert.equal(sha256(cliReceivedBytes), expectedHash, "SHA-256 mismatch on WASM->CLI file");

  console.log("[3/5] Verifying Browser WASM Send Text -> fsend CLI Receive...");
  const secretMessage = "Hello from fsend-web post-quantum browser engine!";
  let cliTextOut = "";
  let cliTextDone = null;
  await new Promise((resolve, reject) => {
    api.startSend(
      102,
      JSON.stringify({
        baseURL,
        serverPassword: serverPw,
        text: secretMessage,
        deviceName: "Web Text Sender",
      }),
      (evJSON) => {
        const ev = JSON.parse(evJSON);
        if (ev.type === "code") {
          const cli = spawn(
            fsendBin,
            ["--yes", "--quiet", "--mode=relay", "--out", "-", ev.code],
            {
              env: {
                PATH: "/usr/bin:/bin",
                HOME: path.join(tmpRoot, "cli2-home"),
                XDG_CONFIG_HOME: path.join(tmpRoot, "cli2-cfg"),
                XDG_CACHE_HOME: path.join(tmpRoot, "cli2-cache"),
                FSEND_SERVER: `127.0.0.1:${httpPort}`,
                FSEND_SERVER_PASSWORD_FILE: pwFile,
              },
              stdio: ["ignore", "pipe", "pipe"],
            }
          );
          cli.stdout.on("data", (d) => {
            cliTextOut += d.toString("utf8");
          });
          let cliErr = "";
          cli.stderr.on("data", (d) => {
            cliErr += d.toString();
          });
          cliTextDone = new Promise((resCli, rejCli) => {
            cli.on("exit", (code) => {
              if (code === 0) resCli();
              else rejCli(new Error(`fsend CLI text recv exited ${code}: ${cliErr}`));
            });
          });
        }
      },
      resolve,
      (e) => reject(new Error(e))
    );
  });
  await cliTextDone;
  assert.equal(cliTextOut, secretMessage);

  console.log("[4/5] Verifying fsend CLI Send (Passphrase-Protected File) -> Browser WASM Receive...");
  const srcFile = path.join(tmpRoot, "cli-source.dat");
  const srcBytes = crypto.randomBytes(512 * 1024 + 73);
  const srcHash = sha256(srcBytes);
  fs.writeFileSync(srcFile, srcBytes);

  const transferPass = "extra-e2e-passphrase";
  const cliSender = spawn(
    fsendBin,
    ["--quiet", "--no-qr", `--password=${transferPass}`, srcFile],
    {
      env: {
        PATH: "/usr/bin:/bin",
        HOME: path.join(tmpRoot, "cli3-home"),
        XDG_CONFIG_HOME: path.join(tmpRoot, "cli3-cfg"),
        XDG_CACHE_HOME: path.join(tmpRoot, "cli3-cache"),
        FSEND_SERVER: `127.0.0.1:${httpPort}`,
        FSEND_SERVER_PASSWORD_FILE: pwFile,
      },
      stdio: ["ignore", "pipe", "pipe"],
    }
  );

  let senderStderr = "";
  cliSender.stderr.on("data", (d) => {
    senderStderr += d.toString();
  });

  const senderCode = await new Promise((resolve, reject) => {
    let buf = "";
    cliSender.stdout.on("data", (d) => {
      buf += d.toString("utf8");
      const nl = buf.indexOf("\n");
      if (nl !== -1) {
        resolve(buf.slice(0, nl).trim());
      }
    });
    cliSender.on("exit", (code) => {
      if (!buf.includes("\n")) {
        reject(new Error(`CLI sender exited early (${code}): ${senderStderr}`));
      }
    });
  });
  assert.equal(api.validateCode(senderCode), true, `Invalid code from CLI: ${senderCode}`);

  vfs.clearSubtree("/recv");
  let recvDoneEv = null;
  let sawOffer = false;
  let sawPassPrompt = false;

  await new Promise((resolve, reject) => {
    api.startReceive(
      103,
      JSON.stringify({
        baseURL,
        serverPassword: serverPw,
        code: senderCode,
        destDir: "/recv",
        deviceName: "Web Test Receiver",
        autoAccept: false,
      }),
      (evJSON) => {
        const ev = JSON.parse(evJSON);
        if (ev.type === "done") {
          recvDoneEv = ev;
        }
      },
      (offerJSON) => {
        const offer = JSON.parse(offerJSON);
        sawOffer = true;
        assert.equal(offer.hasPassword, true);
        assert.equal(offer.fileCount, 1);
        return Promise.resolve(true);
      },
      (attempt) => {
        sawPassPrompt = true;
        assert.equal(attempt, 1);
        return Promise.resolve(transferPass);
      },
      resolve,
      (e) => reject(new Error(e))
    );
  });

  await new Promise((resCli, rejCli) => {
    if (cliSender.exitCode !== null) {
      if (cliSender.exitCode === 0) resCli();
      else rejCli(new Error(`CLI sender exited ${cliSender.exitCode}: ${senderStderr}`));
      return;
    }
    cliSender.on("exit", (code) => {
      if (code === 0) resCli();
      else rejCli(new Error(`CLI sender exited ${code}: ${senderStderr}`));
    });
  });

  assert.equal(sawOffer, true, "Expected offer callback");
  assert.equal(sawPassPrompt, true, "Expected password prompt callback");
  assert.ok(recvDoneEv && recvDoneEv.files.length === 1);
  assert.equal(recvDoneEv.verifiedFiles, 1);
  const exported = await vfs.exportReceivedFile(recvDoneEv.files[0]);
  assert.equal(exported.name, "cli-source.dat");
  assert.equal(sha256(Buffer.from(await exported.blob.arrayBuffer())), srcHash);

  console.log("[5/5] Verifying fsend CLI Send Text -> Browser WASM Receive...");
  const cliText = "Direct text from CLI to Browser WASM!";
  const cliTextSender = spawn(fsendBin, ["--quiet", "--no-qr", "--text", cliText], {
    env: {
      PATH: "/usr/bin:/bin",
      HOME: path.join(tmpRoot, "cli4-home"),
      XDG_CONFIG_HOME: path.join(tmpRoot, "cli4-cfg"),
      XDG_CACHE_HOME: path.join(tmpRoot, "cli4-cache"),
      FSEND_SERVER: `127.0.0.1:${httpPort}`,
      FSEND_SERVER_PASSWORD_FILE: pwFile,
    },
    stdio: ["ignore", "pipe", "pipe"],
  });
  let cliTextSenderErr = "";
  cliTextSender.stderr.on("data", (d) => {
    cliTextSenderErr += d.toString();
  });
  const textCode = await new Promise((resolve, reject) => {
    let buf = "";
    cliTextSender.stdout.on("data", (d) => {
      buf += d.toString("utf8");
      const nl = buf.indexOf("\n");
      if (nl !== -1) resolve(buf.slice(0, nl).trim());
    });
    cliTextSender.on("exit", (code) => {
      if (!buf.includes("\n")) {
        reject(new Error(`CLI text sender exited early (${code}): ${cliTextSenderErr}`));
      }
    });
  });

  vfs.clearSubtree("/recv");
  let textDoneEv = null;
  await new Promise((resolve, reject) => {
    api.startReceive(
      104,
      JSON.stringify({
        baseURL,
        serverPassword: serverPw,
        code: textCode,
        destDir: "/recv",
        deviceName: "Web Text Receiver",
        autoAccept: true,
      }),
      (evJSON) => {
        const ev = JSON.parse(evJSON);
        if (ev.type === "done") textDoneEv = ev;
      },
      null,
      null,
      resolve,
      (e) => reject(new Error(e))
    );
  });
  assert.ok(textDoneEv);
  assert.equal(textDoneEv.isText, true);
  assert.equal(textDoneEv.text, cliText);

  console.log("[6/6] Verifying quirc.wasm desktop webcam QR decoder (normal + mirrored)...");
  const quircBytes = fs.readFileSync(quircWasmPath);
  const { instance: quircInst } = await WebAssembly.instantiate(quircBytes, {
    wasi_snapshot_preview1: {
      proc_exit: () => 0,
      fd_close: () => 0,
      fd_write: () => 0,
      fd_seek: () => 0,
      fd_read: () => 0,
      environ_sizes_get: () => 0,
      environ_get: () => 0,
      args_sizes_get: () => 0,
      args_get: () => 0,
      clock_time_get: () => 0,
      random_get: () => 0,
    },
  });
  if (typeof quircInst.exports._initialize === "function") {
    quircInst.exports._initialize();
  }
  const qExp = quircInst.exports;
  const vbMatch = capturedQrSvg.match(/viewBox="0 0 (\d+) (\d+)"/);
  assert.ok(vbMatch, "Missing viewBox on QR SVG");
  const modDim = Number(vbMatch[1]);
  const scale = 6;
  const imgDim = modDim * scale;
  const darkRuns = [...capturedQrSvg.matchAll(/M(\d+) (\d+)h(\d+)v1h-\d+z/g)];
  assert.ok(darkRuns.length > 20, "Expected QR SVG path runs");

  for (const mirrored of [false, true]) {
    const rgba = new Uint8Array(imgDim * imgDim * 4);
    rgba.fill(255);
    for (const m of darkRuns) {
      const mx = Number(m[1]);
      const my = Number(m[2]);
      const run = Number(m[3]);
      for (let r = 0; r < run; r++) {
        const cellX = mirrored ? modDim - 1 - (mx + r) : mx + r;
        for (let dy = 0; dy < scale; dy++) {
          for (let dx = 0; dx < scale; dx++) {
            const px = ((my * scale + dy) * imgDim + (cellX * scale + dx)) * 4;
            rgba[px] = 0;
            rgba[px + 1] = 0;
            rgba[px + 2] = 0;
            rgba[px + 3] = 255;
          }
        }
      }
    }
    const ptr = qExp.quirc_wasm_alloc(rgba.byteLength);
    assert.ok(ptr > 0);
    new Uint8Array(qExp.memory.buffer, ptr, rgba.byteLength).set(rgba);
    const len = qExp.quirc_wasm_decode_rgba(ptr, imgDim, imgDim);
    qExp.quirc_wasm_free(ptr);
    assert.ok(len > 0, `quirc.wasm failed decoding QR (mirrored=${mirrored})`);
    const resPtr = qExp.quirc_wasm_result_ptr();
    const decoded = new TextDecoder().decode(new Uint8Array(qExp.memory.buffer, resPtr, len));
    assert.equal(decoded, capturedShareUrl);
  }

  console.log("ALL 6 E2E TESTS PASSED!");
} catch (err) {
  console.error("E2E FAILURE:", err);
  console.error("fsend-server logs:\n" + serverLogs);
  throw err;
} finally {
  serverProc.kill("SIGTERM");
  fs.rmSync(tmpRoot, { recursive: true, force: true });
}
