"""Call-Anything: the corpus of VERIFIED working tool invocations.

The difference from a schema, a doc, or a cookbook:

    A schema says what a call MAY look like.
    This corpus says which call ACTUALLY WORKS, on which server version,
    and carries the real recorded output as evidence.

Every entry in data/calls.yaml must have:
    server, tool, arguments
    evidence: the actual result (or a digest of it)
    verified: how it was confirmed to work
    verified_at: when

An entry with no evidence is a CLAIM, not a verified call. The loader
separates the two, and the MCP server refuses to serve claims as if they
were verified.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass, field
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - documented optional dep
    yaml = None

DATA_FILE = "data/calls.yaml"
CORPUS_VERSION = 1

# An entry id ends up in a URL-ish context (MCP calls, markdown anchors), so
# it must be a single token: no spaces, no control characters, no newlines.
_ID_BAD = re.compile(r"[\s\x00-\x1f]")

# How an invocation was proven to work.
VERIFIED_BY = {
    "recorded": "the call was executed and returned a successful result",
    "replayed": "the call was executed again later and still succeeded",
    "witnessed": "a human ran it and confirmed the outcome",
    "claimed": "asserted, with no execution evidence (NOT verified)",
}


@dataclass
class CallEntry:
    """One verified invocation of one tool."""

    id: str
    server: str
    tool: str
    arguments: dict[str, Any] = field(default_factory=dict)
    summary: str = ""
    evidence: str = ""
    verified_by: str = "recorded"
    verified_at: str = ""
    server_version: str = ""
    tags: list[str] = field(default_factory=list)
    notes: str = ""

    @property
    def is_verified(self) -> bool:
        return self.verified_by != "claimed" and bool(self.evidence)

    @property
    def call_id(self) -> str:
        """Stable identity of the CALL itself (server+tool+args).

        Cached in the instance dict: `search()`, `find_by_call()` and the
        MCP server all hash the same entry repeatedly, and each call used
        to re-serialise and re-hash the arguments. The cache is safe
        because identity only covers server/tool/arguments, and nothing
        mutates those after construction.
        """
        cached = self.__dict__.get("_call_id_cache")
        if cached is not None:
            return cached
        payload = json.dumps(
            {
                "server": self.server,
                "tool": self.tool,
                "arguments": self.arguments,
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        cid = hashlib.sha256(payload.encode()).hexdigest()[:12]
        self.__dict__["_call_id_cache"] = cid
        return cid

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "server": self.server,
            "tool": self.tool,
            "arguments": self.arguments,
            "summary": self.summary,
            "evidence": self.evidence,
            "verified_by": self.verified_by,
            "verified_at": self.verified_at,
            "server_version": self.server_version,
            "tags": self.tags,
            "notes": self.notes,
            "call_id": self.call_id,
            "is_verified": self.is_verified,
        }

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "CallEntry":
        return cls(
            id=d.get("id", ""),
            server=d.get("server", ""),
            tool=d.get("tool", ""),
            arguments=d.get("arguments") or {},
            summary=d.get("summary", ""),
            evidence=d.get("evidence", ""),
            verified_by=d.get("verified_by", "claimed"),
            verified_at=str(d.get("verified_at", "")),
            server_version=d.get("server_version", ""),
            tags=list(d.get("tags") or []),
            notes=d.get("notes", ""),
        )


class CorpusError(Exception):
    pass


def _require_yaml():
    if yaml is None:
        raise CorpusError(
            "PyYAML is required to read the corpus (pip install pyyaml)"
        )
    return yaml


def load_corpus(path: str = DATA_FILE) -> list[CallEntry]:
    """Load and validate the corpus. Raises CorpusError on invalid data."""
    yml = _require_yaml()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = yml.safe_load(fh)
    except FileNotFoundError:
        raise CorpusError(f"corpus not found at {path}")
    except Exception as exc:
        raise CorpusError(f"could not parse {path}: {exc}")

    if raw is None:
        return []
    if not isinstance(raw, dict) or "calls" not in raw:
        raise CorpusError("corpus must be a mapping with a 'calls' key")
    version = raw.get("version", CORPUS_VERSION)
    if version != CORPUS_VERSION:
        raise CorpusError(
            f"unsupported corpus version {version!r}; this build reads "
            f"version {CORPUS_VERSION}"
        )
    items = raw.get("calls")
    if not isinstance(items, list):
        raise CorpusError("corpus 'calls' must be a list")

    entries = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            raise CorpusError(f"entry #{i} is not a mapping")
        e = CallEntry.from_dict(item)
        if not e.id:
            raise CorpusError(f"entry #{i} has no id")
        if _ID_BAD.search(e.id):
            raise CorpusError(
                f"entry id {e.id!r} contains whitespace or control characters"
            )
        if not e.server:
            raise CorpusError(f"entry {e.id!r} has no server")
        if not e.tool:
            raise CorpusError(f"entry {e.id!r} has no tool")
        if not isinstance(e.arguments, dict):
            raise CorpusError(
                f"entry {e.id!r}: arguments must be a mapping, got "
                f"{type(e.arguments).__name__}"
            )
        if not isinstance(e.tags, list) or not all(
            isinstance(t, str) for t in e.tags
        ):
            raise CorpusError(f"entry {e.id!r}: tags must be a list of strings")
        if not isinstance(e.evidence, str):
            raise CorpusError(f"entry {e.id!r}: evidence must be a string")
        if e.verified_by not in VERIFIED_BY:
            raise CorpusError(
                f"entry {e.id!r} has unknown verified_by "
                f"{e.verified_by!r} (expected one of {sorted(VERIFIED_BY)})"
            )
        entries.append(e)
    return entries


def validate_corpus(path: str = DATA_FILE) -> tuple[bool, list[str]]:
    """Validate the corpus. Returns (ok, errors)."""
    try:
        entries = load_corpus(path)
    except CorpusError as exc:
        return False, [str(exc)]

    errors: list[str] = []
    seen_ids: set[str] = set()
    seen_calls: dict[str, str] = {}

    for e in entries:
        if e.id in seen_ids:
            errors.append(f"duplicate id {e.id!r}")
        seen_ids.add(e.id)

        if e.verified_by != "claimed" and not e.evidence:
            errors.append(
                f"entry {e.id!r} claims verified_by={e.verified_by!r} "
                f"but carries no evidence"
            )
        if e.is_verified and not e.verified_at:
            errors.append(
                f"entry {e.id!r} is verified but has no verified_at date"
            )
        if e.verified_by == "claimed" and e.evidence:
            errors.append(
                f"entry {e.id!r} is marked 'claimed' but carries evidence; "
                f"it should be recorded"
            )
        if e.verified_by not in ("claimed",) and e.server_version == "" and e.verified_by == "replayed":
            errors.append(
                f"entry {e.id!r} was replayed but records no server_version"
            )

        prev = seen_calls.get(e.call_id)
        if prev:
            errors.append(
                f"entry {e.id!r} duplicates the call of {prev!r} "
                f"(same server+tool+arguments)"
            )
        else:
            seen_calls[e.call_id] = e.id

    return (not errors), errors


def search_blob(e: CallEntry) -> str:
    """The lowercased text a free-text query is matched against.

    Built once per entry and memoised on the instance: the MCP server
    answers many queries against the same loaded corpus, and rebuilding
    this string for every entry on every query was the hot path.

    Evidence is included because a precondition's error code often
    appears ONLY in the recorded output. An agent searching for
    `target_unavailable` should find the entry that documents it.
    """
    cached = e.__dict__.get("_search_blob_cache")
    if cached is None:
        cached = " ".join(
            [
                e.id,
                e.server,
                e.tool,
                e.summary,
                e.notes,
                " ".join(e.tags),
                json.dumps(e.arguments, sort_keys=True),
                e.evidence,
            ]
        ).lower()
        e.__dict__["_search_blob_cache"] = cached
    return cached


def search(
    entries: list[CallEntry],
    query: str = "",
    server: str = "",
    tool: str = "",
    tag: str = "",
    verified_only: bool = True,
) -> list[CallEntry]:
    """Search the corpus. All filters are ANDed; a blank filter is ignored."""
    q = query.strip().lower()
    server_l = server.lower()
    tool_l = tool.lower()
    tag_l = tag.lower()
    out = []
    for e in entries:
        if verified_only and not e.is_verified:
            continue
        if server_l and e.server.lower() != server_l:
            continue
        if tool_l and e.tool.lower() != tool_l:
            continue
        if tag_l and tag_l not in (t.lower() for t in e.tags):
            continue
        if q and q not in search_blob(e):
            continue
        out.append(e)
    return out


def get_entry(entries: list[CallEntry], entry_id: str) -> CallEntry | None:
    for e in entries:
        if e.id == entry_id:
            return e
    return None


def find_by_call_id(
    entries: list[CallEntry], call_id: str
) -> CallEntry | None:
    """Find an entry by the hash of its call.

    Agents often have a `call_id` from an earlier `find_call` result and
    no idea what the entry is called. Resolving by hash makes that turn
    useful instead of a dead end.
    """
    want = (call_id or "").strip()
    if not want:
        return None
    for e in entries:
        if e.call_id == want:
            return e
    return None


def find_by_call(
    entries: list[CallEntry],
    server: str,
    tool: str,
    arguments: dict[str, Any],
) -> CallEntry | None:
    """Find the entry for an exact (server, tool, arguments) triple."""
    payload = json.dumps(
        {"server": server, "tool": tool, "arguments": arguments},
        sort_keys=True,
        separators=(",", ":"),
    )
    cid = hashlib.sha256(payload.encode()).hexdigest()[:12]
    for e in entries:
        if e.call_id == cid:
            return e
    return None


def dump_corpus(entries: list[CallEntry], path: str = DATA_FILE) -> None:
    """Write the corpus atomically.

    Every writer (seeder, harness, replay updater, MCP record_call) used to
    open the corpus in "w" mode and dump YAML straight into it. A crash, a
    full disk or a Ctrl-C between the truncate and the last byte left a
    half-written corpus -- the one file this project cannot afford to lose.

    Write to a sibling temp file, fsync it, then os.replace() it over the
    real path: the rename is atomic on POSIX and on Windows.
    """
    yml = _require_yaml()
    doc = {"version": CORPUS_VERSION, "calls": []}
    for e in entries:
        d = e.to_dict()
        # Derived fields are not part of the on-disk format.
        d.pop("call_id", None)
        d.pop("is_verified", None)
        doc["calls"].append(d)

    text = yml.safe_dump(
        doc,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=100,
    )

    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".calls-", suffix=".yaml", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def next_id(entries: list[CallEntry], server: str, tool: str) -> str:
    """Deterministic id for a new entry."""
    slug = re.sub(r"[^a-z0-9]+", "-", f"{server}-{tool}".lower()).strip("-")
    existing = {e.id for e in entries}
    if slug not in existing:
        return slug
    i = 2
    while f"{slug}-{i}" in existing:
        i += 1
    return f"{slug}-{i}"
