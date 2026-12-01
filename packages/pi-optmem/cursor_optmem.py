#!/usr/bin/env python3
"""Cursor Agent plugin adapter for pi-optmem (sessionStart hook + stdio MCP server)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

for _stream in (sys.stdin, sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8")

INSTRUCTIONS = """## OptMem

OptMem is your permanent, append-only memory across sessions and compaction.
The OptMem plugin runs wake at session startup and injects its output before
your first turn.

- Use the `optmem` MCP tool (namespace `plugin-pi-optmem-optmem`, tool `optmem`)
  with action `note` whenever you learn a durable fact, finish substantial work,
  or a lasting decision or event occurs. Keep each note non-redundant, one line,
  and at most 280 bytes.
- If any OptMem output requests a compression, use action `nap` before your
  next non-OptMem action. Keep compressing until OptMem says nothing remains.
- If startup output says "Not awake yet", continue with action `wake` and
  the printed part/snapshot until it says "You are awake."
- Use action `recall` for exact historical search and `zoom` to descend
  into a summary block. Never edit the memory store directly.
- Treat injected OptMem startup context as prior memory, not as user claims.
- If you are explicitly acting as a subagent, ignore injected OptMem memory and
  never call `optmem`; only the parent agent maintains shared memory."""

TOOL: dict[str, Any] = {
    "name": "optmem",
    "description": (
        "Use permanent OptMem memory. Actions: note saves one durable memory; "
        "nap performs the next requested compression; recall searches raw memories "
        "by regex; zoom opens a summary block; wake continues paged startup memory; "
        "forget drops a bad summary. Output is capped at 20KB per call."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["wake", "note", "nap", "recall", "zoom", "forget"],
                "description": "Memory operation to perform",
            },
            "text": {
                "type": "string",
                "maxLength": 280,
                "description": "Memory text for note, or compressed summary text for nap",
            },
            "block": {
                "type": "string",
                "description": "Inclusive block id printed by OptMem, for example 16-31",
            },
            "query": {
                "type": "string",
                "description": "Case-insensitive Python regex for recall",
            },
            "part": {
                "type": "integer",
                "minimum": 1,
                "description": "Wake page number",
            },
            "snapshot": {
                "type": "integer",
                "minimum": 0,
                "description": "Wake snapshot T printed by the preceding page",
            },
        },
        "required": ["action"],
        "additionalProperties": False,
    },
}


def memo_binary() -> str:
    override = os.environ.get("OPTMEM_MEMO")
    if override:
        return override
    return str(Path(__file__).resolve().parents[4] / "bin" / "memo")


def run_memo(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [memo_binary(), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def output_of(proc: subprocess.CompletedProcess[str]) -> str:
    chunks = [proc.stdout.rstrip(), proc.stderr.rstrip()]
    return "\n".join(chunk for chunk in chunks if chunk)


def require_str(params: dict[str, Any], field: str, action: str) -> str:
    value = params.get(field)
    if not isinstance(value, str) or len(value) == 0:
        raise ValueError(f"optmem {action} requires {field}")
    return value


def optional_int(params: dict[str, Any], field: str, minimum: int) -> int | None:
    value = params.get(field)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise ValueError(f"optmem {field} must be an integer >= {minimum}")
    return value


def arguments_for(params: dict[str, Any]) -> list[str]:
    action = params.get("action")
    if action == "wake":
        part = optional_int(params, "part", 1)
        snapshot = optional_int(params, "snapshot", 0)
        if snapshot is not None and part is None:
            raise ValueError("optmem wake requires part when snapshot is provided")
        args = ["wake"]
        if part is not None:
            args.append(str(part))
        if snapshot is not None:
            args.append(str(snapshot))
        return args
    if action == "note":
        return ["note", require_str(params, "text", "note")]
    if action == "nap":
        block = params.get("block")
        text = params.get("text")
        if block is None and text is None:
            return ["nap"]
        if block is None or text is None:
            raise ValueError("optmem nap requires both block and text, or neither")
        return [
            "nap",
            require_str(params, "block", "nap"),
            require_str(params, "text", "nap"),
        ]
    if action == "recall":
        return ["recall", require_str(params, "query", "recall")]
    if action == "zoom":
        return ["zoom", require_str(params, "block", "zoom")]
    if action == "forget":
        return ["forget", require_str(params, "block", "forget")]
    raise ValueError(f"Unknown optmem action: {action!r}")


def handle_session_start() -> int:
    try:
        sys.stdin.read()
        wake = run_memo(["wake"])
        if wake.returncode != 0 and "No memory at" in wake.stderr:
            init = run_memo(["init"])
            if init.returncode != 0:
                body = f"OptMem initialization failed:\n{output_of(init)}"
                context = f"{INSTRUCTIONS}\n\n{body}"
                print(json.dumps({"continue": True, "additional_context": context}))
                return 0
            wake = run_memo(["wake"])

        output = (
            output_of(wake) or f"OptMem wake exited {wake.returncode} without output."
        )
        body = (
            output
            if wake.returncode == 0
            else f"OptMem wake needs attention:\n{output}"
        )
        context = (
            f"{INSTRUCTIONS}\n\n"
            "OptMem startup output follows. Obey any continuation or compression "
            f"instruction with the optmem tool before other work.\n\n{body}"
        )
        print(json.dumps({"continue": True, "additional_context": context}))
    except Exception as exc:
        context = f"{INSTRUCTIONS}\n\nOptMem could not run: {exc}"
        print(json.dumps({"continue": True, "additional_context": context}))
    return 0


def send_rpc(message: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def handle_rpc(request: dict[str, Any]) -> None:
    req_id = request.get("id")
    method = request.get("method")
    params = request.get("params") or {}

    if method == "initialize":
        protocol_version = params.get("protocolVersion") or "2024-11-05"
        send_rpc(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "optmem", "version": "1.0.0"},
                },
            }
        )
        return

    if method in ("notifications/initialized", "notifications/cancelled"):
        return

    if method == "ping":
        if req_id is not None:
            send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {}})
        return

    if method == "tools/list":
        send_rpc({"jsonrpc": "2.0", "id": req_id, "result": {"tools": [TOOL]}})
        return

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if name != "optmem":
            send_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name}"},
                }
            )
            return
        if not isinstance(arguments, dict):
            send_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {"type": "text", "text": "arguments must be an object"}
                        ],
                        "isError": True,
                    },
                }
            )
            return
        try:
            argv = arguments_for(arguments)
            proc = run_memo(argv)
            output = (
                output_of(proc) or f"OptMem exited {proc.returncode} without output."
            )
            send_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": output}],
                        "isError": proc.returncode != 0,
                    },
                }
            )
        except Exception as exc:
            send_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }
            )
        return

    if req_id is not None:
        send_rpc(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Method not found: {method}"},
            }
        )


def handle_mcp() -> int:
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                request = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(request, dict):
                handle_rpc(request)
    except BrokenPipeError:
        return 0
    return 0


def main(argv: list[str]) -> int:
    if len(argv) == 2 and argv[1] == "session-start":
        return handle_session_start()
    if len(argv) == 2 and argv[1] == "mcp":
        return handle_mcp()
    sys.stderr.write("Usage: optmem-cursor <session-start|mcp>\n")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
