"""SQLite storage for events, entity metadata, analyses and proposals."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY,
    ts          REAL NOT NULL,
    event_type  TEXT NOT NULL,
    entity_id   TEXT,
    domain      TEXT,
    old_state   TEXT,
    new_state   TEXT,
    attributes  TEXT,
    context_id  TEXT,
    user_id     TEXT,
    parent_id   TEXT,
    origin      TEXT,
    data        TEXT
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts);
CREATE INDEX IF NOT EXISTS idx_events_entity_ts ON events(entity_id, ts);
CREATE INDEX IF NOT EXISTS idx_events_type_ts ON events(event_type, ts);

CREATE TABLE IF NOT EXISTS entities (
    entity_id    TEXT PRIMARY KEY,
    name         TEXT,
    domain       TEXT,
    area         TEXT,
    device_class TEXT,
    unit         TEXT,
    state        TEXT,
    updated      REAL
);

CREATE TABLE IF NOT EXISTS entity_refs (
    entity_id TEXT NOT NULL,
    source    TEXT NOT NULL,
    PRIMARY KEY (entity_id, source)
);

CREATE TABLE IF NOT EXISTS entity_updates (
    entity_id TEXT NOT NULL,
    day       TEXT NOT NULL,
    updates   INTEGER NOT NULL,
    PRIMARY KEY (entity_id, day)
);

CREATE TABLE IF NOT EXISTS energy_events (
    id         INTEGER PRIMARY KEY,
    start      REAL NOT NULL,
    end        REAL,
    phases     TEXT,
    deltas     TEXT,
    power      REAL,
    best       TEXT,
    best_prob  REAL,
    probs      TEXT,
    reason     TEXT,
    kwh        REAL
);
CREATE INDEX IF NOT EXISTS idx_energy_events_start ON energy_events(start);

CREATE TABLE IF NOT EXISTS energy_labels (
    event_id   INTEGER PRIMARY KEY,
    label      TEXT NOT NULL,          -- appliance id, or "none" (not one of the appliances)
    ts         REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS energy_daily (
    day TEXT NOT NULL,
    key TEXT NOT NULL,
    kwh REAL NOT NULL,
    PRIMARY KEY (day, key)
);

CREATE TABLE IF NOT EXISTS energy_totals (
    key     TEXT PRIMARY KEY,
    kwh     REAL NOT NULL,
    updated REAL
);

CREATE TABLE IF NOT EXISTS automations (
    entity_id      TEXT PRIMARY KEY,
    name           TEXT,
    config_id      TEXT,
    state          TEXT,
    last_triggered TEXT,
    config         TEXT
);

CREATE TABLE IF NOT EXISTS automation_traces (
    run_id     TEXT PRIMARY KEY,
    automation TEXT,
    ts         REAL,
    state      TEXT,
    execution  TEXT,
    error      TEXT,
    last_step  TEXT
);
CREATE INDEX IF NOT EXISTS idx_traces_ts ON automation_traces(ts);

CREATE TABLE IF NOT EXISTS ha_log (
    key        TEXT PRIMARY KEY,
    level      TEXT,
    logger     TEXT,
    message    TEXT,
    source     TEXT,
    exception  TEXT,
    count      INTEGER,
    first_ts   REAL,
    last_ts    REAL
);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS analyses (
    id           INTEGER PRIMARY KEY,
    ts           REAL NOT NULL,
    period_start REAL,
    period_end   REAL,
    model        TEXT,
    digest       TEXT,
    result       TEXT,
    error        TEXT,
    report_path  TEXT
);

CREATE TABLE IF NOT EXISTS proposals (
    id               INTEGER PRIMARY KEY,
    analysis_id      INTEGER,
    created          REAL NOT NULL,
    updated          REAL NOT NULL,
    fingerprint      TEXT UNIQUE,
    category         TEXT,
    title            TEXT,
    rationale        TEXT,
    evidence         TEXT,
    confidence       TEXT,
    impact           TEXT,
    entities         TEXT,
    automation_yaml  TEXT,
    status           TEXT NOT NULL DEFAULT 'new',
    times_proposed   INTEGER NOT NULL DEFAULT 1,
    ha_automation_id TEXT
);
"""

EVENT_COLUMNS = (
    "ts", "event_type", "entity_id", "domain", "old_state", "new_state",
    "attributes", "context_id", "user_id", "parent_id", "origin", "data",
)

PROPOSAL_STATUSES = ("new", "accepted", "dismissed", "installed")

# Columns added after the first release; created on startup when missing
ENTITY_EXTRA_COLUMNS = {
    "platform": "TEXT", "device": "TEXT", "disabled_by": "TEXT", "hidden_by": "TEXT",
    "entity_category": "TEXT", "last_changed": "REAL", "restored": "INTEGER", "in_states": "INTEGER",
}
ENTITY_FIELDS = (
    "entity_id", "name", "domain", "area", "device_class", "unit", "state", "updated", *ENTITY_EXTRA_COLUMNS,
)


def proposal_fingerprint(title: str, entities: Iterable[str]) -> str:
    """Stable identity for a proposal so repeated suggestions merge."""
    words = sorted(set(re.findall(r"[a-z0-9]+", title.lower())))
    key = " ".join(words) + "|" + ",".join(sorted(set(entities)))
    return hashlib.sha1(key.encode()).hexdigest()[:16]


class Database:
    def __init__(self, path: str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.executescript(SCHEMA)
        self._lock = threading.RLock()
        self._migrate()

    def _migrate(self) -> None:
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(entities)").fetchall()}
        for col, typ in ENTITY_EXTRA_COLUMNS.items():
            if col not in have:
                self.conn.execute(f"ALTER TABLE entities ADD COLUMN {col} {typ}")
        have = {r["name"] for r in self.conn.execute("PRAGMA table_info(energy_events)").fetchall()}
        if "kwh" not in have:
            self.conn.execute("ALTER TABLE energy_events ADD COLUMN kwh REAL")

    def close(self) -> None:
        self.conn.close()

    def _exec(self, sql: str, params: Iterable[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            return self.conn.execute(sql, tuple(params))

    def _query(self, sql: str, params: Iterable[Any] = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self.conn.execute(sql, tuple(params)).fetchall()]

    # -- meta -------------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        rows = self._query("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0]["value"] if rows else default

    def set_meta(self, key: str, value: str) -> None:
        self._exec(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    # -- events -----------------------------------------------------------
    def insert_events(self, rows: Iterable[dict]) -> int:
        values = [tuple(r.get(c) for c in EVENT_COLUMNS) for r in rows]
        if not values:
            return 0
        placeholders = ",".join("?" for _ in EVENT_COLUMNS)
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                f"INSERT INTO events({','.join(EVENT_COLUMNS)}) VALUES({placeholders})", values
            )
            self.conn.execute("COMMIT")
        return len(values)

    def insert_event(self, row: dict) -> None:
        self.insert_events([row])

    def state_changes(self, start: float, end: float) -> list[dict]:
        return self._query(
            "SELECT * FROM events WHERE event_type = 'state_changed' AND ts >= ? AND ts < ? "
            "ORDER BY ts, id",
            (start, end),
        )

    def events_of_type(self, event_type: str, start: float, end: float) -> list[dict]:
        return self._query(
            "SELECT * FROM events WHERE event_type = ? AND ts >= ? AND ts < ? ORDER BY ts, id",
            (event_type, start, end),
        )

    def event_stats(self, since: float) -> dict:
        rows = self._query(
            "SELECT event_type, COUNT(*) AS n FROM events WHERE ts >= ? GROUP BY event_type "
            "ORDER BY n DESC",
            (since,),
        )
        total = self._query("SELECT COUNT(*) AS n, MIN(ts) AS first FROM events")[0]
        return {"by_type": rows, "total": total["n"], "first_ts": total["first"]}

    def first_event_ts(self) -> float | None:
        return self._query("SELECT MIN(ts) AS t FROM events")[0]["t"]

    def hourly_activity(self, since: float) -> list[dict]:
        return self._query(
            "SELECT CAST((ts - ?) / 3600 AS INTEGER) AS bucket, COUNT(*) AS n FROM events "
            "WHERE ts >= ? AND event_type = 'state_changed' GROUP BY bucket ORDER BY bucket",
            (since, since),
        )

    def prune(self, before: float) -> int:
        cur = self._exec("DELETE FROM events WHERE ts < ?", (before,))
        self._exec("DELETE FROM automation_traces WHERE ts < ?", (before,))
        self._exec("DELETE FROM ha_log WHERE last_ts < ?", (before,))
        day = time.strftime("%Y-%m-%d", time.gmtime(before))
        self._exec("DELETE FROM entity_updates WHERE day < ?", (day,))
        # labelled events are training data for the energy model and are kept
        self._exec("DELETE FROM energy_events WHERE start < ? AND id NOT IN (SELECT event_id FROM energy_labels)",
                   (before,))
        # energy_daily is tiny and is kept for year-over-year comparisons
        return cur.rowcount

    # -- entities / automations -------------------------------------------
    def upsert_entities(self, entities: Iterable[dict], replace: bool = False) -> None:
        """Insert/update entity metadata. replace=True also drops entities HA no longer has."""
        now = time.time()
        values = []
        for e in entities:
            row = {**e, "domain": e["entity_id"].split(".", 1)[0], "updated": now}
            row.setdefault("in_states", 1)
            values.append(tuple(row.get(f) for f in ENTITY_FIELDS))
        cols = ",".join(ENTITY_FIELDS)
        updates = ",".join(f"{f}=excluded.{f}" for f in ENTITY_FIELDS[1:])
        with self._lock:
            self.conn.execute("BEGIN")
            if replace:
                self.conn.execute("DELETE FROM entities")
            self.conn.executemany(
                f"INSERT INTO entities({cols}) VALUES({','.join('?' for _ in ENTITY_FIELDS)}) "
                f"ON CONFLICT(entity_id) DO UPDATE SET {updates}",
                values,
            )
            self.conn.execute("COMMIT")

    def replace_refs(self, refs: Iterable[tuple[str, str]]) -> None:
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.execute("DELETE FROM entity_refs")
            self.conn.executemany("INSERT OR IGNORE INTO entity_refs(entity_id, source) VALUES(?, ?)", list(refs))
            self.conn.execute("COMMIT")

    def refs(self) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for r in self._query("SELECT entity_id, source FROM entity_refs ORDER BY source"):
            out.setdefault(r["entity_id"], []).append(r["source"])
        return out

    def add_update_counts(self, counts: dict[tuple[str, str], int]) -> None:
        if not counts:
            return
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO entity_updates(entity_id, day, updates) VALUES(?,?,?) "
                "ON CONFLICT(entity_id, day) DO UPDATE SET updates = updates + excluded.updates",
                [(eid, day, n) for (eid, day), n in counts.items()],
            )
            self.conn.execute("COMMIT")

    def update_rates(self, since_day: str) -> dict[str, dict]:
        """entity_id -> {updates, days} counted since since_day (YYYY-MM-DD, UTC)."""
        rows = self._query(
            "SELECT entity_id, SUM(updates) AS updates, COUNT(*) AS days FROM entity_updates "
            "WHERE day >= ? GROUP BY entity_id",
            (since_day,),
        )
        return {r["entity_id"]: r for r in rows}

    def counted_days(self, since_day: str) -> int:
        return self._query(
            "SELECT COUNT(DISTINCT day) AS n FROM entity_updates WHERE day >= ?", (since_day,)
        )[0]["n"]

    def changed_entities(self, start: float, end: float) -> set[str]:
        """Entities with at least one stored state change in the window."""
        return {
            r["entity_id"] for r in self._query(
                "SELECT DISTINCT entity_id FROM events WHERE event_type = 'state_changed' "
                "AND ts >= ? AND ts < ? AND entity_id IS NOT NULL",
                (start, end),
            )
        }

    def entities_with_valid_state(self, start: float, end: float) -> set[str]:
        """Entities that had a usable (not unavailable/unknown) state at some point in the window."""
        return {
            r["entity_id"] for r in self._query(
                "SELECT DISTINCT entity_id FROM events WHERE event_type = 'state_changed' "
                "AND ts >= ? AND ts < ? AND entity_id IS NOT NULL AND ("
                "new_state NOT IN ('unavailable', 'unknown') OR "
                "old_state NOT IN ('unavailable', 'unknown'))",
                (start, end),
            )
        }

    def entities(self) -> dict[str, dict]:
        return {r["entity_id"]: r for r in self._query("SELECT * FROM entities")}

    def replace_automations(self, automations: Iterable[dict]) -> None:
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.execute("DELETE FROM automations")
            self.conn.executemany(
                "INSERT INTO automations(entity_id, name, config_id, state, last_triggered, config) "
                "VALUES(?,?,?,?,?,?)",
                [
                    (
                        a["entity_id"], a.get("name"), a.get("config_id"), a.get("state"),
                        a.get("last_triggered"), json.dumps(a.get("config")) if a.get("config") else None,
                    )
                    for a in automations
                ],
            )
            self.conn.execute("COMMIT")

    def automations(self) -> list[dict]:
        rows = self._query("SELECT * FROM automations ORDER BY name")
        for r in rows:
            r["config"] = json.loads(r["config"]) if r["config"] else None
        return rows

    # -- diagnostics ------------------------------------------------------
    def upsert_traces(self, traces: Iterable[dict]) -> None:
        values = [
            (t["run_id"], t.get("automation"), t.get("ts"), t.get("state"), t.get("execution"),
             t.get("error"), t.get("last_step"))
            for t in traces if t.get("run_id")
        ]
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO automation_traces(run_id, automation, ts, state, execution, error, last_step) "
                "VALUES(?,?,?,?,?,?,?) ON CONFLICT(run_id) DO UPDATE SET state=excluded.state, "
                "execution=excluded.execution, error=excluded.error, last_step=excluded.last_step",
                values,
            )
            self.conn.execute("COMMIT")

    def traces(self, start: float, end: float) -> list[dict]:
        return self._query(
            "SELECT * FROM automation_traces WHERE ts >= ? AND ts < ? ORDER BY ts", (start, end)
        )

    def upsert_log_entries(self, entries: Iterable[dict]) -> None:
        values = [
            (e["key"], e.get("level"), e.get("logger"), e.get("message"), e.get("source"),
             e.get("exception"), e.get("count") or 1, e.get("first_ts"), e.get("last_ts"))
            for e in entries
        ]
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO ha_log(key, level, logger, message, source, exception, count, first_ts, last_ts) "
                "VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET "
                "count=MAX(ha_log.count, excluded.count), last_ts=MAX(ha_log.last_ts, excluded.last_ts), "
                "first_ts=MIN(ha_log.first_ts, excluded.first_ts), exception=excluded.exception",
                values,
            )
            self.conn.execute("COMMIT")

    def log_entries(self, since: float) -> list[dict]:
        return self._query(
            "SELECT * FROM ha_log WHERE last_ts >= ? ORDER BY CASE level WHEN 'CRITICAL' THEN 0 "
            "WHEN 'ERROR' THEN 1 WHEN 'WARNING' THEN 2 ELSE 3 END, count DESC",
            (since,),
        )

    # -- energy -----------------------------------------------------------
    def insert_energy_events(self, events: Iterable[dict]) -> None:
        values = [
            (e["start"], e["end"], json.dumps(e["phases"]), json.dumps(e["deltas"]), e["power"],
             e["best"], e["best_prob"], json.dumps(e["probs"]), e["reason"], e.get("kwh"))
            for e in events
        ]
        if not values:
            return
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO energy_events(start, end, phases, deltas, power, best, best_prob, probs, reason, kwh) "
                "VALUES(?,?,?,?,?,?,?,?,?,?)",
                values,
            )
            self.conn.execute("COMMIT")

    def energy_events(self, start: float, end: float, limit: int | None = None,
                      overlapping: bool = False) -> list[dict]:
        """Events starting in [start, end); overlapping=True also those running into it."""
        if overlapping:
            sql = "SELECT * FROM energy_events WHERE start < ? AND COALESCE(end, start) > ? ORDER BY start DESC"
            params: list = [end, start]
        else:
            sql = "SELECT * FROM energy_events WHERE start >= ? AND start < ? ORDER BY start DESC"
            params = [start, end]
        if limit:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self._query(sql, params)
        for r in rows:
            for k in ("phases", "deltas", "probs"):
                r[k] = json.loads(r[k]) if r[k] else None
        return rows

    def add_energy_daily(self, amounts: dict[tuple[str, str], float]) -> None:
        if not amounts:
            return
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO energy_daily(day, key, kwh) VALUES(?,?,?) "
                "ON CONFLICT(day, key) DO UPDATE SET kwh = kwh + excluded.kwh",
                [(day, key, kwh) for (day, key), kwh in amounts.items()],
            )
            self.conn.execute("COMMIT")

    def energy_daily(self, since_day: str) -> dict[str, float]:
        rows = self._query(
            "SELECT key, SUM(kwh) AS kwh FROM energy_daily WHERE day >= ? GROUP BY key", (since_day,)
        )
        return {r["key"]: r["kwh"] for r in rows}

    def set_energy_label(self, event_id: int, label: str | None) -> bool:
        """Label an energy event (None removes the label). False when the event doesn't exist."""
        if not self._query("SELECT 1 FROM energy_events WHERE id = ?", (event_id,)):
            return False
        if label is None:
            self._exec("DELETE FROM energy_labels WHERE event_id = ?", (event_id,))
        else:
            self._exec("INSERT INTO energy_labels(event_id, label, ts) VALUES(?,?,?) "
                       "ON CONFLICT(event_id) DO UPDATE SET label = excluded.label, ts = excluded.ts",
                       (event_id, label, time.time()))
        return True

    def energy_labels(self, event_ids: Iterable[int] | None = None) -> dict[int, str]:
        rows = self._query("SELECT event_id, label FROM energy_labels")
        wanted = set(event_ids) if event_ids is not None else None
        return {r["event_id"]: r["label"] for r in rows if wanted is None or r["event_id"] in wanted}

    def labelled_energy_events(self) -> list[dict]:
        rows = self._query(
            "SELECT e.*, l.label AS label, l.ts AS label_ts FROM energy_events e "
            "JOIN energy_labels l ON l.event_id = e.id ORDER BY e.start")
        for r in rows:
            for k in ("phases", "deltas", "probs"):
                r[k] = json.loads(r[k]) if r[k] else None
        return rows

    def energy_day(self, day: str) -> dict[str, float]:
        return {r["key"]: r["kwh"] for r in self._query("SELECT key, kwh FROM energy_daily WHERE day = ?", (day,))}

    def energy_totals(self) -> dict[str, float]:
        return {r["key"]: r["kwh"] for r in self._query("SELECT key, kwh FROM energy_totals")}

    def save_energy_totals(self, totals: dict[str, float]) -> None:
        now = time.time()
        with self._lock:
            self.conn.execute("BEGIN")
            self.conn.executemany(
                "INSERT INTO energy_totals(key, kwh, updated) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET kwh = excluded.kwh, updated = excluded.updated",
                [(k, v, now) for k, v in totals.items()],
            )
            self.conn.execute("COMMIT")

    # -- analyses ---------------------------------------------------------
    def save_analysis(
        self, period_start: float, period_end: float, model: str | None,
        digest: dict, result: dict | None, error: str | None,
    ) -> int:
        cur = self._exec(
            "INSERT INTO analyses(ts, period_start, period_end, model, digest, result, error) "
            "VALUES(?,?,?,?,?,?,?)",
            (
                time.time(), period_start, period_end, model, json.dumps(digest, default=str),
                json.dumps(result) if result is not None else None, error,
            ),
        )
        return cur.lastrowid

    def set_analysis_report(self, analysis_id: int, path: str) -> None:
        self._exec("UPDATE analyses SET report_path = ? WHERE id = ?", (path, analysis_id))

    def latest_analysis(self) -> dict | None:
        rows = self._query("SELECT * FROM analyses ORDER BY id DESC LIMIT 1")
        if not rows:
            return None
        r = rows[0]
        r["digest"] = json.loads(r["digest"]) if r["digest"] else None
        r["result"] = json.loads(r["result"]) if r["result"] else None
        return r

    # -- proposals --------------------------------------------------------
    def upsert_proposal(self, analysis_id: int, p: dict) -> int | None:
        """Insert a proposal, or refresh an existing one with the same fingerprint.

        Returns the proposal id, or None when it matched a dismissed proposal.
        """
        entities = p.get("entities") or []
        fp = proposal_fingerprint(p["title"], entities)
        now = time.time()
        existing = self._query("SELECT id, status FROM proposals WHERE fingerprint = ?", (fp,))
        fields = (
            p.get("category"), p["title"], p.get("rationale"), p.get("evidence"),
            p.get("confidence"), p.get("impact"), json.dumps(entities), p.get("automation_yaml") or "",
        )
        if existing:
            pid, status = existing[0]["id"], existing[0]["status"]
            if status == "dismissed":
                return None
            self._exec(
                "UPDATE proposals SET analysis_id=?, updated=?, category=?, title=?, rationale=?, "
                "evidence=?, confidence=?, impact=?, entities=?, automation_yaml=?, "
                "times_proposed = times_proposed + 1 WHERE id = ?",
                (analysis_id, now, *fields, pid),
            )
            return pid
        cur = self._exec(
            "INSERT INTO proposals(analysis_id, created, updated, fingerprint, category, title, "
            "rationale, evidence, confidence, impact, entities, automation_yaml) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (analysis_id, now, now, fp, *fields),
        )
        return cur.lastrowid

    def proposals(self, statuses: Iterable[str] | None = None, since: float | None = None) -> list[dict]:
        sql, params = "SELECT * FROM proposals WHERE 1=1", []
        if statuses:
            statuses = list(statuses)
            sql += f" AND status IN ({','.join('?' for _ in statuses)})"
            params += statuses
        if since is not None:
            sql += " AND updated >= ?"
            params.append(since)
        sql += (
            " ORDER BY CASE status WHEN 'new' THEN 0 WHEN 'accepted' THEN 1 WHEN 'installed' THEN 2 "
            "ELSE 3 END, updated DESC"
        )
        rows = self._query(sql, params)
        for r in rows:
            r["entities"] = json.loads(r["entities"]) if r["entities"] else []
        return rows

    def proposal_by_fingerprint(self, title: str, entities: Iterable[str]) -> dict | None:
        rows = self._query(
            "SELECT id, status FROM proposals WHERE fingerprint = ?",
            (proposal_fingerprint(title, entities),),
        )
        return rows[0] if rows else None

    def proposal(self, pid: int) -> dict | None:
        rows = self._query("SELECT * FROM proposals WHERE id = ?", (pid,))
        if not rows:
            return None
        rows[0]["entities"] = json.loads(rows[0]["entities"]) if rows[0]["entities"] else []
        return rows[0]

    def set_proposal_status(self, pid: int, status: str, ha_automation_id: str | None = None) -> None:
        if status not in PROPOSAL_STATUSES:
            raise ValueError(f"invalid status {status!r}")
        if ha_automation_id:
            self._exec(
                "UPDATE proposals SET status=?, updated=?, ha_automation_id=? WHERE id=?",
                (status, time.time(), ha_automation_id, pid),
            )
        else:
            self._exec(
                "UPDATE proposals SET status=?, updated=? WHERE id=?", (status, time.time(), pid)
            )
