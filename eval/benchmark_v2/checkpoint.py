
"""Persist completed repair attempts for a single registered benchmark configuration."""
from __future__ import annotations

from collections.abc import Callable
from contextlib import closing
import json
from pathlib import Path
import sqlite3


class TrialCheckpoint:
    def __init__(self, path: Path, configuration: dict):
        self.path = path
        configuration_json = json.dumps(configuration, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        with closing(sqlite3.connect(path, timeout=30)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            database.execute("CREATE TABLE IF NOT EXISTS run (id INTEGER PRIMARY KEY CHECK(id = 1), config TEXT NOT NULL)")
            database.execute("""CREATE TABLE IF NOT EXISTS attempts (
                task TEXT NOT NULL, trial INTEGER NOT NULL, group_id TEXT NOT NULL, row_json TEXT NOT NULL,
                PRIMARY KEY (task, trial, group_id)
            )""")
            previous = database.execute("SELECT config FROM run WHERE id = 1").fetchone()
            if previous is None:
                database.execute("INSERT INTO run (id, config) VALUES (1, ?)", (configuration_json,))
            elif previous[0] != configuration_json:
                raise ValueError("Checkpoint belongs to a different evaluation configuration")

    def run_trial(self, key: tuple[str, int, str], measure: Callable[[], dict]) -> tuple[dict, bool]:
        # Keep the reservation through the measurement. A rollback leaves an interrupted attempt absent.
        with closing(sqlite3.connect(self.path, timeout=30)) as database, database:
            database.execute("BEGIN IMMEDIATE")
            stored = database.execute("SELECT row_json FROM attempts WHERE task=? AND trial=? AND group_id=?", key).fetchone()
            if stored is not None:
                return json.loads(stored[0]), True
            row = measure()
            database.execute("INSERT INTO attempts VALUES (?, ?, ?, ?)",
                             (*key, json.dumps(row, ensure_ascii=False, allow_nan=False)))
            return row, False
