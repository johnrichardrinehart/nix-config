"use strict";

// POSIX virtual filesystem for Go's GOOS=js GOARCH=wasm runtime (syscall/fs_js.go).
// - Send sources (/send/...) stream slices lazily from browser File/Blob handles
//   via blob.slice(pos, pos + length).arrayBuffer() with zero full-file RAM buffering.
// - Receive outputs (/recv/...) write directly to Origin-Private File System (OPFS)
//   FileSystemSyncAccessHandle on disk when available in a Dedicated Web Worker,
//   falling back seamlessly to amortized O(N) growable Uint8Array buffers.

(() => {
  const S_IFMT = 0o170000;
  const S_IFREG = 0o100000;
  const S_IFDIR = 0o040000;
  const S_IFLNK = 0o120000;

  const O_RDONLY = 0;
  const O_WRONLY = 1;
  const O_RDWR = 2;
  const O_CREAT = 64;
  const O_EXCL = 128;
  const O_TRUNC = 512;
  const O_APPEND = 1024;
  const O_DIRECTORY = 65536;

  function fsErr(code, msg) {
    const err = new Error(msg || code);
    err.code = code;
    return err;
  }

  function normalizePath(p) {
    if (typeof p !== "string" || p.length === 0) {
      return "/";
    }
    const raw = p.startsWith("/") ? p : "/" + p;
    const parts = raw.split("/");
    const stack = [];
    for (const seg of parts) {
      if (!seg || seg === ".") continue;
      if (seg === "..") {
        stack.pop();
      } else {
        stack.push(seg);
      }
    }
    return "/" + stack.join("/");
  }

  function splitParent(normPath) {
    if (normPath === "/") {
      return { parent: null, name: "" };
    }
    const idx = normPath.lastIndexOf("/");
    return {
      parent: idx === 0 ? "/" : normPath.slice(0, idx),
      name: normPath.slice(idx + 1),
    };
  }

  function createFsendVFS() {
    let nextIno = 1;
    let nextFd = 10;
    let cwd = "/";
    let opfsRoot = null;
    let opfsSeq = 1;
    const decoder = new TextDecoder("utf-8");
    let consoleBuf = "";

    const nodes = new Map();
    const fds = new Map();

    function makeDirNode(perm = 0o755) {
      const now = Date.now();
      return {
        kind: "dir",
        ino: nextIno++,
        mode: S_IFDIR | (perm & 0o777),
        mtimeMs: now,
        atimeMs: now,
        ctimeMs: now,
        children: new Set(),
      };
    }

    function makeMemFileNode(perm = 0o644, initialBytes = null) {
      const now = Date.now();
      const cap = initialBytes ? Math.max(initialBytes.byteLength, 256) : 4096;
      const buf = new Uint8Array(cap);
      let size = 0;
      if (initialBytes) {
        buf.set(initialBytes, 0);
        size = initialBytes.byteLength;
      }
      return {
        kind: "mem",
        ino: nextIno++,
        mode: S_IFREG | (perm & 0o777),
        mtimeMs: now,
        atimeMs: now,
        ctimeMs: now,
        buf,
        size,
      };
    }

    function makeBlobFileNode(blob, mtimeMs, perm = 0o444) {
      const ts = Number.isFinite(mtimeMs) && mtimeMs > 0 ? mtimeMs : Date.now();
      return {
        kind: "blob",
        ino: nextIno++,
        mode: S_IFREG | (perm & 0o777),
        mtimeMs: ts,
        atimeMs: ts,
        ctimeMs: ts,
        blob,
        size: blob.size,
      };
    }

    function makeOpfsFileNode(opfsName, fileHandle, syncHandle, perm = 0o644) {
      const now = Date.now();
      return {
        kind: "opfs",
        ino: nextIno++,
        mode: S_IFREG | (perm & 0o777),
        mtimeMs: now,
        atimeMs: now,
        ctimeMs: now,
        opfsName,
        fileHandle,
        syncHandle,
        size: 0,
      };
    }

    nodes.set("/", makeDirNode(0o755));

    function mkdirpSync(dirPath, perm = 0o755) {
      const norm = normalizePath(dirPath);
      if (norm === "/") return;
      const parts = norm.slice(1).split("/");
      let cur = "";
      for (const part of parts) {
        const parent = cur === "" ? "/" : cur;
        cur += "/" + part;
        const existing = nodes.get(cur);
        if (!existing) {
          const pNode = nodes.get(parent);
          if (!pNode || pNode.kind !== "dir") {
            throw fsErr("ENOTDIR", parent);
          }
          nodes.set(cur, makeDirNode(perm));
          pNode.children.add(part);
        } else if (existing.kind !== "dir") {
          throw fsErr("ENOTDIR", cur);
        }
      }
    }

    mkdirpSync("/tmp", 0o777);
    mkdirpSync("/send", 0o755);
    mkdirpSync("/recv", 0o755);
    mkdirpSync("/home/web/config", 0o700);
    mkdirpSync("/home/web/cache", 0o700);

    function statForNode(node) {
      const size = node.kind === "dir" ? 4096 : node.size;
      const mode = node.mode;
      return {
        dev: 1,
        ino: node.ino,
        mode,
        nlink: 1,
        uid: 0,
        gid: 0,
        rdev: 0,
        size,
        blksize: 65536,
        blocks: Math.ceil(size / 512),
        atimeMs: node.atimeMs,
        mtimeMs: node.mtimeMs,
        ctimeMs: node.ctimeMs,
        isDirectory() {
          return (mode & S_IFMT) === S_IFDIR;
        },
        isSymbolicLink() {
          return (mode & S_IFMT) === S_IFLNK;
        },
      };
    }

    async function initOPFS() {
      if (
        typeof navigator !== "undefined" &&
        navigator.storage &&
        typeof navigator.storage.getDirectory === "function"
      ) {
        try {
          const root = await navigator.storage.getDirectory();
          const scratch = await root.getDirectoryHandle("fsend-scratch", { create: true });
          // Verify synchronous access handle availability (Dedicated Web Worker).
          const probeHandle = await scratch.getFileHandle(".probe", { create: true });
          if (typeof probeHandle.createSyncAccessHandle === "function") {
            const sh = await probeHandle.createSyncAccessHandle();
            sh.close();
            await scratch.removeEntry(".probe").catch(() => {});
            opfsRoot = scratch;
            await clearOPFSScratch();
          }
        } catch (_e) {
          opfsRoot = null;
        }
      }
    }

    async function clearOPFSScratch() {
      if (!opfsRoot) return;
      try {
        const names = [];
        for await (const [name] of opfsRoot.entries()) {
          names.push(name);
        }
        for (const name of names) {
          await opfsRoot.removeEntry(name, { recursive: true }).catch(() => {});
        }
      } catch (_e) {
        // Ignore cleanup errors on older OPFS implementations.
      }
    }

    async function createBackingFileNode(normPath, perm) {
      if (opfsRoot && normPath.startsWith("/recv/")) {
        try {
          const opfsName = "f-" + Date.now() + "-" + opfsSeq++;
          const fh = await opfsRoot.getFileHandle(opfsName, { create: true });
          const sh = await fh.createSyncAccessHandle();
          sh.truncate(0);
          return makeOpfsFileNode(opfsName, fh, sh, perm);
        } catch (_e) {
          // Fall back to growable memory file if OPFS quota or lock fails.
        }
      }
      return makeMemFileNode(perm);
    }

    function releaseNodeBacking(node) {
      if (!node || node.kind !== "opfs") return;
      try {
        if (node.syncHandle) {
          node.syncHandle.close();
          node.syncHandle = null;
        }
      } catch (_e) {}
      if (opfsRoot && node.opfsName) {
        const name = node.opfsName;
        node.opfsName = null;
        opfsRoot.removeEntry(name).catch(() => {});
      }
    }

    function clearSubtree(rootPath) {
      const prefix = normalizePath(rootPath);
      const toDelete = [];
      for (const [p, node] of nodes.entries()) {
        if (p !== prefix && p.startsWith(prefix + "/")) {
          toDelete.push([p, node]);
        }
      }
      for (const [p, node] of toDelete) {
        releaseNodeBacking(node);
        nodes.delete(p);
      }
      const rootNode = nodes.get(prefix);
      if (rootNode && rootNode.kind === "dir") {
        rootNode.children.clear();
      } else {
        mkdirpSync(prefix, 0o755);
      }
    }

    function sanitizeUploadRelPath(rawName) {
      const cleaned = String(rawName || "file")
        .replace(/\\/g, "/")
        .split("/")
        .map((s) => s.trim())
        .filter((s) => s && s !== "." && s !== "..");
      return cleaned.length > 0 ? cleaned.join("/") : "file";
    }

    function mountSendFiles(fileEntries) {
      clearSubtree("/send");
      const mountedPaths = [];
      const topRoots = new Set();
      const usedPaths = new Set();

      for (const item of fileEntries) {
        const blob = item.file || item.blob || item;
        const rawRel = item.relativePath || item.webkitRelativePath || item.name || "file";
        let rel = sanitizeUploadRelPath(rawRel);
        if (usedPaths.has(rel)) {
          const dot = rel.lastIndexOf(".");
          const stem = dot > 0 ? rel.slice(0, dot) : rel;
          const ext = dot > 0 ? rel.slice(dot) : "";
          let n = 1;
          while (usedPaths.has(`${stem} (${n})${ext}`)) {
            n++;
          }
          rel = `${stem} (${n})${ext}`;
        }
        usedPaths.add(rel);

        const fullPath = normalizePath("/send/" + rel);
        const { parent, name } = splitParent(fullPath);
        mkdirpSync(parent, 0o755);
        const pNode = nodes.get(parent);
        const mtimeMs = Number(blob.lastModified) || Date.now();
        nodes.set(fullPath, makeBlobFileNode(blob, mtimeMs, 0o444));
        pNode.children.add(name);

        const firstSeg = rel.split("/")[0];
        const rootArg = "/send/" + firstSeg;
        if (!topRoots.has(rootArg)) {
          topRoots.add(rootArg);
          mountedPaths.push(rootArg);
        }
      }
      return mountedPaths;
    }

    async function exportReceivedFile(vfsPath) {
      const norm = normalizePath(vfsPath);
      const node = nodes.get(norm);
      if (!node || node.kind === "dir") {
        throw new Error(`Missing received file: ${norm}`);
      }
      const relName = norm.startsWith("/recv/") ? norm.slice("/recv/".length) : splitParent(norm).name;
      if (node.kind === "opfs") {
        if (node.syncHandle) {
          node.syncHandle.flush();
          node.syncHandle.close();
          node.syncHandle = null;
        }
        const diskFile = await node.fileHandle.getFile();
        // Detach files <= 64 MiB into immutable memory Blobs so browser download
        // managers never hit ERR_FILE_NOT_FOUND on OPFS handle lifecycle transitions;
        // larger files keep streaming directly from the retained OPFS file on disk.
        if (diskFile.size <= 64 * 1024 * 1024) {
          const buf = await diskFile.arrayBuffer();
          return {
            name: relName,
            size: buf.byteLength,
            blob: new Blob([buf], { type: "application/octet-stream" }),
          };
        }
        return {
          name: relName,
          size: diskFile.size,
          blob: diskFile,
        };
      }
      if (node.kind === "blob") {
        return {
          name: relName,
          size: node.blob.size,
          blob: node.blob,
        };
      }
      const copy = node.buf.slice(0, node.size);
      return {
        name: relName,
        size: node.size,
        blob: new Blob([copy], { type: "application/octet-stream" }),
        bytes: copy,
      };
    }

    function ensureMemCapacity(node, needed) {
      if (needed <= node.buf.byteLength) return;
      let nextCap = Math.max(4096, node.buf.byteLength);
      while (nextCap < needed) {
        nextCap *= 2;
      }
      const grown = new Uint8Array(nextCap);
      grown.set(node.buf.subarray(0, node.size), 0);
      node.buf = grown;
    }

    function truncateNode(node, length) {
      if (node.kind === "dir") {
        throw fsErr("EISDIR");
      }
      if (node.kind === "blob") {
        throw fsErr("EACCES");
      }
      const targetLen = Math.max(0, Number(length) || 0);
      if (node.kind === "opfs") {
        if (!node.syncHandle) throw fsErr("EBADF");
        node.syncHandle.truncate(targetLen);
        node.size = targetLen;
      } else {
        ensureMemCapacity(node, targetLen);
        if (targetLen > node.size) {
          node.buf.fill(0, node.size, targetLen);
        }
        node.size = targetLen;
      }
      node.mtimeMs = Date.now();
    }

    const fsObject = {
      constants: {
        O_RDONLY,
        O_WRONLY,
        O_RDWR,
        O_CREAT,
        O_EXCL,
        O_TRUNC,
        O_APPEND,
        O_DIRECTORY,
      },

      writeSync(fd, buf) {
        if (fd === 1 || fd === 2) {
          consoleBuf += decoder.decode(buf);
          const nl = consoleBuf.lastIndexOf("\n");
          if (nl !== -1) {
            const line = consoleBuf.slice(0, nl);
            consoleBuf = consoleBuf.slice(nl + 1);
            if (fd === 2) {
              console.warn(line);
            } else {
              console.log(line);
            }
          }
          return buf.byteLength;
        }
        throw fsErr("ENOSYS");
      },

      open(rawPath, flags, mode, cb) {
        (async () => {
          const norm = normalizePath(rawPath);
          let node = nodes.get(norm);
          const creating = (flags & O_CREAT) !== 0;
          const excl = (flags & O_EXCL) !== 0;
          const trunc = (flags & O_TRUNC) !== 0;
          const wantDir = (flags & O_DIRECTORY) !== 0;
          const writable = (flags & (O_WRONLY | O_RDWR)) !== 0;

          if (node && creating && excl) {
            throw fsErr("EEXIST", norm);
          }
          if (!node) {
            if (!creating) {
              throw fsErr("ENOENT", norm);
            }
            const { parent, name } = splitParent(norm);
            const pNode = nodes.get(parent);
            if (!pNode) throw fsErr("ENOENT", parent);
            if (pNode.kind !== "dir") throw fsErr("ENOTDIR", parent);
            node = await createBackingFileNode(norm, mode || 0o644);
            nodes.set(norm, node);
            pNode.children.add(name);
            pNode.mtimeMs = Date.now();
          } else {
            if (wantDir && node.kind !== "dir") {
              throw fsErr("ENOTDIR", norm);
            }
            if (writable && node.kind === "dir") {
              throw fsErr("EISDIR", norm);
            }
            if (trunc && writable) {
              truncateNode(node, 0);
            }
          }

          const fd = nextFd++;
          fds.set(fd, {
            path: norm,
            node,
            flags,
            pos: 0,
          });
          return fd;
        })().then(
          (fd) => cb(null, fd),
          (err) => cb(err.code ? err : fsErr("EIO", err.message))
        );
      },

      close(fd, cb) {
        const entry = fds.get(fd);
        if (!entry) {
          cb(fsErr("EBADF"));
          return;
        }
        if (entry.node && entry.node.kind === "opfs" && entry.node.syncHandle) {
          try {
            entry.node.syncHandle.flush();
          } catch (_e) {}
        }
        fds.delete(fd);
        cb(null);
      },

      stat(rawPath, cb) {
        const node = nodes.get(normalizePath(rawPath));
        if (!node) {
          cb(fsErr("ENOENT", rawPath));
          return;
        }
        cb(null, statForNode(node));
      },

      lstat(rawPath, cb) {
        this.stat(rawPath, cb);
      },

      fstat(fd, cb) {
        const entry = fds.get(fd);
        if (!entry) {
          cb(fsErr("EBADF"));
          return;
        }
        cb(null, statForNode(entry.node));
      },

      readdir(rawPath, cb) {
        const node = nodes.get(normalizePath(rawPath));
        if (!node) {
          cb(fsErr("ENOENT", rawPath));
          return;
        }
        if (node.kind !== "dir") {
          cb(fsErr("ENOTDIR", rawPath));
          return;
        }
        cb(null, Array.from(node.children));
      },

      mkdir(rawPath, perm, cb) {
        const norm = normalizePath(rawPath);
        if (nodes.has(norm)) {
          cb(fsErr("EEXIST", norm));
          return;
        }
        const { parent, name } = splitParent(norm);
        const pNode = nodes.get(parent);
        if (!pNode) {
          cb(fsErr("ENOENT", parent));
          return;
        }
        if (pNode.kind !== "dir") {
          cb(fsErr("ENOTDIR", parent));
          return;
        }
        nodes.set(norm, makeDirNode(perm || 0o755));
        pNode.children.add(name);
        pNode.mtimeMs = Date.now();
        cb(null);
      },

      rmdir(rawPath, cb) {
        const norm = normalizePath(rawPath);
        if (norm === "/") {
          cb(fsErr("EBUSY", norm));
          return;
        }
        const node = nodes.get(norm);
        if (!node) {
          cb(fsErr("ENOENT", norm));
          return;
        }
        if (node.kind !== "dir") {
          cb(fsErr("ENOTDIR", norm));
          return;
        }
        if (node.children.size > 0) {
          cb(fsErr("ENOTEMPTY", norm));
          return;
        }
        const { parent, name } = splitParent(norm);
        const pNode = nodes.get(parent);
        if (pNode) pNode.children.delete(name);
        nodes.delete(norm);
        cb(null);
      },

      unlink(rawPath, cb) {
        const norm = normalizePath(rawPath);
        const node = nodes.get(norm);
        if (!node) {
          cb(fsErr("ENOENT", norm));
          return;
        }
        if (node.kind === "dir") {
          cb(fsErr("EISDIR", norm));
          return;
        }
        const { parent, name } = splitParent(norm);
        const pNode = nodes.get(parent);
        if (pNode) pNode.children.delete(name);
        releaseNodeBacking(node);
        nodes.delete(norm);
        cb(null);
      },

      rename(fromRaw, toRaw, cb) {
        const from = normalizePath(fromRaw);
        const to = normalizePath(toRaw);
        if (from === to) {
          cb(null);
          return;
        }
        const srcNode = nodes.get(from);
        if (!srcNode) {
          cb(fsErr("ENOENT", from));
          return;
        }
        const { parent: dstParent, name: dstName } = splitParent(to);
        const dstParentNode = nodes.get(dstParent);
        if (!dstParentNode) {
          cb(fsErr("ENOENT", dstParent));
          return;
        }
        if (dstParentNode.kind !== "dir") {
          cb(fsErr("ENOTDIR", dstParent));
          return;
        }
        const existingDst = nodes.get(to);
        if (existingDst) {
          if (existingDst.kind === "dir") {
            if (srcNode.kind !== "dir" || existingDst.children.size > 0) {
              cb(fsErr("EISDIR", to));
              return;
            }
          } else if (srcNode.kind === "dir") {
            cb(fsErr("ENOTDIR", to));
            return;
          }
          releaseNodeBacking(existingDst);
        }
        const { parent: srcParent, name: srcName } = splitParent(from);
        const srcParentNode = nodes.get(srcParent);
        if (srcParentNode) srcParentNode.children.delete(srcName);

        nodes.delete(from);
        nodes.set(to, srcNode);
        dstParentNode.children.add(dstName);
        if (srcNode.kind === "dir") {
          const prefix = from + "/";
          const moved = [];
          for (const [k, v] of nodes.entries()) {
            if (k.startsWith(prefix)) {
              moved.push([k, v]);
            }
          }
          for (const [k, v] of moved) {
            nodes.delete(k);
            nodes.set(to + k.slice(from.length), v);
          }
        }
        for (const fdEntry of fds.values()) {
          if (fdEntry.node === srcNode) {
            fdEntry.path = to;
          }
        }
        cb(null);
      },

      read(fd, buffer, offset, length, position, cb) {
        const entry = fds.get(fd);
        if (!entry) {
          cb(fsErr("EBADF"));
          return;
        }
        const node = entry.node;
        if (node.kind === "dir") {
          cb(fsErr("EISDIR"));
          return;
        }
        const readPos = position === null || position === undefined ? entry.pos : Number(position);
        if (readPos >= node.size || length <= 0) {
          cb(null, 0);
          return;
        }
        const avail = Math.min(length, node.size - readPos);
        if (node.kind === "blob") {
          node.blob
            .slice(readPos, readPos + avail)
            .arrayBuffer()
            .then(
              (ab) => {
                const chunk = new Uint8Array(ab);
                buffer.set(chunk, offset);
                if (position === null || position === undefined) {
                  entry.pos += chunk.byteLength;
                }
                cb(null, chunk.byteLength);
              },
              (err) => cb(fsErr("EIO", err ? err.message : "blob read failed"))
            );
          return;
        }
        if (node.kind === "opfs") {
          try {
            const target = buffer.subarray(offset, offset + avail);
            const n = node.syncHandle.read(target, { at: readPos });
            if (position === null || position === undefined) {
              entry.pos += n;
            }
            cb(null, n);
          } catch (err) {
            cb(fsErr("EIO", err.message));
          }
          return;
        }
        buffer.set(node.buf.subarray(readPos, readPos + avail), offset);
        if (position === null || position === undefined) {
          entry.pos += avail;
        }
        cb(null, avail);
      },

      write(fd, buffer, offset, length, position, cb) {
        if (fd === 1 || fd === 2) {
          const n = this.writeSync(fd, buffer.subarray(offset, offset + length));
          cb(null, n);
          return;
        }
        const entry = fds.get(fd);
        if (!entry) {
          cb(fsErr("EBADF"));
          return;
        }
        const node = entry.node;
        if (node.kind === "dir") {
          cb(fsErr("EISDIR"));
          return;
        }
        if (node.kind === "blob" || (entry.flags & (O_WRONLY | O_RDWR)) === 0) {
          cb(fsErr("EBADF"));
          return;
        }
        let writePos;
        if ((entry.flags & O_APPEND) !== 0 && (position === null || position === undefined)) {
          writePos = node.size;
        } else if (position === null || position === undefined) {
          writePos = entry.pos;
        } else {
          writePos = Number(position);
        }
        const slice = buffer.subarray(offset, offset + length);
        if (node.kind === "opfs") {
          try {
            const n = node.syncHandle.write(slice, { at: writePos });
            if (writePos + n > node.size) {
              node.size = writePos + n;
            }
            if (position === null || position === undefined) {
              entry.pos = writePos + n;
            }
            node.mtimeMs = Date.now();
            cb(null, n);
          } catch (err) {
            cb(fsErr("ENOSPC", err.message));
          }
          return;
        }
        const endPos = writePos + slice.byteLength;
        ensureMemCapacity(node, endPos);
        if (writePos > node.size) {
          node.buf.fill(0, node.size, writePos);
        }
        node.buf.set(slice, writePos);
        if (endPos > node.size) {
          node.size = endPos;
        }
        if (position === null || position === undefined) {
          entry.pos = endPos;
        }
        node.mtimeMs = Date.now();
        cb(null, slice.byteLength);
      },

      fsync(_fd, cb) {
        cb(null);
      },

      chmod(rawPath, mode, cb) {
        const node = nodes.get(normalizePath(rawPath));
        if (!node) {
          cb(fsErr("ENOENT", rawPath));
          return;
        }
        node.mode = (node.mode & S_IFMT) | (mode & 0o777);
        cb(null);
      },

      fchmod(fd, mode, cb) {
        const entry = fds.get(fd);
        if (!entry) {
          cb(fsErr("EBADF"));
          return;
        }
        entry.node.mode = (entry.node.mode & S_IFMT) | (mode & 0o777);
        cb(null);
      },

      chown(_path, _uid, _gid, cb) {
        cb(null);
      },

      fchown(_fd, _uid, _gid, cb) {
        cb(null);
      },

      lchown(_path, _uid, _gid, cb) {
        cb(null);
      },

      utimes(rawPath, atimeSec, mtimeSec, cb) {
        const node = nodes.get(normalizePath(rawPath));
        if (!node) {
          cb(fsErr("ENOENT", rawPath));
          return;
        }
        node.atimeMs = Number(atimeSec) * 1000;
        node.mtimeMs = Number(mtimeSec) * 1000;
        cb(null);
      },

      truncate(rawPath, length, cb) {
        const node = nodes.get(normalizePath(rawPath));
        if (!node) {
          cb(fsErr("ENOENT", rawPath));
          return;
        }
        try {
          truncateNode(node, length);
          cb(null);
        } catch (err) {
          cb(err);
        }
      },

      ftruncate(fd, length, cb) {
        const entry = fds.get(fd);
        if (!entry) {
          cb(fsErr("EBADF"));
          return;
        }
        try {
          truncateNode(entry.node, length);
          cb(null);
        } catch (err) {
          cb(err);
        }
      },

      readlink(_path, cb) {
        cb(fsErr("EINVAL"));
      },

      symlink(_target, _linkPath, cb) {
        cb(fsErr("ENOSYS"));
      },

      link(_existingPath, _newPath, cb) {
        cb(fsErr("ENOSYS"));
      },
    };

    const processObject = {
      getuid() {
        return 1000;
      },
      getgid() {
        return 1000;
      },
      geteuid() {
        return 1000;
      },
      getegid() {
        return 1000;
      },
      getgroups() {
        return [1000];
      },
      pid: 1,
      ppid: 0,
      umask() {
        return 0o022;
      },
      cwd() {
        return cwd;
      },
      chdir(p) {
        const norm = normalizePath(p);
        const node = nodes.get(norm);
        if (!node) throw fsErr("ENOENT", norm);
        if (node.kind !== "dir") throw fsErr("ENOTDIR", norm);
        cwd = norm;
      },
    };

    const pathObject = {
      resolve(...segments) {
        let joined = "";
        for (let i = segments.length - 1; i >= 0; i--) {
          const s = segments[i];
          if (!s) continue;
          joined = joined ? s + "/" + joined : s;
          if (s.startsWith("/")) break;
        }
        if (!joined.startsWith("/")) {
          joined = cwd + "/" + joined;
        }
        return normalizePath(joined);
      },
    };

    return {
      fs: fsObject,
      process: processObject,
      path: pathObject,
      initOPFS,
      clearSubtree,
      mountSendFiles,
      exportReceivedFile,
    };
  }

  globalThis.__createFsendVFS = createFsendVFS;
})();
