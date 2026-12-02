#!/usr/bin/env python3
"""Seed the corpus by ACTUALLY EXECUTING calls against a real MCP server.

Nothing enters the corpus without a real recorded result. This is the
whole point: an entry exists only because a call was made and worked.

    python3 tools/seed_from_server.py --server rea \
        --cmd "node /path/to/rea/scripts/rea.mjs mcp" \
        --call list_architectures \
        --call list_documents
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import queue
import shlex
import subprocess
import sys
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))

import call_core as core  # noqa: E402
from version import __version__  # noqa: E402

# A server that never answers used to hang the caller forever, because a
# bare `readline()` has no timeout. 30s is generous for a local stdio
# server and short enough that CI fails instead of stalling.
DEFAULT_TIMEOUT = 30.0


def split_command(text: str) -> list[str]:
    """Split a `--cmd` string into argv, on POSIX and Windows alike.

    `text.split()` broke every quoted path, which is the normal way to
    spawn a server on Windows:

        --cmd "\"C:\\Program Files\\nodejs\\node.exe\" dist/index.js mcp"

    POSIX mode handles backslashes as escapes, which mangles Windows
    paths, so the two platforms are handled separately. In non-POSIX mode
    shlex keeps the surrounding quotes; they are stripped here because
    subprocess wants the raw path.
    """
    if not text or not text.strip():
        return []
    if os.name != "nt":
        return shlex.split(text)
    argv = shlex.split(text, posix=False)
    out = []
    for token in argv:
        if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
            token = token[1:-1]
        out.append(token)
    return out


class MCPError(RuntimeError):
    """The server could not be started, or it went away mid-request."""


class MCPTimeout(MCPError):
    """The server did not answer within the timeout."""


def resolve_command(cmd: list[str]) -> list[str]:
    """Make a command runnable on Windows.

    On Windows, `npx`, `npm` and friends are `.cmd` shims. `subprocess`
    with a list argument and no `shell=True` does not look for PATHEXT, so
    spawning them raises FileNotFoundError even though the command is
    installed and on PATH.

    The fix is to resolve the executable to its real path, appending the
    PATHEXT extension when needed. On POSIX this is a no-op.
    """
    if not cmd:
        return cmd
    exe = cmd[0]
    if os.name != "nt":
        return cmd

    # Already an explicit path to a file that exists -- leave it alone.
    if os.path.isfile(exe):
        return cmd

    # Resolve against PATH, honouring PATHEXT.
    #
    # Extensions are tried in PATHEXT order *within each directory*. The
    # first version kept a single global `seen` set across directories, so
    # after the first directory the bare (no-extension) candidate was never
    # tried again -- a command that only existed later on PATH resolved to
    # whatever matched in an earlier directory, or not at all.
    path_env = os.environ.get("PATH", "")
    pathext = os.environ.get("PATHEXT", "")
    exts = [""]
    for ext in pathext.split(os.pathsep):
        ext = ext.strip().lower()
        if ext and ext not in exts:
            exts.append(ext)
    for directory in path_env.split(os.pathsep):
        if not directory:
            continue
        for ext in exts:
            candidate = os.path.join(directory, exe + ext)
            if os.path.isfile(candidate):
                return [candidate] + list(cmd[1:])

    return cmd


class MCPClient:
    """Minimal MCP stdio client with a hard timeout on every request.

    stdout is drained by a background thread into a queue, so a request can
    wait with a deadline instead of blocking in `readline()` forever. This
    is what keeps one hung tool from wedging the harness and the CI job
    that runs it.

    stderr is drained too, into a rolling buffer, instead of being sent to
    DEVNULL: when a server dies at startup, its traceback is the only
    useful diagnostic, and it used to be thrown away.
    """

    def __init__(
        self,
        cmd: list[str],
        timeout: float = DEFAULT_TIMEOUT,
        capture_stderr: bool = True,
    ):
        self.timeout = float(timeout) if timeout else DEFAULT_TIMEOUT
        self._id = 0
        self._closed = False
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=40)
        try:
            self.proc = subprocess.Popen(
                resolve_command(list(cmd)),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if capture_stderr else subprocess.DEVNULL,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except (FileNotFoundError, NotADirectoryError, PermissionError) as exc:
            raise MCPError(f"could not start {cmd[0]!r}: {exc}") from exc
        self._lines: "queue.Queue[str | None]" = queue.Queue()
        self._out_thread = threading.Thread(
            target=self._pump_stdout, name="mcp-stdout", daemon=True
        )
        self._err_thread = None
        if capture_stderr:
            self._err_thread = threading.Thread(
                target=self._pump_stderr, name="mcp-stderr", daemon=True
            )
            self._err_thread.start()
        self._out_thread.start()

    # -- plumbing ------------------------------------------------------

    def _pump_stdout(self) -> None:
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._lines.put(line)
        except Exception:  # pragma: no cover - defensive
            pass
        finally:
            self._lines.put(None)

    def _pump_stderr(self) -> None:
        try:
            assert self.proc.stderr is not None
            for line in self.proc.stderr:
                line = line.rstrip()
                if line:
                    self._stderr_tail.append(line)
        except Exception:  # pragma: no cover - defensive
            pass

    def stderr_tail(self, n: int = 3) -> list[str]:
        """The last few lines the server wrote to stderr."""
        return list(self._stderr_tail)[-n:]

    def _diagnostics(self) -> str:
        tail = self.stderr_tail()
        return ("stderr: " + " | ".join(tail)) if tail else "no stderr output"

    def _send(self, obj: dict) -> None:
        if self.proc.stdin is None:
            raise MCPError("server stdin is closed")
        if self.proc.poll() is not None:
            raise MCPError(
                f"server exited with code {self.proc.returncode} "
                f"({self._diagnostics()})"
            )
        try:
            self.proc.stdin.write(json.dumps(obj) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, ValueError, OSError) as exc:
            raise MCPError(
                f"could not write to server ({self._diagnostics()}): {exc}"
            ) from exc

    def _read(self, deadline: float):
        """Return the next parsed JSON message, or raise on timeout/EOF."""
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MCPTimeout(
                    f"no reply within {self.timeout:g}s "
                    f"({self._diagnostics()})"
                )
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise MCPTimeout(
                    f"no reply within {self.timeout:g}s "
                    f"({self._diagnostics()})"
                )
            if line is None:
                raise MCPError(
                    "server closed the connection "
                    f"({self._diagnostics()})"
                )
            line = line.strip()
            if not line:
                continue
            try:
                return json.loads(line)
            except json.JSONDecodeError:
                # Not JSON-RPC: servers log to stdout by mistake. Keep
                # looking rather than treating noise as a reply.
                self._stderr_tail.append(f"non-JSON stdout: {line[:200]}")
                continue

    def request(
        self, method: str, params: dict | None = None, timeout: float | None = None
    ):
        self._id += 1
        req_id = self._id
        deadline = time.monotonic() + (self.timeout if timeout is None else timeout)
        self._send(
            {
                "jsonrpc": "2.0",
                "id": req_id,
                "method": method,
                "params": params or {},
            }
        )
        while True:
            msg = self._read(deadline)
            if not isinstance(msg, dict):
                continue
            if msg.get("id") == req_id:
                return msg
            # A notification or a stale reply: not ours, keep waiting.

    def notify(self, method: str, params: dict | None = None) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    # -- protocol ------------------------------------------------------

    def initialize(self):
        r = self.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {
                    "name": "call-anything-seeder",
                    "version": __version__,
                },
            },
        )
        self.notify("notifications/initialized")
        return r

    def list_tools(self):
        r = self.request("tools/list", {})
        return r.get("result", {}).get("tools", [])

    def call(self, name: str, arguments: dict, timeout: float | None = None):
        return self.request(
            "tools/call", {"name": name, "arguments": arguments}, timeout=timeout
        )

    # -- lifecycle -----------------------------------------------------

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self.proc.stdin is not None:
                self.proc.stdin.close()
        except Exception:
            pass
        try:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait(timeout=5)
        except Exception:  # pragma: no cover - defensive
            pass
        for stream in (self.proc.stdout, self.proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass
        for thread in (self._out_thread, self._err_thread):
            if thread is not None:
                thread.join(timeout=2)

    def __enter__(self) -> "MCPClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def summarize_result(resp: dict) -> tuple[bool, str]:
    """Turn a tools/call response into (ok, evidence_text)."""
    res = resp.get("result")
    if res is None:
        err = resp.get("error") or {}
        return False, f"ERROR {err.get('code')}: {err.get('message')}"
    if res.get("isError"):
        texts = [
            c.get("text", "") for c in res.get("content", [])
            if c.get("type") == "text"
        ]
        return False, " ".join(texts)[:2000]
    texts = [
        c.get("text", "") for c in res.get("content", [])
        if c.get("type") == "text"
    ]
    return True, "\n".join(texts)[:2000]


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--cmd", required=True,
                    help="command to launch the MCP server (shell-split, "
                         "quotes allowed)")
    ap.add_argument("--call", action="append", default=[],
                    help="tool name (repeatable)")
    ap.add_argument("--args", action="append", default=[],
                    help="JSON object for the matching --call (repeatable)")
    ap.add_argument("--summary", action="append", default=[])
    ap.add_argument("--tags", default="")
    ap.add_argument("--server-version", dest="srv_version", default="",
                    help="override the version recorded on the entry")
    ap.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT,
                    help=f"seconds to wait for each reply (default {DEFAULT_TIMEOUT:g})")
    ap.add_argument("--corpus", default=os.path.join(REPO, "data", "calls.yaml"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--version", action="version",
                    version=f"call-anything {__version__}")
    args = ap.parse_args()

    cmd = split_command(args.cmd)
    if not cmd:
        print("--cmd is empty", file=sys.stderr)
        return 2
    try:
        client = MCPClient(cmd, timeout=args.timeout)
    except MCPError as exc:
        print(f"could not start the server: {exc}", file=sys.stderr)
        return 1

    results = []
    version = ""
    try:
        init = client.initialize()
        srv = init.get("result", {}).get("serverInfo", {})
        version = args.srv_version or srv.get("version", "")
        tools = {t["name"]: t for t in client.list_tools()}
        print(f"connected to {srv.get('name')} {srv.get('version')}")
        print(f"{len(tools)} tools advertised")

        arg_map = {}
        for i, a in enumerate(args.args):
            try:
                arg_map[i] = json.loads(a)
            except json.JSONDecodeError as exc:
                print(f"--args #{i + 1} is not valid JSON: {exc}", file=sys.stderr)
                return 2
        if len(args.args) > len(args.call):
            print(
                f"warning: {len(args.args) - len(args.call)} --args value(s) "
                f"have no matching --call and are ignored",
                file=sys.stderr,
            )

        for i, tool_name in enumerate(args.call):
            if tool_name not in tools:
                print(f"  SKIP {tool_name}: not advertised by this server")
                continue
            call_args = arg_map.get(i, {})
            try:
                resp = client.call(tool_name, call_args)
            except MCPError as exc:
                print(f"  FAIL {tool_name} -> {exc}", file=sys.stderr)
                continue
            ok, evidence = summarize_result(resp)
            status = "OK " if ok else "FAIL"
            print(f"  {status} {tool_name} -> {evidence[:90]!r}")
            if not ok:
                continue
            results.append({
                "tool": tool_name,
                "arguments": call_args,
                "evidence": evidence,
                "summary": (args.summary[i] if i < len(args.summary)
                            else f"verified call to {tool_name}"),
            })
    except MCPError as exc:
        print(f"server error: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()

    if not results:
        print("no successful calls; corpus unchanged")
        return 1

    entries = []
    try:
        entries = core.load_corpus(args.corpus)
    except core.CorpusError:
        entries = []

    import datetime
    today = datetime.date.today().isoformat()
    added = 0
    for r in results:
        if core.find_by_call(entries, args.server, r["tool"], r["arguments"]):
            print(f"  already present: {r['tool']}")
            continue
        e = core.CallEntry(
            id=core.next_id(entries, args.server, r["tool"]),
            server=args.server,
            tool=r["tool"],
            arguments=r["arguments"],
            summary=r["summary"],
            evidence=r["evidence"],
            verified_by="recorded",
            verified_at=today,
            server_version=version,
            tags=[t for t in args.tags.split(",") if t],
        )
        entries.append(e)
        added += 1
        print(f"  + {e.id}")

    if args.dry_run:
        print(f"dry run: {added} would be added")
        return 0

    import yaml
    core.dump_corpus(entries, args.corpus)
    print(f"wrote {len(entries)} entries to {args.corpus}")

    # The corpus and CALLS.md are two views of the same data. Writing the
    # corpus without regenerating the index leaves them inconsistent, and
    # `tools/build_calls.py --check` (the CI gate) then fails with "index
    # is stale" -- a self-inflicted red build caused by using the seeder
    # exactly as CONTRIBUTING describes. The seeder is the PREFERRED way
    # to add a call, so it must leave the index in sync.
    try:
        import build_calls
        index = build_calls.regenerate_index(args.corpus)
        print(f"regenerated {index}")
    except Exception as exc:
        print(
            f"WARNING: could not regenerate the index ({exc}); "
            f"run `python3 tools/build_calls.py` before committing",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
