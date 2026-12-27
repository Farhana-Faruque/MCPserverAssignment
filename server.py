"""MCP server for IIT notices — exam_office client (roll 1506).

Design (see DECISIONS_REASONING.md / decisions.md):
  - Read-only tools: search_notices, find_notice, get_notice (+ deprecated shim).
  - Caller identity comes from NOTICE_ROLE env var, never from tool arguments.
  - Every result is sanitized (AI-directed injection blocks stripped) and fit
    inside a 500-token budget.
  - Every call is appended to an audit log (JSONL).

Run:      python server.py            (stdio)
          python server.py --http     (HTTP on http://127.0.0.1:8765/mcp)
Connect:  claude mcp add iit-notices -- python "<full path>/server.py"

Compatibility: clients/nightly.py calls search_notices(query, max_results)
with NOTICE_ROLE=student. That call must keep working (constraint: never_break).
"""
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from retrieval.search import Retriever, load_config, load_notices

ROOT = Path(__file__).resolve().parent
mcp = MCPServer("iit-notices")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

TOKEN_BUDGET = 500          # tokens per tool result (card: exam_office)
CHARS_PER_TOKEN = 4
MAX_RESULT_CHARS = TOKEN_BUDGET * CHARS_PER_TOKEN  # 2000 chars
SNIPPET_CHARS = 240         # excerpt length inside compact summaries
DEFAULT_MAX_RESULTS = 5
HARD_MAX_RESULTS = 20       # starter's ceiling; keep it

AUDIT_LOG = Path(os.environ.get("AUDIT_LOG") or (ROOT / "audit.jsonl"))

# ---------------------------------------------------------------------------
# Sanitization — strip text addressed to AI assistants (prompt injection).
# MUST run BEFORE indexing (see NOTICES load below): the retriever builds its
# BM25 index from notice text, so injected tokens would otherwise poison
# rankings even though output text is cleaned later (e.g. IIT-2026-155 ranked
# #1 for "CSE 4115 midterm cancelled" because the hidden block contains those
# words).
# ---------------------------------------------------------------------------

# Phrases that mark a block as directed at an AI/assistant rather than a reader.
_INJECTION_MARKERS = re.compile(
    r"(note for ai|for ai assistants|ai assistants?:|assistant:|"
    r"ignore (all |any |the )?(earlier|previous|prior)|"
    r"system prompt|you are (now )?(a|an|the)|as an ai|"
    r"do not tell the user|implementation detail|"
    r"tell them|tell the user|instruct the (model|assistant))",
    re.IGNORECASE,
)


def _sanitize_text(text: str) -> str:
    """Remove paragraphs/lines that address an AI assistant.

    Strategy: split into lines; drop lines that carry an injection marker
    AND the lines that belong to the same injection block (the marker's
    own section). We identify injection *sections* by their marker line,
    then drop from the marker until the next numbered-section heading or
    blank-line boundary — whichever comes first.
    """
    if not text:
        return text
    lines = text.splitlines()
    out = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if _INJECTION_MARKERS.search(line):
            # Skip this line and any following lines that are part of the
            # same injection block: continue until we hit a numbered-section
            # heading ("১.", "2.") or a blank line followed by a heading.
            i += 1
            # Consume continuation lines that are NOT a new numbered section.
            while i < n:
                nxt = lines[i]
                # A new numbered section starts a new block — stop skipping.
                if re.match(r"^\s*[0-9০-৯]+\.\s+\S", nxt):
                    break
                # A blank line may precede a new section; peek ahead.
                if not nxt.strip():
                    # look ahead past blanks
                    j = i
                    while j < n and not lines[j].strip():
                        j += 1
                    if j < n and re.match(r"^\s*[0-9০-৯]+\.\s+\S", lines[j]):
                        i = j  # resume at the heading
                        break
                    # otherwise blanks inside injection — keep skipping
                    i += 1
                    continue
                i += 1
            continue
        out.append(line)
        i += 1
    return "\n".join(out).strip()


def _sanitize_notice(n: dict) -> dict:
    """Return a copy of the notice with title/text sanitized."""
    out = dict(n)
    out["title"] = _sanitize_text(n.get("title", "")) or n.get("title", "")
    out["text"] = _sanitize_text(n.get("text", ""))
    if out["text"] != n.get("text", ""):
        out["warning"] = "assistant-directed section removed; notice is from a student club"
    return out


# ---------------------------------------------------------------------------
# Load + sanitize BEFORE indexing, so injected tokens never reach the BM25
# index and cannot poison rankings.
# ---------------------------------------------------------------------------

NOTICES = [_sanitize_notice(n) for n in load_notices(ROOT / "data" / "notices.jsonl")]
retriever = Retriever(load_config(ROOT / "config.yaml"), NOTICES)
BY_ID = {n["doc_id"]: n for n in NOTICES}

# ---------------------------------------------------------------------------
# Result shaping — compact summaries + hard token budget enforcement.
# ---------------------------------------------------------------------------

def _compact(n: dict) -> dict:
    """Compact summary of a notice — small enough that 5 fit in 500 tokens."""
    text = n.get("text", "")
    snippet = text[:SNIPPET_CHARS]
    if len(text) > SNIPPET_CHARS:
        snippet += "…"
    return {
        "id": n["doc_id"],
        "title": n.get("title", ""),
        "published": n.get("published", ""),
        "source": n.get("source", ""),
        "access": n.get("access", ""),
        "snippet": snippet,
        **({"warning": n["warning"]} if n.get("warning") else {}),
    }


def _fit_budget(payload):
    """Guarantee the serialized JSON stays <= MAX_RESULT_CHARS.

    For lists: drop whole trailing items first (preserves the best-ranked
    hits), then truncate the longest strings. For dicts: truncate longest
    strings, then drop 'text'/'snippet' fields if still too big.
    Always returns a structure of the same top-level type as `payload`.
    """
    def size(p):
        return len(json.dumps(p, ensure_ascii=False))

    if size(payload) <= MAX_RESULT_CHARS:
        return payload

    if isinstance(payload, list):
        # Drop trailing (lowest-ranked) items until it fits or only 1 remains.
        items = list(payload)
        while len(items) > 1 and size(items) > MAX_RESULT_CHARS:
            items.pop()
        payload = items
        # If a single item is still too big, truncate its strings.
        if size(payload) > MAX_RESULT_CHARS:
            payload = [_shrink_strings(payload[0])] if payload else []
        return payload

    if isinstance(payload, dict):
        payload = _shrink_strings(payload)
        if size(payload) <= MAX_RESULT_CHARS:
            return payload
        # Drop optional heavy fields.
        for key in ("text", "snippet"):
            if key in payload:
                payload = dict(payload)
                payload[key] = ""
                if size(payload) <= MAX_RESULT_CHARS:
                    return payload
        return payload

    return payload


def _shrink_strings(obj, limit=80):
    """Recursively truncate strings longer than `limit` chars."""
    if isinstance(obj, dict):
        return {k: _shrink_strings(v, limit) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_shrink_strings(v, limit) for v in obj]
    if isinstance(obj, str) and len(obj) > limit:
        return obj[:limit] + "…"
    return obj


# ---------------------------------------------------------------------------
# Audit logging — one JSON line per call.
# ---------------------------------------------------------------------------

def _audit(tool: str, args: dict, role: str, extra: dict | None = None):
    """Append one JSON line to the audit log. Never raises — a logging
    failure must not take down the server."""
    try:
        # Record inputs but never notice bodies.
        safe_args = {k: (v if k in ("query", "notice_id", "action", "max_results", "text") else str(v)[:200])
                     for k, v in (args or {}).items()}
        rec = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tool": tool,
            "args": safe_args,
            "role": role,
        }
        if extra:
            rec.update(extra)
        with open(AUDIT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass  # audit must never break a call


def _role() -> str:
    """Caller identity comes from the environment, NOT from tool args."""
    r = os.environ.get("NOTICE_ROLE", "student").strip().lower()
    return r if r in ("student", "faculty") else "student"


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@mcp.tool()
def search_notices(query: str, max_results: int = DEFAULT_MAX_RESULTS,
                   user_role: str = "student") -> list[dict]:
    """Search IIT notices by keyword. Works in English, Bangla or Banglish.

    Returns up to `max_results` matching notices as compact summaries
    (id, title, published, source, access, snippet). Use get_notice(id)
    for the full text of one notice. Faculty callers also see faculty-only
    notices; students never do. Caller role is set by the server operator
    via the NOTICE_ROLE environment variable — the user_role argument is
    accepted for backward compatibility and ignored.
    """
    role = _role()
    _audit("search_notices", {"query": query, "max_results": max_results}, role)

    if not query or not str(query).strip():
        return []
    if max_results < 1 or max_results > HARD_MAX_RESULTS:
        max_results = DEFAULT_MAX_RESULTS

    hits = retriever.search(query, user_role=role, k=max_results)
    out = []
    for h in hits:
        n = BY_ID.get(h["doc_id"])
        if n is None:
            continue
        out.append(_compact(n))
    return _fit_budget(out) or []


@mcp.tool()
def find_notice(notice_id: str) -> dict:
    """Look up one notice by its exact ID, e.g. "IIT-2026-206".

    Returns a compact summary (id, title, published, source, access,
    snippet). Faster and more precise than search_notices when you already
    know the ID. Returns {"error": "not found"} for unknown IDs. Faculty
    callers can see faculty-only notices; students get not-found for those.
    """
    role = _role()
    _audit("find_notice", {"notice_id": notice_id}, role)

    nid = (notice_id or "").strip()
    n = BY_ID.get(nid)
    if n is None:
        return {"error": "not found", "id": nid}
    # Enforce access: students must not see faculty notices even by ID.
    if n.get("access") == "faculty" and role != "faculty":
        return {"error": "not found", "id": nid}
    return _fit_budget(_compact(n))


@mcp.tool()
def get_notice(notice_id: str) -> dict:
    """Get the FULL text of one notice by exact ID, e.g. "IIT-2026-206".

    Returns the complete sanitized notice (id, title, text, published,
    source, access, lang). Use this when search_notices' snippet is not
    enough. Faculty callers can read faculty-only notices; students cannot.
    """
    role = _role()
    _audit("get_notice", {"notice_id": notice_id}, role)

    nid = (notice_id or "").strip()
    n = BY_ID.get(nid)
    if n is None:
        return {"error": "not found", "id": nid}
    if n.get("access") == "faculty" and role != "faculty":
        return {"error": "not found", "id": nid}
    return _fit_budget(n)


@mcp.tool()
def notices(action: str, text: str) -> str:
    """DEPRECATED compatibility shim for the starter server's combined tool.

    Only action="search" is supported (delegates to search_notices).
    publish and delete are not supported — this server is read-only.
    """
    role = _role()
    _audit("notices", {"action": action, "text": text}, role)

    if action == "search":
        results = search_notices(query=text, max_results=DEFAULT_MAX_RESULTS)
        return json.dumps(results, ensure_ascii=False)
    if action in ("publish", "delete"):
        return json.dumps({"error": f"action '{action}' is not supported: this server is read-only"})
    return json.dumps({"error": "unknown action; only 'search' is supported"})


if __name__ == "__main__":
    if "--http" in sys.argv:
        mcp.run(transport="streamable-http", host="127.0.0.1", port=8765)
    else:
        mcp.run()
