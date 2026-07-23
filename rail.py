#!/usr/bin/env python3
"""rail.py — talk to the Practical Punting "notice board".

The notice board is a single Supabase table called ``episodes``. Each row is a
"ticket" for one video. This module is the *only* place that knows how to read
and write that table, so the rest of the pipeline never has to think about HTTP
or the anon key (one source of truth — DRY).

It is deliberately tiny: Python standard library only (``urllib``), no pip
installs, no Supabase client. Everything goes through the Supabase REST API
(PostgREST) using the public anon key loaded from ``.env``.

    from rail import list_queued, get_episode, claim, update_status, set_fields

    for ticket in list_queued():          # tickets waiting to be built
        row = claim(ticket["id"])         # queued -> building (only if queued)
        if row:                           # someone else may have grabbed it
            ... do the work ...
            set_fields(row["id"], {"video_url": url})
            update_status(row["id"], "awaiting_render")

CLI (handy for testing):

    python rail.py list                 # list queued tickets
    python rail.py all                  # list every ticket
    python rail.py get <id>
    python rail.py claim <id>
    python rail.py status <id> <status>
    python rail.py config               # show config is loaded (no secrets)
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

# ---------------------------------------------------------------------------
# The status vocabulary — THE contract. Keep in sync with docs/RAIL-INTEGRATION.md.
# awaiting_* means "a human does the next step"; everything else is a bot state.
# ---------------------------------------------------------------------------
STATUSES = (
    "queued",           # a ticket exists, nobody has started
    "building",         # a worker has claimed it and is scripting/assembling inputs
    "awaiting_render",  # HUMAN/HeyGen step: waiting on the avatar render
    "rendering",        # render in progress
    "awaiting_cover",   # HUMAN step: pick the cover
    "assembling",       # stitching the final video
    "revising",         # changes requested, being reworked
    "awaiting_approval",# HUMAN step: waiting for sign-off
    "ready",            # approved, ready to publish
    "published",        # live on YouTube
)

TABLE = "episodes"


# ---------------------------------------------------------------------------
# Config — load .env once (no dependency on python-dotenv).
# ---------------------------------------------------------------------------
def _load_env() -> None:
    """Read key=value lines from a sibling .env into os.environ (if not already set)."""
    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip())


_load_env()

SUPABASE_URL = os.environ.get("SUPABASE_URL", "").rstrip("/")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")


def _require_config() -> None:
    if not SUPABASE_URL or not SUPABASE_ANON_KEY:
        raise RuntimeError(
            "Missing SUPABASE_URL / SUPABASE_ANON_KEY. Copy .env.example to .env "
            "and fill it in (see docs/RAIL-INTEGRATION.md)."
        )


# ---------------------------------------------------------------------------
# The one HTTP helper everything else is built on.
# ---------------------------------------------------------------------------
def _request(method: str, params: dict | None = None, body=None, *, return_rows=True):
    """Make one PostgREST call against the episodes table and return parsed JSON.

    method       HTTP verb: GET / POST / PATCH / DELETE
    params       querystring filters, e.g. {"status": "eq.queued"}
    body         python object serialised to JSON for POST/PATCH
    return_rows  ask PostgREST to return the affected rows (Prefer header)
    """
    _require_config()
    url = f"{SUPABASE_URL}/rest/v1/{TABLE}"
    if params:
        url += "?" + urllib.parse.urlencode(params)

    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {
        "apikey": SUPABASE_ANON_KEY,
        "Authorization": f"Bearer {SUPABASE_ANON_KEY}",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    if return_rows:
        # return the row(s) we just changed instead of an empty 204
        headers["Prefer"] = "return=representation"

    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req) as resp:
            text = resp.read().decode("utf-8")
    except urllib.error.HTTPError as err:
        detail = err.read().decode("utf-8", "replace")
        raise RuntimeError(f"Supabase {method} {err.code}: {detail}") from None

    return json.loads(text) if text else []


# ---------------------------------------------------------------------------
# Public API — the five verbs the pipeline uses.
# ---------------------------------------------------------------------------
def list_queued() -> list[dict]:
    """Return all tickets currently waiting to be built (status == 'queued')."""
    return _request("GET", {"status": "eq.queued", "order": "created_at.asc"})


def get_episode(episode_id: str) -> dict | None:
    """Return one ticket by id, or None if it doesn't exist."""
    rows = _request("GET", {"id": f"eq.{episode_id}", "limit": "1"})
    return rows[0] if rows else None


def claim(episode_id: str) -> dict | None:
    """Atomically move a ticket queued -> building.

    Filtered on ``status=eq.queued`` so two workers can't both grab the same
    ticket: whoever's PATCH matches the still-queued row wins and gets the row
    back; the loser matches nothing and gets None.
    """
    rows = _request(
        "PATCH",
        {"id": f"eq.{episode_id}", "status": "eq.queued"},
        {"status": "building"},
    )
    return rows[0] if rows else None


def update_status(episode_id: str, status: str) -> dict | None:
    """Set a ticket's status. Rejects anything outside the vocabulary."""
    if status not in STATUSES:
        raise ValueError(f"Unknown status {status!r}. Allowed: {', '.join(STATUSES)}")
    rows = _request("PATCH", {"id": f"eq.{episode_id}"}, {"status": status})
    return rows[0] if rows else None


def set_fields(episode_id: str, fields: dict) -> dict | None:
    """Update arbitrary columns on a ticket, e.g. video_url / ebook_url / notes."""
    if not fields:
        raise ValueError("set_fields called with no fields")
    rows = _request("PATCH", {"id": f"eq.{episode_id}"}, fields)
    return rows[0] if rows else None


# ---------------------------------------------------------------------------
# Extras used by tests / tooling (not part of the everyday pipeline verbs).
# ---------------------------------------------------------------------------
def list_all() -> list[dict]:
    """Return every ticket, oldest first (handy for inspecting the rail)."""
    return _request("GET", {"order": "created_at.asc"})


def create_episode(fields: dict) -> dict:
    """Insert a new ticket and return it. status defaults to 'queued' in the DB."""
    rows = _request("POST", None, fields)
    return rows[0]


def delete_episode(episode_id: str) -> None:
    """Remove a ticket (used to clean up test rows)."""
    _request("DELETE", {"id": f"eq.{episode_id}"}, return_rows=False)


# ---------------------------------------------------------------------------
# Tiny CLI.
# ---------------------------------------------------------------------------
def _print(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def main(argv: list[str]) -> int:
    cmd = argv[0] if argv else "list"

    if cmd == "config":
        # Prove config is loaded without ever printing the key.
        ok = bool(SUPABASE_URL and SUPABASE_ANON_KEY)
        print(f"SUPABASE_URL     = {SUPABASE_URL or '(missing)'}")
        print(f"SUPABASE_ANON_KEY= {'loaded (' + str(len(SUPABASE_ANON_KEY)) + ' chars)' if SUPABASE_ANON_KEY else '(missing)'}")
        return 0 if ok else 1

    if cmd == "list":
        _print(list_queued())
    elif cmd == "all":
        _print(list_all())
    elif cmd == "get":
        _print(get_episode(argv[1]))
    elif cmd == "claim":
        _print(claim(argv[1]))
    elif cmd == "status":
        _print(update_status(argv[1], argv[2]))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
