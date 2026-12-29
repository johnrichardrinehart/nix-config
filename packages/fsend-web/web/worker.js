"use strict";

// Dedicated Web Worker hosting Go WASM fsend engine (SecP384r1MLKEM1024 + CPaceOQUAKE + BLAKE3).

importScripts("/vfs.js");

const vfs = globalThis.__createFsendVFS();
globalThis.fs = vfs.fs;
globalThis.process = vfs.process;
globalThis.path = vfs.path;

importScripts("/wasm_exec.js");

let wasmReadyPromise = null;
const pendingOffers = new Map();
const pendingPasswords = new Map();

function ensureWasmReady() {
  if (wasmReadyPromise) {
    return wasmReadyPromise;
  }
  wasmReadyPromise = (async () => {
    await vfs.initOPFS();
    const go = new globalThis.Go();
    go.env = {
      HOME: "/home/web",
      XDG_CONFIG_HOME: "/home/web/config",
      XDG_CACHE_HOME: "/home/web/cache",
      TMPDIR: "/tmp",
    };
    let result;
    if (typeof WebAssembly.instantiateStreaming === "function") {
      try {
        result = await WebAssembly.instantiateStreaming(fetch("/fsend.wasm"), go.importObject);
      } catch (_e) {
        const buf = await (await fetch("/fsend.wasm")).arrayBuffer();
        result = await WebAssembly.instantiate(buf, go.importObject);
      }
    } else {
      const buf = await (await fetch("/fsend.wasm")).arrayBuffer();
      result = await WebAssembly.instantiate(buf, go.importObject);
    }
    go.run(result.instance);
    for (let i = 0; i < 100 && !globalThis.__fsendWasm; i++) {
      await new Promise((r) => setTimeout(r, 10));
    }
    if (!globalThis.__fsendWasm) {
      throw new Error("Failed to initialize fsend WebAssembly engine.");
    }
    return globalThis.__fsendWasm;
  })();
  return wasmReadyPromise;
}

self.onmessage = async (ev) => {
  const msg = ev.data || {};
  const { id, type } = msg;

  if (type === "offerResponse") {
    const resolver = pendingOffers.get(msg.sessionID);
    if (resolver) {
      pendingOffers.delete(msg.sessionID);
      resolver(Boolean(msg.accept));
    }
    return;
  }

  if (type === "passwordResponse") {
    const entry = pendingPasswords.get(msg.sessionID);
    if (entry) {
      pendingPasswords.delete(msg.sessionID);
      if (msg.cancel) {
        entry.reject(new Error("Transfer cancelled."));
      } else {
        entry.resolve(String(msg.password || ""));
      }
    }
    return;
  }

  try {
    const api = await ensureWasmReady();

    switch (type) {
      case "ping": {
        self.postMessage({ id, ok: true, version: api.version() });
        break;
      }

      case "validateCode": {
        self.postMessage({ id, ok: true, valid: api.validateCode(String(msg.code || "")) });
        break;
      }

      case "parseQR": {
        const parsed = JSON.parse(api.parseQRPayload(String(msg.raw || "")));
        self.postMessage({ id, ok: true, parsed });
        break;
      }

      case "encodeQR": {
        const svg = api.encodeQRSVG(String(msg.payload || ""));
        self.postMessage({ id, ok: true, svg });
        break;
      }

      case "checkAuth": {
        const authJSON = await new Promise((resolve, reject) => {
          api.checkAuth(
            JSON.stringify({
              baseURL: msg.baseURL,
              serverPassword: msg.serverPassword,
            }),
            resolve,
            (errMsg) => reject(new Error(errMsg))
          );
        });
        self.postMessage({ id, ok: true, result: JSON.parse(authJSON) });
        break;
      }

      case "cancelSession": {
        const sid = Number(msg.sessionID);
        const offerRes = pendingOffers.get(sid);
        if (offerRes) {
          pendingOffers.delete(sid);
          offerRes(false);
        }
        const pwRes = pendingPasswords.get(sid);
        if (pwRes) {
          pendingPasswords.delete(sid);
          pwRes.reject(new Error("Transfer cancelled."));
        }
        api.cancelSession(sid);
        self.postMessage({ id, ok: true });
        break;
      }

      case "clearFiles": {
        vfs.clearSubtree("/send");
        vfs.clearSubtree("/recv");
        self.postMessage({ id, ok: true });
        break;
      }

      case "clearRecv": {
        vfs.clearSubtree("/recv");
        self.postMessage({ id, ok: true });
        break;
      }

      case "startSend": {
        const sessionID = Number(msg.sessionID);
        let paths = [];
        if (Array.isArray(msg.files) && msg.files.length > 0) {
          paths = vfs.mountSendFiles(msg.files);
        } else {
          vfs.clearSubtree("/send");
        }
        await new Promise((resolve, reject) => {
          api.startSend(
            sessionID,
            JSON.stringify({
              baseURL: msg.baseURL,
              serverPassword: msg.serverPassword,
              paths,
              text: msg.text || "",
              password: msg.password || "",
              deviceName: msg.deviceName || "Web browser",
            }),
            (eventJSON) => {
              self.postMessage({
                type: "sessionEvent",
                sessionID,
                event: JSON.parse(eventJSON),
              });
            },
            resolve,
            (errMsg) => reject(new Error(errMsg))
          );
        });
        vfs.clearSubtree("/send");
        self.postMessage({ id, ok: true });
        break;
      }

      case "startReceive": {
        const sessionID = Number(msg.sessionID);
        vfs.clearSubtree("/recv");
        let doneEvent = null;
        await new Promise((resolve, reject) => {
          api.startReceive(
            sessionID,
            JSON.stringify({
              baseURL: msg.baseURL,
              serverPassword: msg.serverPassword,
              code: msg.code || "",
              destDir: "/recv",
              password: msg.password || "",
              deviceName: msg.deviceName || "Web browser",
              autoAccept: Boolean(msg.autoAccept),
              overwrite: true,
            }),
            (eventJSON) => {
              const parsed = JSON.parse(eventJSON);
              if (parsed.type === "done") {
                doneEvent = parsed;
                return;
              }
              self.postMessage({
                type: "sessionEvent",
                sessionID,
                event: parsed,
              });
            },
            (offerJSON) =>
              new Promise((offerResolve) => {
                pendingOffers.set(sessionID, offerResolve);
                self.postMessage({
                  type: "offerPrompt",
                  sessionID,
                  offer: JSON.parse(offerJSON),
                });
              }),
            (attempt) =>
              new Promise((pwResolve, pwReject) => {
                pendingPasswords.set(sessionID, { resolve: pwResolve, reject: pwReject });
                self.postMessage({
                  type: "passwordPrompt",
                  sessionID,
                  attempt: Number(attempt),
                });
              }),
            resolve,
            (errMsg) => reject(new Error(errMsg))
          );
        });

        const exportedFiles = [];
        if (doneEvent && Array.isArray(doneEvent.files)) {
          for (const vfsPath of doneEvent.files) {
            const item = await vfs.exportReceivedFile(vfsPath);
            exportedFiles.push({
              name: item.name,
              size: item.size,
              blob: item.blob,
            });
          }
        }
        if (doneEvent) {
          self.postMessage({
            type: "sessionEvent",
            sessionID,
            event: {
              ...doneEvent,
              receivedFiles: exportedFiles,
            },
          });
        }
        // Keep /recv OPFS backing files alive while Save download links are active;
        // /recv is cleaned when the user clears results or starts the next receive.
        self.postMessage({ id, ok: true });
        break;
      }

      default:
        throw new Error(`Unknown worker command: ${type}`);
    }
  } catch (err) {
    self.postMessage({
      id,
      ok: false,
      error: err && err.message ? err.message : String(err),
    });
  }
};
