#!/usr/bin/env python3
"""Compatibility and robustness tests for the 0.2.0 fixes.

Every test here names the defect it locks down: a protocol answer a newer
client rejected, a notification that got an illegal reply, a corpus file
that could be truncated by a crash, a quote-mangled Windows command, a
PATH lookup that stopped at the first directory, a replayed corpus whose
index was left stale.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(REPO, "tools"))

import build_calls                                    # noqa: E402
import call_core as core                              # noqa: E402
import probe as P                                     # noqa: E402
from seed_from_server import (                        # noqa: E402
    MCPClient,
    MCPTimeout,
    resolve_command,
    split_command,
)
from verify_replay import _is_error_evidence          # noqa: E402
from version import __version__                       # noqa: E402

MCP = os.path.join(REPO, "tools", "mcp", "call_mcp.py")
CORPUS = os.path.join(REPO, "data", "calls.yaml")


# --------------------------------------------------------------------------
# helpers


def run_server(requests: list, env: dict | None = None) -> list[dict]:
    """Send raw JSON requests to the MCP server, return parsed replies."""
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    p = subprocess.Popen(
        [sys.executable, MCP],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, encoding="utf-8", bufsize=1,
        env=full_env,
    )
    try:
        out = []
        for req in requests:
            p.stdin.write(json.dumps(req) + "\n")
            p.stdin.flush()
        # One reply per request that carries an id. Notifications get none;
        # a batch counts as one reply (an array).
        expected = 0
        for r in requests:
            if isinstance(r, list):
                if any(isinstance(x, dict) and x.get("id") is not None
                       for x in r):
                    expected += 1
            elif r.get("id") is not None:
                expected += 1
        while len(out) < expected:
            line = p.stdout.readline()
            if not line:
                break
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
        return out
    finally:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
        for stream in (p.stdin, p.stdout):
            try:
                stream.close()
            except Exception:
                pass


def init_req(version: str = "2024-11-05", req_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": req_id, "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}}}


def payload_of(reply: dict) -> dict:
    text = "".join(c.get("text", "") for c in reply["result"].get("content", []))
    return json.loads(text)


def write_corpus(path: str, entries: list[dict]) -> None:
    import yaml
    with open(path, "w", encoding="utf-8") as fh:
        yaml.safe_dump({"version": 1, "calls": entries}, fh, sort_keys=False,
                       allow_unicode=True)


# --------------------------------------------------------------------------
# protocol compatibility


class TestProtocolNegotiation(unittest.TestCase):
    def test_client_version_is_echoed(self):
        for version in ("2024-11-05", "2025-03-26", "2025-06-18"):
            reply = run_server([init_req(version)])[0]
            self.assertEqual(reply["result"]["protocolVersion"], version,
                             f"server refused the version it advertises: {version}")

    def test_unknown_version_falls_back_to_the_baseline(self):
        reply = run_server([init_req("1999-01-01")])[0]
        self.assertEqual(reply["result"]["protocolVersion"], "2024-11-05")

    def test_server_version_matches_the_package(self):
        reply = run_server([init_req()])[0]
        self.assertEqual(reply["result"]["serverInfo"]["version"], __version__)


class TestNotificationHandling(unittest.TestCase):
    def test_notifications_get_no_reply(self):
        """A reply to a notification is a protocol error.

        The server used to answer unknown notifications with an
        `"id": null` error, which strict clients log on every message.
        """
        replies = run_server([
            init_req(1),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "method": "notifications/progress",
             "params": {"progressToken": "x", "progress": 1}},
            {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping", "params": {}},
        ])
        self.assertEqual(len(replies), 2)
        self.assertEqual(replies[1]["id"], 2)
        self.assertIn("result", replies[1])


class TestBatchRequests(unittest.TestCase):
    def test_batch_is_answered_with_an_array(self):
        replies = run_server([
            init_req(1),
            [
                {"jsonrpc": "2.0", "id": 10, "method": "ping", "params": {}},
                {"jsonrpc": "2.0", "id": 11, "method": "tools/list",
                 "params": {}},
            ],
        ])
        batch = replies[1]
        self.assertIsInstance(batch, list)
        self.assertEqual([r["id"] for r in batch], [10, 11])


# --------------------------------------------------------------------------
# corpus behaviour


class TestGetCallByIdentity(unittest.TestCase):
    def test_entry_can_be_fetched_by_call_id(self):
        entries = core.load_corpus(CORPUS)
        target = entries[0]
        replies = run_server([
            init_req(1),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "get_call",
                        "arguments": {"id": target.call_id}}},
        ])
        payload = payload_of(replies[1])
        self.assertEqual(payload["id"], target.id)


class TestListServers(unittest.TestCase):
    def test_no_server_lists_servers_instead_of_all_tools(self):
        replies = run_server([
            init_req(1),
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
             "params": {"name": "list_tools_of", "arguments": {}}},
        ])
        payload = payload_of(replies[1])
        self.assertIn("servers", payload)
        self.assertTrue(payload["servers"])
        self.assertEqual(payload["tool_count"], 0)


class TestCorpusCache(unittest.TestCase):
    def test_cache_is_invalidated_when_the_corpus_changes(self):
        import yaml

        tmp = tempfile.mkdtemp(prefix="cache_")
        corpus = os.path.join(tmp, "calls.yaml")
        try:
            shutil.copy(CORPUS, corpus)
            env = {"CALL_ANYTHING_CORPUS": corpus}
            first = payload_of(run_server([
                init_req(1),
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "corpus_stats", "arguments": {}}},
            ], env)[1])
            with open(corpus, encoding="utf-8") as fh:
                doc = yaml.safe_load(fh)
            doc["calls"].append({
                "id": "cache-probe", "server": "cache", "tool": "probe",
                "arguments": {}, "summary": "probe", "evidence": '{"ok":1}',
                "verified_by": "recorded", "verified_at": "2026-01-01",
                "server_version": "1", "tags": [], "notes": "",
            })
            import time as _time
            _time.sleep(0.01)
            with open(corpus, "w", encoding="utf-8") as fh:
                yaml.safe_dump(doc, fh, sort_keys=False, allow_unicode=True)
            second = payload_of(run_server([
                init_req(1),
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "corpus_stats", "arguments": {}}},
            ], env)[1])
            self.assertEqual(second["total_entries"],
                             first["total_entries"] + 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestAtomicCorpusWrite(unittest.TestCase):
    def test_a_failed_write_leaves_the_previous_corpus_intact(self):
        tmp = tempfile.mkdtemp(prefix="atomic_")
        path = os.path.join(tmp, "calls.yaml")
        try:
            good = [core.CallEntry(id="a", server="s", tool="t",
                                   arguments={}, evidence="{}",
                                   verified_by="recorded",
                                   verified_at="2026-01-01")]
            core.dump_corpus(good, path)
            with open(path, encoding="utf-8") as fh:
                before = fh.read()

            broken = good + [core.CallEntry(
                id="b", server="s", tool="u",
                arguments={"x": object()},  # not serialisable
                evidence="{}", verified_by="recorded",
                verified_at="2026-01-01")]
            with self.assertRaises(Exception):
                core.dump_corpus(broken, path)

            with open(path, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), before,
                                 "the corpus was truncated by a failed write")
            leftovers = [f for f in os.listdir(tmp) if f != "calls.yaml"]
            self.assertEqual(leftovers, [],
                             f"temp files left behind: {leftovers}")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestUTF8Evidence(unittest.TestCase):
    def test_non_ascii_evidence_survives_the_server(self):
        tmp = tempfile.mkdtemp(prefix="utf8_")
        corpus = os.path.join(tmp, "calls.yaml")
        try:
            write_corpus(corpus, [{
                "id": "utf8-probe", "server": "utf8", "tool": "probe",
                "arguments": {}, "summary": "café — naïve résumé",
                "evidence": json.dumps({"note": "héllo wörld ✓"},
                                       ensure_ascii=False),
                "verified_by": "recorded", "verified_at": "2026-01-01",
                "server_version": "1", "tags": [], "notes": "",
            }])
            replies = run_server([
                init_req(1),
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "find_call",
                            "arguments": {"query": "résumé"}}},
            ], {"CALL_ANYTHING_CORPUS": corpus})
            payload = payload_of(replies[1])
            self.assertEqual(payload["count"], 1)
            self.assertIn("wörld", payload["calls"][0]["evidence"])
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------
# command spawning and timeouts


class TestSplitCommand(unittest.TestCase):
    def test_quoted_path_with_spaces_stays_one_token(self):
        raw = '"C:\\Program Files\\nodejs\\node.exe" dist/index.js mcp'
        argv = split_command(raw)
        if os.name == "nt":
            self.assertEqual(argv, ["C:\\Program Files\\nodejs\\node.exe",
                                    "dist/index.js", "mcp"])
        else:
            self.assertEqual(argv[0], "C:\\Program Files\\nodejs\\node.exe")
            self.assertEqual(argv[1:], ["dist/index.js", "mcp"])

    def test_empty_command_is_empty(self):
        self.assertEqual(split_command("   "), [])


class TestResolveCommandAcrossPath(unittest.TestCase):
    """The old resolver marked each PATHEXT extension as seen globally, so
    after the first directory the bare executable was never tried again."""

    def test_command_found_in_a_later_path_directory(self):
        if os.name != "nt":
            self.skipTest("PATHEXT resolution is Windows-only")
        tmp = tempfile.mkdtemp(prefix="pathext_")
        first = os.path.join(tmp, "first")
        second = os.path.join(tmp, "second")
        os.makedirs(first)
        os.makedirs(second)
        target = os.path.join(second, "call-anything-probe-test.bat")
        with open(target, "w", encoding="utf-8") as fh:
            fh.write("@echo off\n")
        old_path = os.environ.get("PATH", "")
        try:
            os.environ["PATH"] = first + os.pathsep + second + os.pathsep + old_path
            resolved = resolve_command(["call-anything-probe-test", "--flag"])
            self.assertTrue(os.path.isfile(resolved[0]),
                            f"did not resolve the later PATH entry: {resolved[0]}")
            self.assertEqual(os.path.dirname(resolved[0]), second)
            self.assertEqual(resolved[1:], ["--flag"])
        finally:
            os.environ["PATH"] = old_path
            shutil.rmtree(tmp, ignore_errors=True)


SILENT_SERVER = textwrap.dedent('''
    import json, sys, time
    for line in sys.stdin:
        req = json.loads(line)
        if req.get("method") == "initialize":
            sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req["id"],
                "result": {"protocolVersion": "2024-11-05",
                           "capabilities": {}, "serverInfo":
                           {"name": "silent", "version": "1"}}}) + "\\n")
            sys.stdout.flush()
        elif req.get("method") == "tools/list":
            pass          # never answer
        else:
            pass
''')


class TestClientTimeout(unittest.TestCase):
    def test_a_silent_server_times_out_instead_of_hanging(self):
        tmp = tempfile.mkdtemp(prefix="silent_")
        script = os.path.join(tmp, "silent.py")
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(SILENT_SERVER)
        client = MCPClient([sys.executable, script], timeout=0.7)
        try:
            client.initialize()
            started = time.monotonic()
            with self.assertRaises(MCPTimeout):
                client.list_tools()
            self.assertLess(time.monotonic() - started, 5)
        finally:
            client.close()
            self.assertIsNotNone(client.proc.poll(), "the server was not stopped")
            client.close()  # idempotent
            shutil.rmtree(tmp, ignore_errors=True)


class TestProbeCandidateCoverage(unittest.TestCase):
    def test_required_array_argument_gets_a_candidate(self):
        tool = {"name": "t", "inputSchema": {
            "type": "object",
            "properties": {"paths": {"type": "array",
                                     "items": {"type": "string"}}},
            "required": ["paths"]}}
        combos = P.plan_probes(tool)
        self.assertIn({"paths": []}, combos)

    def test_numeric_minimum_is_respected(self):
        tool = {"name": "t", "inputSchema": {
            "type": "object",
            "properties": {"n": {"type": "integer", "minimum": 5,
                                 "maximum": 10}},
            "required": ["n"]}}
        combos = P.plan_probes(tool)
        self.assertIn({"n": 5}, combos)
        self.assertNotIn({"n": 0}, combos)


# --------------------------------------------------------------------------
# index and replay


class TestIndexPathFollowsCorpus(unittest.TestCase):
    def test_alternate_corpus_never_rewrites_the_repository_index(self):
        tmp = tempfile.mkdtemp(prefix="index_")
        corpus = os.path.join(tmp, "calls.yaml")
        try:
            shutil.copy(CORPUS, corpus)
            repo_index = os.path.join(REPO, "CALLS.md")
            with open(repo_index, encoding="utf-8") as fh:
                before = fh.read()

            r = subprocess.run(
                [sys.executable, os.path.join(REPO, "tools", "build_calls.py"),
                 "--corpus", corpus],
                capture_output=True, text=True,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue(os.path.exists(os.path.join(tmp, "CALLS.md")),
                            "no index was written beside the alternate corpus")
            with open(repo_index, encoding="utf-8") as fh:
                after = fh.read()
            self.assertEqual(before, after,
                             "the repository index was overwritten")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMarkdownEscaping(unittest.TestCase):
    def test_pipe_and_newline_in_a_summary_do_not_break_the_table(self):
        e = core.CallEntry(id="x", server="s", tool="t", arguments={},
                           summary="one | two\nthree", evidence='{"a": "b|c"}',
                           verified_by="recorded", verified_at="2026-01-01")
        rendered = build_calls.render([e])
        rows = [line for line in rendered.splitlines()
                if line.startswith("| `t`")]
        self.assertEqual(len(rows), 1, "the entry produced more than one row")
        self.assertIn("one \\| two three", rows[0])
        self.assertIn("\\|", rows[0])

    def test_json_export_is_valid(self):
        entries = core.load_corpus(CORPUS)
        doc = json.loads(build_calls.render_json(entries))
        self.assertEqual(doc["version"], core.CORPUS_VERSION)
        self.assertEqual(len(doc["entries"]), len(entries))
        self.assertTrue(all("call_id" in e for e in doc["entries"]))


class TestErrorEvidenceDetection(unittest.TestCase):
    def test_success_payload_with_a_null_error_field_is_not_an_error(self):
        self.assertFalse(_is_error_evidence(
            '{"result": {"ok": true, "error": null}}'))

    def test_real_error_payload_is_an_error(self):
        self.assertTrue(_is_error_evidence(
            '{"error": {"code": "target_unavailable", "message": "No app"}}'))

    def test_iserror_marker_is_an_error(self):
        self.assertTrue(_is_error_evidence('{"isError": true, "content": []}'))


REPLAY_SERVER = textwrap.dedent('''
    import json, sys
    def send(o):
        sys.stdout.write(json.dumps(o) + "\\n")
        sys.stdout.flush()
    for line in sys.stdin:
        req = json.loads(line)
        m = req.get("method")
        if m == "initialize":
            send({"jsonrpc": "2.0", "id": req["id"], "result": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "serverInfo": {"name": "replayfake", "version": "9.9.9"}}})
        elif m == "tools/list":
            send({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": []}})
        elif m == "tools/call":
            send({"jsonrpc": "2.0", "id": req["id"], "result": {
                "content": [{"type": "text",
                              "text": json.dumps({"result": {"pong": True}})}]}})
''')


class TestReplayUpdateKeepsIndexFresh(unittest.TestCase):
    """`--update` rewrote the corpus and left CALLS.md stale.

    The very next `build_calls.py --check` then failed -- the same
    self-inflicted red build the seeder and record_call had already fixed.
    """

    def test_update_promotes_and_regenerates_the_index(self):
        tmp = tempfile.mkdtemp(prefix="replay_")
        try:
            server = os.path.join(tmp, "fake.py")
            with open(server, "w", encoding="utf-8") as fh:
                fh.write(REPLAY_SERVER)
            corpus = os.path.join(tmp, "calls.yaml")
            write_corpus(corpus, [{
                "id": "fake-pong", "server": "fake", "tool": "pong",
                "arguments": {}, "summary": "Ping the fake server",
                "evidence": json.dumps({"result": {"pong": True}}),
                "verified_by": "recorded", "verified_at": "2026-01-01",
                "server_version": "9.9.9", "tags": [], "notes": "",
            }])
            index = os.path.join(tmp, "CALLS.md")
            with open(index, "w", encoding="utf-8") as fh:
                fh.write(build_calls.render(core.load_corpus(corpus)))

            r = subprocess.run(
                [sys.executable, os.path.join(REPO, "tools", "verify_replay.py"),
                 "--server", "fake",
                 "--cmd", f'"{sys.executable}" "{server}"',
                 "--corpus", corpus, "--update"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)

            entries = core.load_corpus(corpus)
            self.assertEqual(entries[0].verified_by, "replayed")
            self.assertEqual(entries[0].server_version, "9.9.9")
            with open(index, encoding="utf-8") as fh:
                self.assertEqual(fh.read(), build_calls.render(entries),
                                 "--update left the index stale")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


NO_TOOLS_SERVER = textwrap.dedent('''
    import json, sys
    def send(o):
        sys.stdout.write(json.dumps(o) + "\\n")
        sys.stdout.flush()
    for line in sys.stdin:
        req = json.loads(line)
        if req.get("method") == "initialize":
            send({"jsonrpc": "2.0", "id": req["id"], "result": {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "serverInfo": {"name": "empty", "version": "1"}}})
        elif req.get("method") == "tools/list":
            send({"jsonrpc": "2.0", "id": req["id"], "result": {"tools": []}})
''')


class TestHarnessExitCodes(unittest.TestCase):
    def test_server_with_no_tools_exits_2(self):
        tmp = tempfile.mkdtemp(prefix="notools_")
        try:
            server = os.path.join(tmp, "empty.py")
            with open(server, "w", encoding="utf-8") as fh:
                fh.write(NO_TOOLS_SERVER)
            r = subprocess.run(
                [sys.executable, os.path.join(REPO, "tools", "harness.py"),
                 "--server", "empty",
                 "--cmd", f'"{sys.executable}" "{server}"',
                 "--quiet"],
                capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
