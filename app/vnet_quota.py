"""Persist the backend's V-NET request budget across local restarts and workers."""

import sqlite3
from contextlib import closing
from datetime import datetime

from app.vnet_client import MALAYSIA_TIME, VNetError


class VNetQuota:
    def __init__(self, path, daily_limit: int, monthly_limit: int):
        if daily_limit < 1 or monthly_limit < 1:
            raise ValueError("V-NET request limits must be positive.")
        self.path = path
        self.daily_limit = daily_limit
        self.monthly_limit = monthly_limit

    def reserve(self):
        day = datetime.now(MALAYSIA_TIME).date().isoformat()
        month = day[:7]
        try:
            with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(
                    "CREATE TABLE IF NOT EXISTS requests (day TEXT PRIMARY KEY, count INTEGER NOT NULL)"
                )
                daily, monthly = db.execute(
                    """SELECT COALESCE(SUM(CASE WHEN day = ? THEN count END), 0),
                              COALESCE(SUM(count), 0)
                       FROM requests WHERE day BETWEEN ? AND ?""",
                    (day, month + "-01", month + "-31"),
                ).fetchone()
                if daily >= self.daily_limit or monthly >= self.monthly_limit:
                    raise VNetError("Local V-NET request budget reached.", "429")
                db.execute(
                    """INSERT INTO requests VALUES (?, 1)
                       ON CONFLICT(day) DO UPDATE SET count = count + 1""",
                    (day,),
                )
        except sqlite3.Error:
            raise VNetError("Could not reserve a request in the V-NET budget.") from None
