"""Read-only search of persisted CLI tasks; never open a live TaskStore here."""

from __future__ import annotations

import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path


def search(path: Path, query: str, status: str | None, limit: int) -> list[dict]:
    try:
        path.stat()
    except FileNotFoundError:
        return []
    # Do not create a profile or run schema setup when inspecting an older store.
    with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=1)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA trusted_schema=OFF")
        needle = query.casefold()
        db.create_function("matches", 1, lambda s: needle in s.casefold())
        rows = db.execute(
            """SELECT id, title, status FROM tasks
               WHERE (:status IS NULL OR status = :status)
                 AND (:empty OR matches(title) OR id IN (
                     SELECT task_id FROM notes WHERE matches(text)
                 ))
               ORDER BY id DESC LIMIT :limit""",
            {"status": status, "empty": not needle, "limit": limit},
        )
        return [dict(row) for row in rows]


def show(args, data_dir: str) -> int:
    try:
        tasks = search(Path(data_dir) / "tasks.sqlite", args.query, args.status, args.limit)
    except (sqlite3.Error, OSError) as exc:
        print(f"cannot read CLI task history: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(tasks))
    elif not tasks:
        print("No matching CLI tasks.")
    else:
        for task in tasks:
            title = "".join(c if c.isprintable() else " " for c in task["title"])
            print(f"#{task['id']} [{task['status']}] {title}")
    return 0
