"use strict";

(() => {
  const STORAGE_PW_KEY = "fsend_server_password";
  const baseURL = window.location.origin;

  // Worker RPC client
  const worker = new Worker("/worker.js");
  let nextRpcId = 1;
  let nextSessionId = 1;
  const rpcPending = new Map();

  let serverPassword = "";
  let activeSendSessionId = 0;
  let activeRecvSessionId = 0;
  let sendFinished = false;
  let recvFinished = false;
  let currentShareUrl = "";
  let currentShareCode = "";
  let pendingHashCode = "";
  let stagedFiles = [];
  let activeObjectUrls = [];
  let sendStartedAt = 0;
  let recvStartedAt = 0;
  let qrStream = null;
  let qrScanActive = false;
  let toastTimer = null;

  // DOM Elements
  const el = (id) => document.getElementById(id);
  const hostChip = el("host-chip");
  const modalHostName = el("modal-host-name");
  const authPillBtn = el("auth-pill-btn");
  const authCard = el("auth-card");
  const workspaceCard = el("workspace-card");
  const authForm = el("auth-form");
  const serverPwInput = el("server-password-input");
  const toggleServerPwBtn = el("toggle-server-pw-btn");
  const rememberPwCheckbox = el("remember-server-pw");
  const authError = el("auth-error");
  const authSubmitBtn = el("auth-submit-btn");
  const clearSavedPwBtn = el("clear-saved-pw-btn");

  const tabSend = el("tab-send");
  const tabReceive = el("tab-receive");
  const panelSend = el("panel-send");
  const panelReceive = el("panel-receive");

  const sendCompose = el("send-compose");
  const fileDropzone = el("file-dropzone");
  const dropzoneTitle = el("dropzone-title");
  const pickFilesBtn = el("pick-files-btn");
  const pickFolderBtn = el("pick-folder-btn");
  const fileInput = el("file-input");
  const folderInput = el("folder-input");
  const stagedFilesBox = el("staged-files-box");
  const stagedSummary = el("staged-summary");
  const stagedList = el("staged-list");
  const clearFilesBtn = el("clear-files-btn");
  const textDivider = el("text-divider");
  const textFieldWrap = el("text-field-wrap");
  const sendTextInput = el("send-text-input");
  const sendPassInput = el("send-passphrase-input");
  const toggleSendPassBtn = el("toggle-send-pass-btn");
  const sendError = el("send-error");
  const startSendBtn = el("start-send-btn");

  const sendActive = el("send-active");
  const sendItemLabel = el("send-item-label");
  const sendStatusLine = el("send-status-line");
  const sendPhaseChip = el("send-phase-chip");
  const sendPairingBox = el("send-pairing-box");
  const sendQrFrame = el("send-qr-frame");
  const sendCodeValue = el("send-code-value");
  const copyCodeBtn = el("copy-code-btn");
  const sendCliCmd = el("send-cli-cmd");
  const copyCliBtn = el("copy-cli-btn");
  const copyLinkBtn = el("copy-link-btn");
  const sendProgressWrap = el("send-progress-wrap");
  const sendProgressFill = el("send-progress-fill");
  const sendProgressBytes = el("send-progress-bytes");
  const sendProgressRate = el("send-progress-rate");
  const sendDoneBanner = el("send-done-banner");
  const cancelSendBtn = el("cancel-send-btn");

  const receiveForm = el("receive-form");
  const receiveCodeInput = el("receive-code-input");
  const scanQrBtn = el("scan-qr-btn");
  const receiveError = el("receive-error");
  const startReceiveBtn = el("start-receive-btn");

  const offerBox = el("offer-box");
  const offerTitle = el("offer-title");
  const offerSubtitle = el("offer-subtitle");
  const offerLockBadge = el("offer-lock-badge");
  const offerFilesList = el("offer-files-list");
  const acceptOfferBtn = el("accept-offer-btn");
  const declineOfferBtn = el("decline-offer-btn");

  const passphrasePromptBox = el("passphrase-prompt-box");
  const passphrasePromptDesc = el("passphrase-prompt-desc");
  const recvPassModalInput = el("recv-passphrase-modal-input");

  const receiveActive = el("receive-active");
  const recvStatusTitle = el("recv-status-title");
  const recvStatusSub = el("recv-status-sub");
  const recvPhaseChip = el("recv-phase-chip");
  const recvProgressWrap = el("recv-progress-wrap");
  const recvProgressFill = el("recv-progress-fill");
  const recvProgressBytes = el("recv-progress-bytes");
  const recvProgressRate = el("recv-progress-rate");
  const recvTextResult = el("recv-text-result");
  const recvTextContent = el("recv-text-content");
  const copyRecvTextBtn = el("copy-recv-text-btn");
  const recvFilesResult = el("recv-files-result");
  const recvFilesHeading = el("recv-files-heading");
  const recvFilesList = el("recv-files-list");
  const recvDoneBanner = el("recv-done-banner");
  const cancelReceiveBtn = el("cancel-receive-btn");

  const authModal = el("auth-modal");
  const closeAuthModalBtn = el("close-auth-modal-btn");
  const lockSessionBtn = el("lock-session-btn");
  const forgetPasswordBtn = el("forget-password-btn");

  const qrModal = el("qr-modal");
  const switchCameraBtn = el("switch-camera-btn");
  const closeQrModalBtn = el("close-qr-modal-btn");
  const qrVideo = el("qr-video");
  const qrScanStatus = el("qr-scan-status");

  const dropOverlay = el("drop-overlay");
  const toastEl = el("toast");

  hostChip.textContent = window.location.host;
  modalHostName.textContent = window.location.host;

  function showToast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    if (toastTimer) clearTimeout(toastTimer);
    toastTimer = setTimeout(() => {
      toastEl.hidden = true;
    }, 2400);
  }

  function formatBytes(bytes) {
    const n = Number(bytes) || 0;
    if (n < 1000) return `${n} B`;
    if (n < 1e6) return `${(n / 1e3).toFixed(1)} KB`;
    if (n < 1e9) return `${(n / 1e6).toFixed(1)} MB`;
    return `${(n / 1e9).toFixed(2)} GB`;
  }

  function formatRate(bytes, startedAtMs) {
    if (!startedAtMs || !bytes) return "";
    const elapsedSec = (Date.now() - startedAtMs) / 1000;
    if (elapsedSec < 0.15) return "";
    return `${formatBytes(bytes / elapsedSec)}/s`;
  }

  function revokeReceivedUrls(clearWorkerRecv = false) {
    const hadUrls = activeObjectUrls.length > 0;
    for (const u of activeObjectUrls) {
      try {
        URL.revokeObjectURL(u);
      } catch (_e) {}
    }
    activeObjectUrls = [];
    if (clearWorkerRecv && hadUrls) {
      callWorker("clearRecv").catch(() => {});
    }
  }

  // 3-4-3 Auto-hyphenation ("abc-defg-jkm")
  function cleanAlnum(raw) {
    return String(raw || "")
      .toLowerCase()
      .replace(/[^a-z0-9]/g, "")
      .slice(0, 10);
  }

  function formatHyphenatedCode(alnum) {
    const c = cleanAlnum(alnum);
    if (c.length <= 3) return c;
    if (c.length <= 7) return `${c.slice(0, 3)}-${c.slice(3)}`;
    return `${c.slice(0, 3)}-${c.slice(3, 7)}-${c.slice(7, 10)}`;
  }

  function cursorForAlnumCount(formatted, alnumBefore) {
    if (alnumBefore <= 0) return 0;
    let seen = 0;
    for (let i = 0; i < formatted.length; i++) {
      if (formatted[i] !== "-") {
        seen++;
        if (seen === alnumBefore) {
          return i + 1;
        }
      }
    }
    return formatted.length;
  }

  function extractCodeCandidate(raw) {
    const s = String(raw || "").trim();
    if (!s) return null;
    const hyphenMatch = s.match(/\b([a-z0-9]{3}-[a-z0-9]{4}-[a-z0-9]{3})\b/i);
    if (hyphenMatch) {
      return hyphenMatch[1].toLowerCase();
    }
    return null;
  }

  function callWorker(type, payload = {}) {
    return new Promise((resolve, reject) => {
      const id = nextRpcId++;
      rpcPending.set(id, { resolve, reject });
      worker.postMessage({ id, type, ...payload });
    });
  }

  worker.onmessage = (ev) => {
    const msg = ev.data || {};
    if (msg.type === "sessionEvent") {
      if (msg.sessionID === activeSendSessionId) {
        handleSendEvent(msg.event);
      } else if (msg.sessionID === activeRecvSessionId) {
        handleRecvEvent(msg.event);
      }
      return;
    }
    if (msg.type === "offerPrompt") {
      if (msg.sessionID === activeRecvSessionId) {
        presentOfferPrompt(msg.sessionID, msg.offer);
      }
      return;
    }
    if (msg.type === "passwordPrompt") {
      if (msg.sessionID === activeRecvSessionId) {
        presentPassphrasePrompt(msg.sessionID, msg.attempt);
      }
      return;
    }
    if (typeof msg.id === "number") {
      const entry = rpcPending.get(msg.id);
      if (entry) {
        rpcPending.delete(msg.id);
        if (msg.ok) entry.resolve(msg);
        else entry.reject(new Error(msg.error || "Worker operation failed"));
      }
    }
  };

  function setTab(mode) {
    const isSend = mode === "send";
    tabSend.classList.toggle("is-active", isSend);
    tabSend.setAttribute("aria-selected", String(isSend));
    panelSend.hidden = !isSend;

    tabReceive.classList.toggle("is-active", !isSend);
    tabReceive.setAttribute("aria-selected", String(!isSend));
    panelReceive.hidden = isSend;
  }

  tabSend.addEventListener("click", () => setTab("send"));
  tabReceive.addEventListener("click", () => setTab("receive"));

  // Mutual exclusion: never allow both Send share code and Receive share code to coexist.
  function cancelAndClearSendCode() {
    if (activeSendSessionId !== 0) {
      const sid = activeSendSessionId;
      activeSendSessionId = 0;
      if (!sendFinished) {
        callWorker("cancelSession", { sessionID: sid }).catch(() => {});
      }
    }
    sendFinished = false;
    currentShareCode = "";
    currentShareUrl = "";
    sendCodeValue.textContent = "";
    sendQrFrame.innerHTML = "";
    sendCliCmd.textContent = "";
    sendDoneBanner.hidden = true;
    sendProgressWrap.hidden = true;
    sendActive.hidden = true;
    sendCompose.hidden = false;
    startSendBtn.disabled = false;
  }

  function cancelAndClearReceiveState(clearInput = true) {
    if (activeRecvSessionId !== 0) {
      const sid = activeRecvSessionId;
      activeRecvSessionId = 0;
      if (!recvFinished) {
        callWorker("cancelSession", { sessionID: sid }).catch(() => {});
      }
    }
    recvFinished = false;
    if (clearInput) {
      receiveCodeInput.value = "";
      if (window.location.hash) {
        history.replaceState(null, "", window.location.pathname);
      }
    }
    revokeReceivedUrls(true);
    receiveError.hidden = true;
    offerBox.hidden = true;
    passphrasePromptBox.hidden = true;
    receiveActive.hidden = true;
    recvTextResult.hidden = true;
    recvFilesResult.hidden = true;
    recvDoneBanner.hidden = true;
    recvProgressWrap.hidden = true;
    receiveForm.hidden = false;
    startReceiveBtn.disabled = false;
  }

  // Show / Hide password helpers (works identically on saved and newly entered values)
  function wirePasswordToggle(inputEl, btnEl) {
    btnEl.addEventListener("click", () => {
      const reveal = inputEl.type === "password";
      inputEl.type = reveal ? "text" : "password";
      btnEl.textContent = reveal ? "Hide" : "Show";
      btnEl.setAttribute("aria-label", reveal ? "Hide password" : "Show password");
    });
  }

  wirePasswordToggle(serverPwInput, toggleServerPwBtn);
  wirePasswordToggle(sendPassInput, toggleSendPassBtn);

  // URL #hash / ?code= handling (strip ?code= immediately so secrets never leak in Referer)
  function readInitialUrlCode() {
    const url = new URL(window.location.href);
    let raw = "";
    if (url.searchParams.has("code")) {
      raw = url.searchParams.get("code") || "";
      url.searchParams.delete("code");
      const formatted = formatHyphenatedCode(raw);
      history.replaceState(
        null,
        "",
        url.pathname + (formatted ? `#${formatted}` : "")
      );
      return formatted;
    }
    if (url.hash && url.hash.length > 1) {
      const frag = decodeURIComponent(url.hash.slice(1)).trim();
      const cand = extractCodeCandidate(frag) || formatHyphenatedCode(frag);
      return cand;
    }
    return "";
  }

  window.addEventListener("hashchange", () => {
    const frag = decodeURIComponent(window.location.hash.slice(1)).trim();
    const cand = extractCodeCandidate(frag) || formatHyphenatedCode(frag);
    if (!cand || cand.length !== 12) return;
    if (workspaceCard.hidden) {
      pendingHashCode = cand;
      return;
    }
    applyIncomingCodeToReceive(cand, true);
  });

  function applyIncomingCodeToReceive(code, autoSubmit = false) {
    cancelAndClearSendCode();
    cancelAndClearReceiveState(false);
    const formatted = formatHyphenatedCode(code);
    receiveCodeInput.value = formatted;
    setTab("receive");
    if (autoSubmit && formatted.length === 12) {
      receiveForm.requestSubmit();
      return;
    }
    receiveCodeInput.focus();
  }

  // Server Password Unlock & Verification
  function showLockedScreen(errMsg = "") {
    cancelAndClearSendCode();
    cancelAndClearReceiveState(false);
    workspaceCard.hidden = true;
    authPillBtn.hidden = true;
    authCard.hidden = false;
    authModal.hidden = true;

    const saved = localStorage.getItem(STORAGE_PW_KEY) || "";
    serverPwInput.value = saved;
    serverPwInput.type = "password";
    toggleServerPwBtn.textContent = "Show";
    clearSavedPwBtn.hidden = !saved;

    if (errMsg) {
      authError.textContent = errMsg;
      authError.hidden = false;
    } else {
      authError.hidden = true;
    }
    serverPwInput.focus();
  }

  function showUnlockedWorkspace() {
    authCard.hidden = true;
    authError.hidden = true;
    workspaceCard.hidden = false;
    authPillBtn.hidden = false;
    if (pendingHashCode) {
      const code = pendingHashCode;
      pendingHashCode = "";
      applyIncomingCodeToReceive(code, true);
    }
  }

  async function verifyAndUnlock(pw, saveToStorage) {
    authSubmitBtn.disabled = true;
    authSubmitBtn.textContent = "Verifying…";
    authError.hidden = true;
    try {
      await callWorker("checkAuth", {
        baseURL,
        serverPassword: pw,
      });
      serverPassword = pw;
      if (saveToStorage && pw) {
        localStorage.setItem(STORAGE_PW_KEY, pw);
      } else if (!saveToStorage) {
        localStorage.removeItem(STORAGE_PW_KEY);
      }
      showUnlockedWorkspace();
    } catch (err) {
      showLockedScreen(err.message || "Invalid server password.");
    } finally {
      authSubmitBtn.disabled = false;
      authSubmitBtn.textContent = "Unlock";
    }
  }

  authForm.addEventListener("submit", (ev) => {
    ev.preventDefault();
    const pw = serverPwInput.value.trim();
    if (!pw) {
      authError.textContent = "Enter the server password.";
      authError.hidden = false;
      return;
    }
    verifyAndUnlock(pw, rememberPwCheckbox.checked);
  });

  clearSavedPwBtn.addEventListener("click", () => {
    localStorage.removeItem(STORAGE_PW_KEY);
    serverPassword = "";
    serverPwInput.value = "";
    clearSavedPwBtn.hidden = true;
    authError.hidden = true;
    showToast("Cleared saved server password");
  });

  authPillBtn.addEventListener("click", () => {
    authModal.hidden = false;
  });

  closeAuthModalBtn.addEventListener("click", () => {
    authModal.hidden = true;
  });

  lockSessionBtn.addEventListener("click", () => {
    serverPassword = "";
    showLockedScreen();
  });

  forgetPasswordBtn.addEventListener("click", () => {
    localStorage.removeItem(STORAGE_PW_KEY);
    serverPassword = "";
    showLockedScreen();
    showToast("Cleared saved server password");
  });

  // File Staging & Recursive Folder Drop
  function renderStagedFiles() {
    if (stagedFiles.length === 0) {
      if (dropzoneTitle) dropzoneTitle.textContent = "Drop files or folders here";
      stagedFilesBox.hidden = true;
      textDivider.hidden = false;
      textFieldWrap.hidden = false;
      return;
    }
    if (dropzoneTitle) dropzoneTitle.textContent = "Add more files or folders";
    sendTextInput.value = "";
    textDivider.hidden = true;
    textFieldWrap.hidden = true;
    stagedFilesBox.hidden = false;

    let total = 0;
    for (const item of stagedFiles) {
      total += item.file.size;
    }
    const noun = stagedFiles.length === 1 ? "1 file" : `${stagedFiles.length} files`;
    stagedSummary.textContent = `${noun} · ${formatBytes(total)}`;

    stagedList.innerHTML = "";
    stagedFiles.forEach((item, idx) => {
      const li = document.createElement("li");
      li.className = "file-row";

      const info = document.createElement("div");
      info.className = "file-row-info";

      const nameSpan = document.createElement("span");
      nameSpan.className = "file-row-name";
      nameSpan.textContent = item.relativePath;

      const sizeSpan = document.createElement("span");
      sizeSpan.className = "file-row-size";
      sizeSpan.textContent = formatBytes(item.file.size);

      info.append(nameSpan, sizeSpan);

      const rmBtn = document.createElement("button");
      rmBtn.type = "button";
      rmBtn.className = "link-btn";
      rmBtn.textContent = "Remove";
      rmBtn.addEventListener("click", () => {
        stagedFiles.splice(idx, 1);
        renderStagedFiles();
      });

      li.append(info, rmBtn);
      stagedList.appendChild(li);
    });
  }

  function addFilesToStaging(entries) {
    if (!entries || entries.length === 0) return;
    cancelAndClearReceiveState(true);
    for (const entry of entries) {
      const file = entry.file || entry;
      const rel = entry.relativePath || file.webkitRelativePath || file.name;
      stagedFiles.push({ file, relativePath: rel, name: file.name });
    }
    sendError.hidden = true;
    renderStagedFiles();
  }

  pickFilesBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    fileInput.value = "";
    fileInput.click();
  });

  pickFolderBtn.addEventListener("click", (ev) => {
    ev.stopPropagation();
    folderInput.value = "";
    folderInput.click();
  });

  fileDropzone.addEventListener("click", (ev) => {
    if (ev.target.closest("button")) return;
    fileInput.value = "";
    fileInput.click();
  });

  fileDropzone.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter" || ev.key === " ") {
      ev.preventDefault();
      fileInput.value = "";
      fileInput.click();
    }
  });

  fileInput.addEventListener("change", () => {
    if (fileInput.files && fileInput.files.length > 0) {
      addFilesToStaging(Array.from(fileInput.files));
    }
  });

  folderInput.addEventListener("change", () => {
    if (folderInput.files && folderInput.files.length > 0) {
      addFilesToStaging(Array.from(folderInput.files));
    }
  });

  clearFilesBtn.addEventListener("click", () => {
    stagedFiles = [];
    renderStagedFiles();
  });

  async function traverseFileTree(entry, prefix = "") {
    if (entry.isFile) {
      const file = await new Promise((res, rej) => entry.file(res, rej));
      return [{ file, relativePath: prefix + file.name }];
    }
    if (entry.isDirectory) {
      const reader = entry.createReader();
      const allEntries = [];
      while (true) {
        const batch = await new Promise((res, rej) => reader.readEntries(res, rej));
        if (!batch || batch.length === 0) break;
        allEntries.push(...batch);
      }
      const out = [];
      for (const child of allEntries) {
        const sub = await traverseFileTree(child, `${prefix}${entry.name}/`);
        out.push(...sub);
      }
      return out;
    }
    return [];
  }

  let dragDepth = 0;
  window.addEventListener("dragenter", (ev) => {
    if (workspaceCard.hidden) return;
    if (ev.dataTransfer && Array.from(ev.dataTransfer.types).includes("Files")) {
      ev.preventDefault();
      dragDepth++;
      dropOverlay.hidden = false;
      fileDropzone.classList.add("is-dragover");
    }
  });

  window.addEventListener("dragover", (ev) => {
    if (workspaceCard.hidden) return;
    if (ev.dataTransfer && Array.from(ev.dataTransfer.types).includes("Files")) {
      ev.preventDefault();
    }
  });

  window.addEventListener("dragleave", () => {
    if (dragDepth > 0) dragDepth--;
    if (dragDepth === 0) {
      dropOverlay.hidden = true;
      fileDropzone.classList.remove("is-dragover");
    }
  });

  window.addEventListener("drop", async (ev) => {
    dragDepth = 0;
    dropOverlay.hidden = true;
    fileDropzone.classList.remove("is-dragover");
    if (workspaceCard.hidden) return;
    if (!ev.dataTransfer) return;
    ev.preventDefault();

    setTab("send");
    cancelAndClearSendCode();

    const items = ev.dataTransfer.items ? Array.from(ev.dataTransfer.items) : [];
    const collected = [];
    if (items.length > 0 && typeof items[0].webkitGetAsEntry === "function") {
      const roots = items.map((it) => it.webkitGetAsEntry()).filter(Boolean);
      for (const root of roots) {
        const sub = await traverseFileTree(root, "");
        collected.push(...sub);
      }
    } else if (ev.dataTransfer.files) {
      for (const f of Array.from(ev.dataTransfer.files)) {
        collected.push({ file: f, relativePath: f.name });
      }
    }
    addFilesToStaging(collected);
  });

  // Start Send Session
  startSendBtn.addEventListener("click", async () => {
    sendError.hidden = true;
    const textVal = sendTextInput.value;
    if (stagedFiles.length === 0 && !textVal.trim()) {
      sendError.textContent = "Select at least one file or enter text to send.";
      sendError.hidden = false;
      return;
    }

    // Mutual exclusion: starting Send cancels & clears any Receive code/session.
    cancelAndClearReceiveState(true);
    cancelAndClearSendCode();

    const sessionID = nextSessionId++;
    activeSendSessionId = sessionID;
    sendFinished = false;
    sendStartedAt = 0;

    startSendBtn.disabled = true;
    sendCompose.hidden = true;
    sendActive.hidden = false;
    sendPairingBox.hidden = true;
    sendProgressWrap.hidden = true;
    sendDoneBanner.hidden = true;
    sendItemLabel.textContent =
      stagedFiles.length > 0
        ? stagedFiles.length === 1
          ? stagedFiles[0].relativePath
          : `${stagedFiles.length} files`
        : "Text snippet";
    sendStatusLine.textContent = "Registering encrypted pairing slot…";
    sendPhaseChip.textContent = "Starting";
    cancelSendBtn.textContent = "Cancel";

    try {
      await callWorker("startSend", {
        sessionID,
        baseURL,
        serverPassword,
        files: stagedFiles,
        text: stagedFiles.length === 0 ? textVal : "",
        password: sendPassInput.value || "",
        deviceName: "Web browser",
      });
    } catch (err) {
      if (activeSendSessionId !== sessionID) return;
      activeSendSessionId = 0;
      if (err.message === "Invalid server password.") {
        showLockedScreen("Server password was rejected.");
        return;
      }
      if (err.message !== "Transfer cancelled.") {
        sendError.textContent = err.message;
        sendError.hidden = false;
      }
      cancelAndClearSendCode();
    }
  });

  function handleSendEvent(ev) {
    switch (ev.type) {
      case "code": {
        currentShareCode = ev.code;
        currentShareUrl = ev.shareUrl;
        sendItemLabel.textContent =
          ev.totalFiles > 0
            ? `${ev.displayName} · ${formatBytes(ev.totalBytes)}`
            : `Text snippet · ${formatBytes(ev.totalBytes)}`;
        sendStatusLine.textContent = "Waiting for receiver to enter code or scan QR";
        sendPhaseChip.textContent = "Waiting";
        sendCodeValue.textContent = ev.code;
        sendCliCmd.textContent = `fsend ${ev.code}`;
        sendQrFrame.innerHTML = ev.qrSvg || "";
        sendPairingBox.hidden = false;
        break;
      }

      case "status": {
        if (ev.phase === "paired") {
          sendStatusLine.textContent = "Receiver connected · verifying post-quantum PAKE…";
          sendPhaseChip.textContent = "Paired";
        } else if (ev.phase === "awaiting_accept") {
          sendStatusLine.textContent = `Waiting for ${ev.peer || "receiver"} to accept…`;
          sendPhaseChip.textContent = "Awaiting consent";
        } else if (ev.phase === "transferring") {
          sendPairingBox.hidden = true;
          sendProgressWrap.hidden = false;
          if (!sendStartedAt) sendStartedAt = Date.now();
          sendStatusLine.textContent = `Sending to ${ev.peer || "receiver"}`;
          sendPhaseChip.textContent = "Sending";
        } else if (ev.phase === "declined") {
          sendStatusLine.textContent = `${ev.peer || "Receiver"} declined the transfer.`;
          sendPhaseChip.textContent = "Declined";
        }
        break;
      }

      case "progress": {
        sendPairingBox.hidden = true;
        sendProgressWrap.hidden = false;
        if (!sendStartedAt) sendStartedAt = Date.now();
        const pct = ev.totalBytes > 0 ? Math.min(100, (ev.bytes / ev.totalBytes) * 100) : 100;
        sendProgressFill.style.width = `${pct.toFixed(1)}%`;
        sendProgressBytes.textContent =
          ev.totalBytes > 0
            ? `${formatBytes(ev.bytes)} / ${formatBytes(ev.totalBytes)}`
            : formatBytes(ev.bytes);
        sendProgressRate.textContent = formatRate(ev.bytes, sendStartedAt);
        break;
      }

      case "done": {
        sendFinished = true;
        activeSendSessionId = 0;
        sendPairingBox.hidden = true;
        sendProgressWrap.hidden = false;
        sendProgressFill.style.width = "100%";
        sendProgressBytes.textContent = formatBytes(ev.totalBytes);
        sendPhaseChip.textContent = "Completed";
        sendStatusLine.textContent = ev.peer ? `Delivered to ${ev.peer}` : "Delivered";
        const verifiedNote =
          ev.verifiedFiles > 0
            ? ` · ${ev.verifiedFiles} ${ev.verifiedFiles === 1 ? "file" : "files"} verified (BLAKE3)`
            : " · BLAKE3 verified";
        sendDoneBanner.textContent = `Transfer complete (${formatBytes(ev.totalBytes)}${verifiedNote}).`;
        sendDoneBanner.hidden = false;
        cancelSendBtn.textContent = "Send Another";
        break;
      }
    }
  }

  cancelSendBtn.addEventListener("click", () => {
    const wasFinished = sendFinished;
    cancelAndClearSendCode();
    if (wasFinished) {
      stagedFiles = [];
      sendTextInput.value = "";
      sendPassInput.value = "";
      renderStagedFiles();
    }
  });

  copyCodeBtn.addEventListener("click", async () => {
    if (!currentShareCode) return;
    await navigator.clipboard.writeText(currentShareCode);
    showToast("Copied share code");
  });

  if (copyCliBtn) {
    copyCliBtn.addEventListener("click", async () => {
      if (!currentShareCode) return;
      await navigator.clipboard.writeText(`fsend ${currentShareCode}`);
      showToast("Copied CLI command");
    });
  }

  copyLinkBtn.addEventListener("click", async () => {
    if (!currentShareUrl) return;
    await navigator.clipboard.writeText(currentShareUrl);
    showToast("Copied web receive link");
  });

  // Receive Code Input with 3-4-3 Auto-Hyphenation & Mutual Exclusion
  receiveCodeInput.addEventListener("keydown", (ev) => {
    if (ev.key === "Backspace") {
      const start = receiveCodeInput.selectionStart;
      const end = receiveCodeInput.selectionEnd;
      if (start === end && start > 0 && receiveCodeInput.value[start - 1] === "-") {
        ev.preventDefault();
        const raw = receiveCodeInput.value;
        const edited = raw.slice(0, start - 2) + raw.slice(start);
        const alnumBefore = cleanAlnum(raw.slice(0, start - 2)).length;
        const formatted = formatHyphenatedCode(edited);
        receiveCodeInput.value = formatted;
        const nextPos = cursorForAlnumCount(formatted, alnumBefore);
        receiveCodeInput.setSelectionRange(nextPos, nextPos);
      }
    }
  });

  receiveCodeInput.addEventListener("paste", async (ev) => {
    const pasted = ev.clipboardData ? ev.clipboardData.getData("text") : "";
    if (!pasted) return;
    if (pasted.includes("://") || pasted.trim().includes(" ")) {
      ev.preventDefault();
      cancelAndClearSendCode();
      try {
        const { parsed } = await callWorker("parseQR", { raw: pasted });
        if (parsed && parsed.ok && parsed.code) {
          receiveCodeInput.value = formatHyphenatedCode(parsed.code);
          receiveError.hidden = true;
          return;
        }
      } catch (_e) {}
      const fallback = extractCodeCandidate(pasted) || formatHyphenatedCode(pasted);
      receiveCodeInput.value = fallback;
    }
  });

  receiveCodeInput.addEventListener("input", () => {
    const raw = receiveCodeInput.value;
    if (raw.length > 0) {
      // Mutual exclusion: populating a receive code cancels & clears any send share code.
      cancelAndClearSendCode();
    }
    const sel = receiveCodeInput.selectionStart || raw.length;
    const alnumBefore = cleanAlnum(raw.slice(0, sel)).length;
    const formatted = formatHyphenatedCode(raw);
    if (formatted !== raw) {
      receiveCodeInput.value = formatted;
      const nextPos = cursorForAlnumCount(formatted, alnumBefore);
      receiveCodeInput.setSelectionRange(nextPos, nextPos);
    }
    receiveError.hidden = true;
  });

  // Start Receive Session
  receiveForm.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    receiveError.hidden = true;
    const code = formatHyphenatedCode(receiveCodeInput.value);
    receiveCodeInput.value = code;

    if (!code) {
      receiveError.textContent = "Enter the 10-character share code.";
      receiveError.hidden = false;
      return;
    }

    const { valid } = await callWorker("validateCode", { code });
    if (!valid) {
      receiveError.textContent = "Invalid share code. Check for typos and try again.";
      receiveError.hidden = false;
      return;
    }

    // Mutual exclusion
    cancelAndClearSendCode();
    cancelAndClearReceiveState(false);

    const sessionID = nextSessionId++;
    activeRecvSessionId = sessionID;
    recvFinished = false;
    recvStartedAt = 0;

    receiveForm.hidden = true;
    receiveActive.hidden = false;
    recvStatusTitle.textContent = `Code ${code}`;
    recvStatusSub.textContent = "Connecting to sender…";
    recvPhaseChip.textContent = "Connecting";
    cancelReceiveBtn.textContent = "Cancel";

    try {
      await callWorker("startReceive", {
        sessionID,
        baseURL,
        serverPassword,
        code,
        deviceName: "Web browser",
        autoAccept: false,
      });
    } catch (err) {
      if (activeRecvSessionId !== sessionID) return;
      activeRecvSessionId = 0;
      if (err.message === "Invalid server password.") {
        showLockedScreen("Server password was rejected.");
        return;
      }
      offerBox.hidden = true;
      passphrasePromptBox.hidden = true;
      receiveActive.hidden = true;
      receiveForm.hidden = false;
      startReceiveBtn.disabled = false;
      if (err.message !== "Transfer cancelled.") {
        receiveError.textContent = err.message;
        receiveError.hidden = false;
      }
    }
  });

  function presentOfferPrompt(sessionID, offer) {
    offerTitle.textContent = offer.isText
      ? `Text snippet from ${offer.peer || "sender"}`
      : `Incoming from ${offer.peer || "sender"}`;
    offerSubtitle.textContent = offer.isText
      ? "Encrypted text message"
      : `${offer.fileCount} ${offer.fileCount === 1 ? "file" : "files"} · ${formatBytes(offer.totalBytes)}`;
    offerLockBadge.hidden = !offer.hasPassword;

    offerFilesList.innerHTML = "";
    if (Array.isArray(offer.files) && offer.files.length > 0) {
      for (const f of offer.files) {
        const li = document.createElement("li");
        li.className = "file-row";
        const info = document.createElement("div");
        info.className = "file-row-info";
        const n = document.createElement("span");
        n.className = "file-row-name";
        n.textContent = f.path;
        const s = document.createElement("span");
        s.className = "file-row-size";
        s.textContent = formatBytes(f.size);
        info.append(n, s);
        li.appendChild(info);
        offerFilesList.appendChild(li);
      }
    }

    offerBox.hidden = false;
    recvPhaseChip.textContent = "Confirm";
    recvStatusSub.textContent = "Review incoming transfer and accept to download";

    const respond = (accept) => {
      offerBox.hidden = true;
      worker.postMessage({ type: "offerResponse", sessionID, accept });
    };
    acceptOfferBtn.onclick = () => respond(true);
    declineOfferBtn.onclick = () => respond(false);
  }

  function presentPassphrasePrompt(sessionID, attempt) {
    passphrasePromptDesc.textContent =
      attempt > 1
        ? `Incorrect passphrase (attempt ${attempt} of 3). Try again:`
        : "The sender protected this transfer with an additional passphrase.";
    recvPassModalInput.value = "";
    passphrasePromptBox.hidden = false;
    recvPassModalInput.focus();

    passphrasePromptBox.onsubmit = (ev) => {
      ev.preventDefault();
      const password = recvPassModalInput.value;
      passphrasePromptBox.hidden = true;
      worker.postMessage({ type: "passwordResponse", sessionID, password });
    };
  }

  function triggerBrowserDownload(url, filename) {
    const a = document.createElement("a");
    a.href = url;
    a.download = filename || "download";
    a.rel = "noopener";
    a.style.display = "none";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => {
      a.remove();
    }, 1000);
  }

  function handleRecvEvent(ev) {
    switch (ev.type) {
      case "status": {
        if (ev.phase === "connecting") {
          recvStatusSub.textContent = "Looking up pairing slot…";
          recvPhaseChip.textContent = "Connecting";
        } else if (ev.phase === "paired") {
          recvStatusSub.textContent = "Post-quantum PAKE verified · reading offer…";
          recvPhaseChip.textContent = "Paired";
        } else if (ev.phase === "transferring") {
          offerBox.hidden = true;
          recvProgressWrap.hidden = false;
          if (!recvStartedAt) recvStartedAt = Date.now();
          recvStatusTitle.textContent = ev.displayName || "Receiving";
          recvStatusSub.textContent = `Receiving from ${ev.peer || "sender"}`;
          recvPhaseChip.textContent = "Receiving";
        }
        break;
      }

      case "progress": {
        recvProgressWrap.hidden = false;
        if (!recvStartedAt) recvStartedAt = Date.now();
        const pct = ev.totalBytes > 0 ? Math.min(100, (ev.bytes / ev.totalBytes) * 100) : 100;
        recvProgressFill.style.width = `${pct.toFixed(1)}%`;
        recvProgressBytes.textContent =
          ev.totalBytes > 0
            ? `${formatBytes(ev.bytes)} / ${formatBytes(ev.totalBytes)}`
            : formatBytes(ev.bytes);
        recvProgressRate.textContent = formatRate(ev.bytes, recvStartedAt);
        break;
      }

      case "done": {
        recvFinished = true;
        activeRecvSessionId = 0;
        offerBox.hidden = true;
        passphrasePromptBox.hidden = true;
        recvProgressWrap.hidden = false;
        recvProgressFill.style.width = "100%";
        recvProgressBytes.textContent = formatBytes(ev.totalBytes);
        recvPhaseChip.textContent = "Verified";
        recvStatusSub.textContent = ev.peer ? `Received from ${ev.peer}` : "Received";

        if (window.location.hash) {
          history.replaceState(null, "", window.location.pathname);
        }

        if (ev.isText && ev.text) {
          recvTextContent.textContent = ev.text;
          recvTextResult.hidden = false;
        } else if (Array.isArray(ev.receivedFiles) && ev.receivedFiles.length > 0) {
          recvFilesList.innerHTML = "";
          recvFilesHeading.textContent =
            ev.receivedFiles.length === 1
              ? "Received file"
              : `Received files (${ev.receivedFiles.length})`;
          ev.receivedFiles.forEach((item, index) => {
            const url = URL.createObjectURL(item.blob);
            activeObjectUrls.push(url);
            const baseName = item.name.split("/").pop() || "download";

            const li = document.createElement("li");
            li.className = "file-row";

            const info = document.createElement("div");
            info.className = "file-row-info";
            const n = document.createElement("span");
            n.className = "file-row-name";
            n.textContent = item.name;
            const s = document.createElement("span");
            s.className = "file-row-size";
            s.textContent = formatBytes(item.size);
            info.append(n, s);

            const saveLink = document.createElement("a");
            saveLink.href = url;
            saveLink.download = baseName;
            saveLink.className = "btn btn-primary btn-sm";
            saveLink.textContent = "Save";

            li.append(info, saveLink);
            recvFilesList.appendChild(li);

            if (ev.receivedFiles.length === 1 && index === 0) {
              triggerBrowserDownload(url, baseName);
            }
          });
          recvFilesResult.hidden = false;
        }

        recvDoneBanner.textContent = `Verified with BLAKE3 (${formatBytes(ev.totalBytes)}).`;
        recvDoneBanner.hidden = false;
        cancelReceiveBtn.textContent = "Receive Another";
        break;
      }
    }
  }

  cancelReceiveBtn.addEventListener("click", () => {
    cancelAndClearReceiveState(true);
  });

  copyRecvTextBtn.addEventListener("click", async () => {
    const txt = recvTextContent.textContent || "";
    if (!txt) return;
    await navigator.clipboard.writeText(txt);
    showToast("Copied received text");
  });

  // Webcam & Mobile Camera QR Scanner (quirc.wasm universal decoder + optional BarcodeDetector)
  let quircInstancePromise = null;
  let qrScanTimer = null;
  let videoDevices = [];
  let activeDeviceIndex = -1;
  const qrCanvas = document.createElement("canvas");
  const qrCtx = qrCanvas.getContext("2d", { willReadFrequently: true });
  const utf8Decoder = new TextDecoder("utf-8");

  function loadQuircWasm() {
    if (!quircInstancePromise) {
      const wasiStub = {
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
      };
      quircInstancePromise = (async () => {
        const resp = await fetch("/quirc.wasm");
        if (!resp.ok) {
          throw new Error(`Failed to load QR decoder (${resp.status})`);
        }
        const bytes = await resp.arrayBuffer();
        const { instance } = await WebAssembly.instantiate(bytes, {
          wasi_snapshot_preview1: wasiStub,
        });
        if (typeof instance.exports._initialize === "function") {
          instance.exports._initialize();
        }
        return instance.exports;
      })().catch((err) => {
        quircInstancePromise = null;
        throw err;
      });
    }
    return quircInstancePromise;
  }

  function decodeFrameWithQuirc(quirc, imgData) {
    const byteLen = imgData.data.byteLength;
    const ptr = quirc.quirc_wasm_alloc(byteLen);
    if (!ptr) return "";
    try {
      new Uint8Array(quirc.memory.buffer, ptr, byteLen).set(imgData.data);
      const len = quirc.quirc_wasm_decode_rgba(ptr, imgData.width, imgData.height);
      if (!len) return "";
      const resPtr = quirc.quirc_wasm_result_ptr();
      const slice = new Uint8Array(quirc.memory.buffer, resPtr, len);
      return utf8Decoder.decode(slice);
    } finally {
      quirc.quirc_wasm_free(ptr);
    }
  }

  function stopStreamTracks() {
    if (qrScanTimer) {
      clearTimeout(qrScanTimer);
      qrScanTimer = null;
    }
    if (qrStream) {
      for (const track of qrStream.getTracks()) {
        track.stop();
      }
      qrStream = null;
    }
    qrVideo.srcObject = null;
  }

  function stopQrCamera() {
    qrScanActive = false;
    stopStreamTracks();
    qrModal.hidden = true;
  }

  closeQrModalBtn.addEventListener("click", stopQrCamera);
  qrModal.addEventListener("click", (ev) => {
    if (ev.target === qrModal) {
      stopQrCamera();
    }
  });

  async function openCameraStream(preferredDeviceId = "") {
    stopStreamTracks();
    const candidates = preferredDeviceId
      ? [
          {
            video: {
              deviceId: { exact: preferredDeviceId },
              width: { ideal: 1280 },
              height: { ideal: 720 },
            },
            audio: false,
          },
          { video: { deviceId: { exact: preferredDeviceId } }, audio: false },
        ]
      : [
          {
            video: {
              facingMode: { ideal: "environment" },
              width: { ideal: 1280 },
              height: { ideal: 720 },
            },
            audio: false,
          },
          { video: true, audio: false },
        ];

    let lastErr = null;
    for (const constraints of candidates) {
      try {
        qrStream = await navigator.mediaDevices.getUserMedia(constraints);
        break;
      } catch (err) {
        lastErr = err;
        if (err && (err.name === "NotAllowedError" || err.name === "SecurityError")) {
          throw err;
        }
      }
    }
    if (!qrStream) {
      throw lastErr || new Error("No camera found");
    }

    qrVideo.srcObject = qrStream;
    await qrVideo.play().catch(() => {});

    if (typeof navigator.mediaDevices.enumerateDevices === "function") {
      const devices = await navigator.mediaDevices.enumerateDevices().catch(() => []);
      videoDevices = devices.filter((d) => d.kind === "videoinput");
      if (switchCameraBtn) {
        switchCameraBtn.hidden = videoDevices.length < 2;
      }
      const activeTrack = qrStream.getVideoTracks()[0];
      const activeId = activeTrack && activeTrack.getSettings ? activeTrack.getSettings().deviceId : "";
      const idx = videoDevices.findIndex((d) => d.deviceId && d.deviceId === activeId);
      if (idx >= 0) {
        activeDeviceIndex = idx;
      } else if (activeDeviceIndex < 0) {
        activeDeviceIndex = 0;
      }
    }
  }

  function describeCameraError(err) {
    const name = (err && err.name) || "";
    if (name === "NotAllowedError" || name === "PermissionDeniedError") {
      return "Camera permission was blocked. Allow camera access in your browser address bar.";
    }
    if (name === "NotFoundError" || name === "DevicesNotFoundError") {
      return "No camera was detected on this device.";
    }
    if (name === "NotReadableError" || name === "TrackStartError") {
      return "Camera is currently in use by another application.";
    }
    return (err && err.message) || "Unable to access camera.";
  }

  async function startQrScanSession(preferredDeviceId = "") {
    if (!navigator.mediaDevices || typeof navigator.mediaDevices.getUserMedia !== "function") {
      showToast("Camera access requires HTTPS or localhost in this browser");
      return;
    }

    qrModal.hidden = false;
    qrScanStatus.textContent = "Starting camera…";
    qrScanActive = true;

    try {
      const [quirc] = await Promise.all([
        loadQuircWasm(),
        openCameraStream(preferredDeviceId),
      ]);
      if (!qrScanActive) {
        stopStreamTracks();
        return;
      }
      const nativeDetector =
        typeof window.BarcodeDetector === "function"
          ? new window.BarcodeDetector({ formats: ["qr_code"] })
          : null;
      qrScanStatus.textContent = "Hold an fsend QR code in front of the camera.";

      const tick = async () => {
        if (!qrScanActive) return;
        try {
          const vw = qrVideo.videoWidth || 0;
          const vh = qrVideo.videoHeight || 0;
          if (qrVideo.readyState >= 2 && vw > 0 && vh > 0 && qrCtx) {
            const maxDim = 800;
            const scale = vw > maxDim ? maxDim / vw : 1;
            const cw = Math.max(1, Math.round(vw * scale));
            const ch = Math.max(1, Math.round(vh * scale));
            if (qrCanvas.width !== cw || qrCanvas.height !== ch) {
              qrCanvas.width = cw;
              qrCanvas.height = ch;
            }
            qrCtx.drawImage(qrVideo, 0, 0, cw, ch);
            const imgData = qrCtx.getImageData(0, 0, cw, ch);
            const candidates = [];
            const quircRaw = decodeFrameWithQuirc(quirc, imgData);
            if (quircRaw) candidates.push(quircRaw);
            if (candidates.length === 0 && nativeDetector) {
              const found = await nativeDetector.detect(qrCanvas).catch(() => []);
              for (const item of found) {
                if (item && item.rawValue) candidates.push(item.rawValue);
              }
            }
            for (const rawValue of candidates) {
              const { parsed } = await callWorker("parseQR", { raw: rawValue });
              if (parsed && parsed.ok && parsed.code) {
                stopQrCamera();
                applyIncomingCodeToReceive(parsed.code, true);
                return;
              }
            }
          }
        } catch (_e) {}
        if (qrScanActive) {
          qrScanTimer = setTimeout(tick, 70);
        }
      };
      qrScanTimer = setTimeout(tick, 70);
    } catch (err) {
      stopStreamTracks();
      qrScanActive = false;
      qrScanStatus.textContent = describeCameraError(err);
    }
  }

  scanQrBtn.addEventListener("click", () => {
    startQrScanSession();
  });

  if (switchCameraBtn) {
    switchCameraBtn.addEventListener("click", () => {
      if (videoDevices.length < 2) return;
      activeDeviceIndex = (activeDeviceIndex + 1) % videoDevices.length;
      const next = videoDevices[activeDeviceIndex];
      if (next && next.deviceId) {
        startQrScanSession(next.deviceId);
      }
    });
  }

  // Bootstrap
  (async () => {
    pendingHashCode = readInitialUrlCode();
    const savedPw = localStorage.getItem(STORAGE_PW_KEY) || "";
    if (savedPw) {
      serverPwInput.value = savedPw;
      clearSavedPwBtn.hidden = false;
      await verifyAndUnlock(savedPw, true);
      return;
    }
    // Probe whether server is open (no password configured) before prompting.
    try {
      const { result } = await callWorker("checkAuth", {
        baseURL,
        serverPassword: "",
      });
      if (result && result.authenticated && !result.passwordRequired) {
        showUnlockedWorkspace();
        authPillBtn.hidden = true;
        return;
      }
    } catch (_e) {
      // Expected 401 on password-protected servers.
    }
    showLockedScreen();
  })();
})();
