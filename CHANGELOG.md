# Changelog

All notable changes to Call-Anything. Format follows
[Keep a Changelog](https://keepachangelog.com/); versions follow SemVer.

## 0.2.0 — 2026-11-06

A correctness and compatibility release. No corpus format change: format
`1` from 0.1.0 is read unchanged.

### Fixed — MCP server (agent compatibility)

- **Protocol version negotiation.** `initialize` echoed a hardcoded
  `2024-11-05`, so clients asking for `2025-03-26` / `2025-06-18` logged a
  protocol mismatch and some dropped the connection. The server now
  answers with the client's version when it speaks it, and with
  `2024-11-05` otherwise.
- **Notifications got an illegal reply.** Any unhandled `notifications/*`
  method was answered with an `"id": null` error object. Notifications are
  now always silent, as the JSON-RPC spec requires; `progress` and
  `roots/list_changed` are handled explicitly.
- **Batched JSON-RPC requests were silently dropped.** A request array now
  returns a response array; an empty batch returns `-32600`.
- **UTF-8 on Windows.** stdio is reconfigured to UTF-8, so non-ASCII
  evidence no longer mangles or crashes on a cp1252 console.
- **`record_call` validation.** Non-object `arguments`, non-JSON
  arguments, blank evidence, blank summaries and non-string tags are
  rejected instead of being written. Evidence is capped at 2000 chars,
  matching every other writer.
- **Errors are errors.** Tool failures now set `isError: true` even when
  the handler returns an `error` payload of its own.

### Fixed — corpus

- **The corpus can no longer be truncated.** Every writer (`record_call`,
  the seeder, the harness, `verify_replay --update`) now writes through
  `call_core.dump_corpus`, which writes a temp file, fsyncs and
  `os.replace`s it. A crash mid-write leaves the previous corpus intact.
- **`build_calls.py` index path.** `--corpus other.yaml` used to write the
  *repository's* `CALLS.md` with another corpus's entries. The index now
  defaults to the one that belongs to the corpus being read; `--check`
  compares against that same file.
- **Markdown index escaping.** A summary containing `|` or a newline broke
  the table row and silently dropped every later column.
- **Header counts.** The server/tool counts in the index header now count
  verified entries only, matching the table below them.
- **Stricter validation.** Non-mapping `arguments`, non-string tags,
  non-string evidence, whitespace in ids and unknown corpus versions are
  rejected with a clear message. An empty corpus still validates.
- **`search` performance.** The per-entry search blob and the `call_id`
  hash are memoised on the entry instead of being rebuilt per query.

### Fixed — tooling

- **Windows PATHEXT resolution.** `resolve_command` kept one global
  "already tried this extension" set, so after the first `PATH` directory
  the bare executable name was never tried again and `.cmd`/`.exe` shims
  further down `PATH` were missed.
- **Quoted commands.** `--cmd` was split with `str.split()`, which broke
  every quoted path (`"C:\Program Files\nodejs\node.exe"`). It is now
  parsed per platform by `split_command`, and quotes are stripped on
  Windows.
- **No more hangs.** `MCPClient` reads stdout on a background thread with
  a deadline, so a silent server raises `MCPTimeout` (harness exit 1)
  instead of hanging the run and the CI job. `--timeout` is available on
  the harness, the seeder and the replay verifier.
- **No more leaked server processes.** The harness never closed its client,
  leaving `node … mcp` running after every run. It now closes in `finally`.
  `MCPClient` is a context manager and `close()` is idempotent.
- **Server stderr is kept.** It went to `DEVNULL`; it is now captured into
  a rolling buffer and included in error messages, which is the only
  diagnostic when a server dies at startup.
- **Colour only on a terminal.** The harness wrote ANSI escapes into CI
  logs and pipes unconditionally. It now honours `NO_COLOR`, `TERM=dumb`
  and `isatty`.
- **`--only`.** Now accepts a comma-separated list, and exits 2 when
  nothing matches instead of reporting "0 tools probed".
- **Empty corpora.** `--json-out` writes a JSON export for harnesses that
  are not Python.
- **`verify_replay --update` regenerates the index.** It rewrote the
  corpus and left `CALLS.md` stale, so the next `--check` failed — the
  same self-inflicted red build the seeder and `record_call` had fixed.
- **`verify_replay` failure detection.** A successful payload containing
  `"error": null` used to be replayed as if it were expected to fail. The
  stored payload is parsed now.
- **`--version` everywhere.** The server, harness, seeder, validator and
  replay verifier report `call-anything 0.2.0` from one source
  (`tools/version.py`).
- **Seeder `--version` → `--server-version`.** The old flag collided with
  the new program version flag.
- **Probe coverage.** Required `array`/`object` arguments get a candidate
  (they previously got none, so the tool could never be fully probed), and
  numeric `minimum`/`maximum` bounds are respected.

### Fixed — CI and release

- **The workflow never ran on a push.** It was triggered on `main`; the
  default branch is `master`. Now `push`, `pull_request` and
  `workflow_dispatch`.
- **The harness job always failed.** It probed `${{ env.REA_DIR }}`, an
  environment variable that is never defined. It now probes this
  repository's own MCP server with a throwaway corpus and validates the
  generated corpus.
- **The replay job was dead code.** It was gated on
  `github.repository_owner == '<you>'` and a self-hosted runner that does
  not exist. It is now a manual dispatch that takes `server_name` and
  `server_cmd`.
- **Windows in CI.** The matrix now covers Linux and Windows on Python
  3.9, 3.12 and 3.13 — the platforms where this project's real bugs lived.
- **Releases are reproducible.** `.github/workflows/release.yml` gates a
  tag on the corpus and tests, then uploads `.tar.gz`, `.zip`, `calls.json`
  and `SHA256SUMS`.
- `.gitattributes` normalises line endings to LF, so a Windows checkout
  and Linux CI agree on the generated index.

### Tests

- 106 tests (was 62), including a new `tools/test_compat.py` that locks
  down each defect above: version negotiation, notification silence,
  batching, `get_call` by `call_id`, corpus-cache invalidation, atomic
  writes, UTF-8 evidence, quoted commands, cross-directory `PATH`
  resolution, client timeouts, index path, table escaping, replay
  promotion and harness exit codes.

## 0.1.0

Initial release: corpus format, the validator gate, the replay verifier,
the schema-derived probing harness, the seeder, the six-tool MCP server
and the live demo.
