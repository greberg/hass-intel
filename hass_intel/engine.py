"""Orchestrates one analysis run: digest -> LLM -> proposals -> report -> notify."""

from __future__ import annotations

import asyncio
import logging
import time

from . import reporting
from .collector import sync_diagnostics
from .config import Settings
from .db import Database
from .ha_client import HAClient
from .llm import analyze_digest
from .patterns import DAY, build_digest, resolve_tz

log = logging.getLogger(__name__)


class AnalysisEngine:
    def __init__(self, settings: Settings, db: Database, ha: HAClient | None):
        self.settings = settings
        self.db = db
        self.ha = ha
        self._lock = asyncio.Lock()
        self.running = False

    async def run(self, days: int | None = None, use_llm: bool = True, send_notifications: bool = True) -> int:
        async with self._lock:
            self.running = True
            try:
                return await self._run(days or self.settings.lookback_days, use_llm, send_notifications)
            finally:
                self.running = False

    async def _run(self, days: int, use_llm: bool, send_notifications: bool) -> int:
        end = time.time()
        start = max(end - days * DAY, self.db.first_event_ts() or end)
        tz = resolve_tz(self.db, self.settings.timezone)
        if self.ha is not None:
            try:  # fresh automation results and error log for this analysis
                async with self.ha.websocket() as ws:
                    await sync_diagnostics(ws, self.db)
            except Exception as exc:  # noqa: BLE001
                log.warning("Could not refresh diagnostics from HA: %s", exc)
        log.info("Building digest for the last %.1f days", (end - start) / DAY)
        digest = await asyncio.to_thread(build_digest, self.db, start, end, tz, self.settings.ignore,
            self.settings.energy_signatures)

        result, error = None, None
        if use_llm:
            if digest["overview"]["state_changes"] < 50:
                error = "not enough data yet (fewer than 50 state changes)"
            else:
                try:
                    result = await analyze_digest(self.settings, digest)
                except Exception as exc:  # noqa: BLE001 - fall back to statistics-only report
                    error = f"{type(exc).__name__}: {exc}"
                    log.error("AI analysis failed: %s", error)

        analysis_id = self.db.save_analysis(
            start, end, result.get("_model") if result else None, digest, result, error
        )
        new_proposals, all_proposals = [], []
        for p in (result or {}).get("proposals", []):
            existing = self.db.proposal_by_fingerprint(p["title"], p.get("entities") or [])
            pid = self.db.upsert_proposal(analysis_id, p)
            if pid is None:
                continue  # previously dismissed
            all_proposals.append(p)
            if existing is None:
                new_proposals.append(p)

        report = reporting.render_report(digest, result, error, all_proposals)
        path = reporting.write_report(self.settings, report, analysis_id)
        self.db.set_analysis_report(analysis_id, path)
        log.info("Analysis %d complete: %d proposals (%d new), report %s",
                 analysis_id, len(all_proposals), len(new_proposals), path)

        if send_notifications:
            await reporting.notify(self.ha, self.settings, result, error, new_proposals)
        return analysis_id
