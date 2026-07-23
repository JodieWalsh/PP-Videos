# The Rail — our episode notice board

The **rail** is how episode work gets picked up. It's a single Supabase table,
`episodes`, that acts as a shared notice board: each row is a **ticket** for one
video, and its `status` says where that video is in the pipeline. Claude (or any
worker) reads the rail to find work, claims a ticket, does the step, and writes
the result back.

One table, one source of truth. Everything that reads or writes it goes through
**`rail.py`** so nobody re-implements the HTTP or hard-codes the key.

---

## Connection

Config lives in `.env` (git-ignored). Copy `.env.example` to `.env` and fill in:

```
SUPABASE_URL=https://ydqzdzpyemrqttiyhpwp.supabase.co
SUPABASE_ANON_KEY=<public anon key>
```

Both are **public** values. The anon key is a browser-safe key; access is
governed by Row Level Security (see the security note at the bottom). `rail.py`
loads `.env` automatically — no `python-dotenv` needed.

The rail is reached over Supabase's REST API (PostgREST) at
`{SUPABASE_URL}/rest/v1/episodes`. `rail.py` uses only the Python standard
library (`urllib`), so there is nothing to `pip install`.

---

## The table

| column           | meaning                                                        |
|------------------|----------------------------------------------------------------|
| `id`             | uuid, primary key (auto)                                       |
| `created_at`     | when the ticket was raised (auto)                             |
| `updated_at`     | last change                                                    |
| `title`          | episode title                                                 |
| `source_url`     | the article the episode is built from                        |
| `status`         | where it is in the pipeline (see vocabulary below)           |
| `heygen_name`    | HeyGen project name                                          |
| `heygen_video_id`| HeyGen render id                                            |
| `cover_choice`   | chosen cover                                                  |
| `drive_folder`   | Google Drive folder for this episode's assets                |
| `video_url`      | finished video                                                |
| `ebook_url`      | companion e-book / lead magnet                               |
| `thumbnail_url`  | thumbnail                                                     |
| `youtube_copy`   | title/description/tags for YouTube                          |
| `notes`          | freeform notes                                               |
| `created_by`     | who raised the ticket                                        |

---

## Status vocabulary — the contract

Match these **exactly**. `awaiting_*` always means *a human does the next step*.

```
queued → building → awaiting_render → rendering → awaiting_cover
       → assembling → revising → awaiting_approval → ready → published
```

| status              | who acts | meaning                                        |
|---------------------|----------|------------------------------------------------|
| `queued`            | bot      | ticket exists, nobody has started              |
| `building`          | bot      | claimed; scripting / assembling inputs         |
| `awaiting_render`   | **human**| waiting on the HeyGen avatar render            |
| `rendering`         | bot      | render in progress                             |
| `awaiting_cover`    | **human**| pick the cover                                 |
| `assembling`        | bot      | stitching the final video                      |
| `revising`          | bot      | changes requested, being reworked              |
| `awaiting_approval` | **human**| waiting for sign-off                           |
| `ready`             | bot      | approved, ready to publish                     |
| `published`         | bot      | live on YouTube                                |

The list is also the single source of truth in code: `rail.STATUSES`.
`update_status()` refuses any value not in it, so typos can't poison the rail.

---

## `rail.py` — the helper

```python
from rail import list_queued, get_episode, claim, update_status, set_fields

for ticket in list_queued():           # every ticket with status 'queued'
    row = claim(ticket["id"])          # queued -> building, ONLY if still queued
    if row is None:
        continue                       # someone else grabbed it first
    # ... do the build step ...
    set_fields(row["id"], {"video_url": url, "notes": "first cut"})
    update_status(row["id"], "awaiting_render")
```

The five verbs:

| function                     | what it does                                                        |
|------------------------------|---------------------------------------------------------------------|
| `list_queued()`              | tickets with status `queued`, oldest first                          |
| `get_episode(id)`            | one ticket by id, or `None`                                         |
| `claim(id)`                  | set `building` **only if currently `queued`**; returns row or `None`|
| `update_status(id, status)`  | set status (validated against the vocabulary)                       |
| `set_fields(id, {...})`      | update columns like `video_url`, `ebook_url`, `thumbnail_url`, `notes` |

**Why `claim()` is safe:** it sends `PATCH ...?id=eq.<id>&status=eq.queued`. If
two workers race, only the one whose update still matches a `queued` row wins and
gets the row back; the other gets `None`. No double-building.

Helpers for tooling/tests (not everyday pipeline verbs): `list_all()`,
`create_episode({...})`, `delete_episode(id)`.

### CLI

```
python rail.py list                 # queued tickets
python rail.py all                  # every ticket
python rail.py get <id>
python rail.py claim <id>
python rail.py status <id> <status>
python rail.py config               # confirm .env loaded (never prints the key)
```

---

## Verified against the live rail

On setup we ran a full round-trip against the live table: listed the real ticket
(*Early Pace Power Factors*, `revising`), inserted a throwaway ticket, moved it
`queued → building → ready`, then deleted it — leaving the rail clean with only
the real episode. Read and write both confirmed working.

> Note: from the Claude Code **web/cloud** sandbox, direct calls to
> `*.supabase.co` are blocked by egress policy, so `rail.py`'s REST calls run
> from your **local machine**, not the cloud session. The code and config are
> identical either way.

---

## Security note — RLS is off

Row Level Security is currently **disabled** on `public.episodes`. With RLS off,
anyone holding the anon key can read or modify every row. That's acceptable for a
private, single-operator tool, but if this key ever ships somewhere less private,
enable RLS and add policies first:

```sql
ALTER TABLE public.episodes ENABLE ROW LEVEL SECURITY;
-- then add policies, e.g. allow the anon role full access, or restrict by created_by.
```

Enabling RLS **without** policies blocks all access — add the policies in the
same change.
