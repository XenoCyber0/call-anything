#!/usr/bin/env python3
"""Call-Anything MCP server.

Exposes the corpus of VERIFIED working tool invocations.

The problem it solves: an MCP inputSchema tells an agent the SHAPE of a
call but never which arguments actually WORK. The agent has to burn
round-trips discovering that. This server hands over calls that have
already been executed successfully, with the real output as evidence.

Design constraints (deliberate):
  * stdlib only, no MCP SDK, no network, no model, no API key
  * BYOK: the agent is whatever client is talking to us
  * small surface: the whole schema costs ~800 tokens
  * refuses to serve unverified claims as if they were verified

Protocol: JSON-RPC 2.0 over stdio, per the MCP stdio transport.
"""
from __future__ import annotations

import json
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))          # tools/mcp
_TOOLS = os.path.dirname(_HERE)                            # tools
REPO_ROOT = os.path.dirname(_TOOLS)                       # repo root

sys.path.insert(0, _TOOLS)

import call_core as core          # noqa: E402
from call_profile import profile_tool  # noqa: E402
from version import __version__    # noqa: E402
CORPUS_PATH = os.environ.get(
    "CALL_ANYTHING_CORPUS", os.path.join(REPO_ROOT, "data", "calls.yaml")
)

SERVER_NAME = "call-anything"
SERVER_VERSION = __version__

# The MCP spec has the server answer with the version it will use. Clients
# pin one at initialize time and drop the connection if the answer is a
# version they do not implement, so echoing the client's own choice (when
# we speak it) is what keeps newer harnesses working against this server.
PROTOCOL_VERSION = "2024-11-05"
SUPPORTED_PROTOCOLS = ("2024-11-05", "2025-03-26", "2025-06-18")

TOOLS = [
    {
        "name": "find_call",
        "description": (
            "Find a verified working invocation of an MCP tool. Use this "
            "BEFORE calling an unfamiliar tool: it returns the exact "
            "arguments that were proven to work, plus the recorded output. "
            "Filters: server, tool, tag, query. Returns only calls that "
            "carry execution evidence."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool": {
                    "type": "string",
                    "description": "Tool name, e.g. 'inspect_binary_layout'.",
                },
                "server": {
                    "type": "string",
                    "description": "Server the tool belongs to, e.g. 'rea'.",
                },
                "tag": {
                    "type": "string",
                    "description": "Narrow by tag, e.g. 'elf' or 'setup'.",
                },
                "query": {
                    "type": "string",
                    "description": "Free-text search over summary and arguments.",
                },
                "include_unverified": {
                    "type": "boolean",
                    "description": (
                        "Also return claimed-but-unverified entries. Off by "
                        "default: unverified calls are not safe to copy."
                    ),
                },
            },
            "required": [],
        },
    },
    {
        "name": "get_call",
        "description": (
            "Get one verified call by its id or its call_id, including the "
            "full recorded evidence output."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "id": {
                    "type": "string",
                    "description": (
                        "Entry id (e.g. 'rea-list_architectures') or the "
                        "call_id hash returned by find_call."
                    ),
                }
            },
            "required": ["id"],
        },
    },
    {
        "name": "call_profile",
        "description": (
            "Compute how hard a tool is to call from its schema alone: "
            "required args, enum surfaces, guessing cost, minimal arity, "
            "difficulty. Use this to decide whether to hunt for a verified "
            "call first."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_schema": {
                    "type": "object",
                    "description": (
                        "A tools/list entry: {name, inputSchema}. Pass the "
                        "entry exactly as the server advertised it."
                    ),
                }
            },
            "required": ["tool_schema"],
        },
    },
    {
        "name": "list_tools_of",
        "description": (
            "List the tools a known server exposes, along with the number of "
            "verified calls known for each. With no server, list the servers "
            "the corpus covers. Use to find which tools have a known-good "
            "invocation."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {
                    "type": "string",
                    "description": (
                        "Server name, e.g. 'rea'. Omit to list servers."
                    ),
                }
            },
            "required": [],
        },
    },
    {
        "name": "record_call",
        "description": (
            "Record a tool invocation that you have just executed "
            "successfully, so the next agent does not have to rediscover "
            "it. Pass the arguments you used and a short excerpt of the "
            "result as evidence. This writes a proposed entry; it does not "
            "open a pull request."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "server": {"type": "string", "description": "Server name."},
                "tool": {"type": "string", "description": "Tool name."},
                "arguments": {
                    "type": "object",
                    "description": "The exact arguments that worked.",
                },
                "evidence": {
                    "type": "string",
                    "description": "Excerpt of the real result that proves it worked.",
                },
                "summary": {
                    "type": "string",
                    "description": "One line: what this call does.",
                },
                "server_version": {
                    "type": "string",
                    "description": "Version of the server the call was made against.",
                },
                "tags": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Free tags for filtering.",
                },
            },
            "required": ["server", "tool", "evidence", "summary"],
        },
    },
    {
        "name": "corpus_stats",
        "description": (
            "How much of the corpus is verified, how many servers and tools "
            "it covers, and how the entries are tagged."
        ),
        "inputSchema": {"type": "object", "properties": {}},
    },
]


# --------------------------------------------------------------------------
# helpers


def _text_result(payload: dict, is_error: bool = False) -> dict:
    return {
        "content": [
            {"type": "text", "text": json.dumps(payload, indent=2, sort_keys=True)}
        ],
        "isError": is_error,
    }


def _load() -> list[core.CallEntry]:
    """Load the corpus, reusing the parse when the file has not changed.

    Every tool call used to re-read and re-parse the whole YAML corpus. A
    page of `find_call` results cost one YAML parse per request; now only
    the first request after a write (or an edit) does. The signature is
    (path, mtime_ns, size), which changes on every atomic rewrite.
    """
    try:
        st = os.stat(CORPUS_PATH)
        signature = (st.st_mtime_ns, st.st_size)
    except OSError:
        signature = None
    if _CACHE["signature"] is not None and _CACHE["signature"] == signature:
        return _CACHE["entries"]
    entries = core.load_corpus(CORPUS_PATH)
    _CACHE["signature"] = signature
    _CACHE["entries"] = entries
    return entries


_CACHE: dict = {"signature": None, "entries": []}


def _entry_brief(e: core.CallEntry) -> dict:
    d = e.to_dict()
    # Truncate evidence in list context; get_call returns it in full.
    ev = d.get("evidence") or ""
    if len(ev) > 400:
        d["evidence"] = ev[:400] + " ...(truncated, use get_call for full)"
    return d


# --------------------------------------------------------------------------
# tool implementations


def _t_find_call(args: dict) -> dict:
    entries = _load()
    inc_unverified = bool(args.get("include_unverified"))
    hits = core.search(
        entries,
        query=args.get("query", "") or "",
        server=args.get("server", "") or "",
        tool=args.get("tool", "") or "",
        tag=args.get("tag", "") or "",
        verified_only=not inc_unverified,
    )
    return {
        "count": len(hits),
        "verified_only": not inc_unverified,
        "calls": [_entry_brief(e) for e in hits[:25]],
    }


def _t_get_call(args: dict) -> dict:
    entries = _load()
    e = core.get_entry(entries, args.get("id", ""))
    if e is None:
        # Agents often keep the `call_id` from a find_call result and have
        # no idea what the entry is called; resolving by hash turns that
        # into a hit instead of a dead end.
        e = core.find_by_call_id(entries, args.get("id", ""))
    if e is None:
        return {"error": f"no entry with id {args.get('id')!r}"}
    return e.to_dict()


def _t_call_profile(args: dict) -> dict:
    schema = args.get("tool_schema")
    if not isinstance(schema, dict):
        return {"error": "tool_schema must be an object"}
    try:
        p = profile_tool(schema)
    except Exception as exc:
        return {"error": f"could not profile tool: {exc}"}
    return p.to_dict()


def _t_list_tools_of(args: dict) -> dict:
    entries = _load()
    server = (args.get("server") or "").lower()
    by_tool: dict[str, dict] = {}
    for e in entries:
        if server and e.server.lower() != server:
            continue
        rec = by_tool.setdefault(
            e.tool,
            {"tool": e.tool, "verified_calls": 0, "claimed_calls": 0, "ids": []},
        )
        if e.is_verified:
            rec["verified_calls"] += 1
        else:
            rec["claimed_calls"] += 1
        rec["ids"].append(e.id)
    if not server:
        # No server named: report every server instead of silently
        # mixing all of their tools into one ambiguous list.
        servers: dict[str, dict] = {}
        for e in entries:
            rec = servers.setdefault(
                e.server, {"server": e.server, "tools": 0, "verified_calls": 0}
            )
            rec["tools"] = len(
                {x.tool for x in entries if x.server == e.server}
            )
            if e.is_verified:
                rec["verified_calls"] += 1
        return {
            "server": "",
            "tool_count": 0,
            "servers": sorted(servers.values(), key=lambda s: s["server"]),
            "hint": "pass `server` for the per-tool breakdown",
        }
    return {
        "server": args.get("server", ""),
        "tool_count": len(by_tool),
        "tools": sorted(by_tool.values(), key=lambda t: t["tool"]),
    }


def _t_record_call(args: dict) -> dict:
    entries = _load()
    server = args.get("server")
    tool = args.get("tool")
    evidence = args.get("evidence")
    summary = args.get("summary")
    arguments = args.get("arguments") or {}

    if not server or not tool:
        return {"error": "server and tool are required"}
    if not isinstance(arguments, dict):
        return {"error": "arguments must be a JSON object"}
    if not isinstance(evidence, str) or not evidence.strip():
        return {"error": "evidence is required: a call without a recorded "
                         "result is a claim, not a verified call"}
    if not isinstance(summary, str) or not summary.strip():
        return {"error": "summary is required"}
    try:
        json.dumps(arguments)
    except (TypeError, ValueError) as exc:
        return {"error": f"arguments are not valid JSON: {exc}"}

    existing = core.find_by_call(entries, server, tool, arguments)
    if existing is not None:
        return {
            "ok": False,
            "error": f"this exact call is already recorded as {existing.id!r}",
            "existing": _entry_brief(existing),
        }

    tags = [t.strip().lower() for t in (args.get("tags") or []) if str(t).strip()]

    eid = core.next_id(entries, server, tool)
    entry = core.CallEntry(
        id=eid,
        server=server,
        tool=tool,
        arguments=arguments,
        summary=summary.strip(),
        # Same cap as every other writer: one enormous result must not make
        # the corpus unpleasant to read or copy into an agent's context.
        evidence=evidence[:2000],
        verified_by="recorded",
        verified_at=_today(),
        server_version=args.get("server_version", "") or "",
        tags=sorted(set(tags)),
    )
    entries.append(entry)
    try:
        _write_corpus(entries)
    except Exception as exc:
        return {"error": f"could not write the corpus: {exc}"}
    index_status = _regenerate_index()
    return {
        "ok": True,
        "id": eid,
        "call_id": entry.call_id,
        "entry": _entry_brief(entry),
        "index": index_status,
        "note": "written locally. Commit and open a pull request to share it.",
    }


def _t_corpus_stats(args: dict) -> dict:
    entries = _load()
    verified = [e for e in entries if e.is_verified]
    servers: dict[str, int] = {}
    tools: set[str] = set()
    tags: dict[str, int] = {}
    for e in entries:
        # Count only VERIFIED entries per server, so this map agrees with
        # `verified_entries`. Counting claimed entries here made the two
        # disagree -- a server could appear in the map with zero verified
        # entries under it.
        if e.is_verified:
            servers[e.server] = servers.get(e.server, 0) + 1
            tools.add(f"{e.server}.{e.tool}")
        for t in e.tags:
            tags[t] = tags.get(t, 0) + 1
    return {
        "total_entries": len(entries),
        "verified_entries": len(verified),
        "claimed_entries": len(entries) - len(verified),
        "servers": servers,
        "distinct_tools": len(tools),
        "tags": tags,
        "verified_by": {
            vb: sum(1 for e in entries if e.verified_by == vb)
            for vb in core.VERIFIED_BY
        },
    }


def _today() -> str:
    import datetime
    return datetime.date.today().isoformat()


def _write_corpus(entries: list[core.CallEntry]) -> None:
    # Atomic: a crash mid-write must never truncate the corpus.
    core.dump_corpus(entries, CORPUS_PATH)
    # Force the next read to reparse even if the mtime resolution is coarse.
    _CACHE["signature"] = None
    _CACHE["entries"] = []


def _index_path() -> str:
    """Where the index for the CURRENT corpus belongs.

    The index is a view of the corpus, so it must live next to the corpus
    it describes. When the server is pointed at an alternate corpus via
    CALL_ANYTHING_CORPUS, writing the index to the repo's CALLS.md would
    inject that corpus's contents into the repository -- polluting the
    real index and breaking the CI gate for the real corpus.

    So: the default corpus indexes to the repo's CALLS.md, and any other
    corpus indexes to a CALLS.md beside itself.
    """
    import build_calls

    return build_calls.index_path_for(CORPUS_PATH)


def _regenerate_index() -> str | None:
    """Rewrite the index so the CI index check stays green.

    The corpus and the generated index are two views of the same data.
    Writing the corpus without regenerating the index leaves them
    inconsistent, and `tools/build_calls.py --check` (the CI gate) then
    fails with "index is stale" -- a self-inflicted red build caused by
    using the server as designed.

    Returns a short status string, or None if the index could not be
    rewritten (never fatal: the corpus write already succeeded).
    """
    try:
        import build_calls
        index = build_calls.regenerate_index(CORPUS_PATH)
        return f"regenerated {index}"
    except Exception as exc:  # pragma: no cover - defensive
        return f"could not regenerate index: {exc}"


HANDLERS = {
    "find_call": _t_find_call,
    "get_call": _t_get_call,
    "call_profile": _t_call_profile,
    "list_tools_of": _t_list_tools_of,
    "record_call": _t_record_call,
    "corpus_stats": _t_corpus_stats,
}


# --------------------------------------------------------------------------
# JSON-RPC plumbing


def _resp(req_id, result=None, error=None) -> dict:
    out = {"jsonrpc": "2.0", "id": req_id}
    if error is not None:
        out["error"] = error
    else:
        out["result"] = result
    return out


def _negotiate_version(params: dict) -> str:
    """Pick the protocol version to answer `initialize` with.

    A client sends the version it wants. If we speak it, echo it; if we
    do not, answer with our latest and let the client decide whether to
    continue. Answering with a hardcoded old version made newer clients
    log a protocol mismatch on every connection.
    """
    wanted = params.get("protocolVersion") if isinstance(params, dict) else None
    if isinstance(wanted, str) and wanted in SUPPORTED_PROTOCOLS:
        return wanted
    # Unknown or missing: answer with the baseline every MCP client has
    # implemented since the stdio transport shipped.
    return PROTOCOL_VERSION


def _is_request(req: dict) -> bool:
    """A JSON-RPC request has an id; a notification does not."""
    return "id" in req and req.get("id") is not None


def handle(req: dict) -> dict | None:
    """Handle one JSON-RPC message.

    Returns a response, or None when the message must not be answered
    (every notification, per the spec). Answering a notification with an
    `"id": null` error used to make strict clients log protocol errors on
    every `notifications/*` message they sent.
    """
    if not isinstance(req, dict):
        return _resp(None, error={"code": -32600, "message": "invalid request"})

    method = req.get("method")
    req_id = req.get("id")
    params = req.get("params") or {}

    if method == "initialize":
        version = _negotiate_version(params)
        return _resp(req_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "Call-Anything holds VERIFIED working invocations of MCP "
                "tools. Before calling an unfamiliar or schema-ambiguous "
                "tool, use find_call to get arguments that were proven to "
                "work. After a call succeeds, use record_call so the next "
                "agent can skip the discovery."
            ),
        })

    if method in (
        "notifications/initialized",
        "notifications/cancelled",
        "notifications/roots/list_changed",
        "notifications/progress",
    ):
        return None

    if method == "ping":
        return _resp(req_id, {})

    if method == "tools/list":
        return _resp(req_id, {"tools": TOOLS})

    if method == "tools/call":
        if not isinstance(params, dict):
            return _resp(req_id, error={
                "code": -32602, "message": "params must be an object"})
        name = params.get("name")
        args = params.get("arguments")
        if args is None:
            args = {}
        if not isinstance(args, dict):
            return _resp(req_id, result=_text_result(
                {"error": "arguments must be an object", "tool": name},
                is_error=True))
        handler = HANDLERS.get(name)
        if handler is None:
            return _resp(req_id, result=_text_result(
                {"error": f"unknown tool {name!r}",
                 "available": sorted(HANDLERS)}, is_error=True))
        # enforce required args
        schema = next((t for t in TOOLS if t["name"] == name), None)
        missing = []
        if schema:
            for req_arg in schema["inputSchema"].get("required", []):
                if req_arg not in args:
                    missing.append(req_arg)
        if missing:
            return _resp(req_id, result=_text_result(
                {"error": f"missing required argument(s): {', '.join(missing)}",
                 "tool": name}, is_error=True))
        try:
            payload = handler(args)
        except core.CorpusError as exc:
            return _resp(req_id, result=_text_result(
                {"error": str(exc), "tool": name}, is_error=True))
        except Exception as exc:
            return _resp(req_id, result=_text_result(
                {"error": f"{type(exc).__name__}: {exc}", "tool": name},
                is_error=True))
        is_err = bool(isinstance(payload, dict) and payload.get("error"))
        return _resp(req_id, result=_text_result(payload, is_error=is_err))

    if method == "resources/list":
        return _resp(req_id, {"resources": []})

    if method == "prompts/list":
        return _resp(req_id, {"prompts": []})

    if not _is_request(req):
        # An unknown notification: ignore it. Only requests get an error.
        return None

    return _resp(req_id, error={
        "code": -32601,
        "message": f"method not found: {method}",
    })


def handle_message(msg) -> dict | list | None:
    """Handle one decoded JSON value, which may be a batch."""
    if isinstance(msg, list):
        # JSON-RPC 2.0 batching. Some clients and test harnesses send a
        # batch; the server used to ignore the whole array silently.
        if not msg:
            return _resp(None, error={
                "code": -32600, "message": "empty batch"})
        out = [r for r in (handle(m) for m in msg) if r is not None]
        return out or None
    return handle(msg)


def _write(resp) -> None:
    # ensure_ascii=False keeps non-ASCII evidence readable; stdout is
    # reconfigured to UTF-8 in main() so this cannot fail on a Windows
    # console code page.
    sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] in ("--version", "-V"):
        print(f"{SERVER_NAME} {SERVER_VERSION}")
        return

    # Windows defaults stdio to the console code page, which mangles UTF-8
    # evidence and can crash on a character the corpus legitimately holds.
    for stream, kwargs in (
        (sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
        (sys.stdout, {"encoding": "utf-8", "errors": "strict"}),
    ):
        try:
            stream.reconfigure(**kwargs)
        except (AttributeError, ValueError):  # pragma: no cover - old Python
            pass

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            _write(_resp(None, error={
                "code": -32700, "message": "parse error"}))
            continue
        try:
            resp = handle_message(msg)
        except Exception as exc:  # pragma: no cover - last-resort guard
            resp = _resp(None, error={
                "code": -32603,
                "message": f"internal error: {type(exc).__name__}: {exc}",
            })
        if resp is not None:
            _write(resp)


if __name__ == "__main__":
    main()
