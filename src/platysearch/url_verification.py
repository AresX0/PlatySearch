"""Incrementally check indexed URLs without discarding transient failures."""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

import aiohttp
import aiosqlite

from platysearch.config import get_settings
from platysearch.crawler import _fetch_page
from platysearch.database import get_db
from platysearch.parser import parse_html
from platysearch.robots import RobotsChecker

log = logging.getLogger(__name__)
_STATE_KEY = "url_verification"
_INTERVAL = timedelta(days=14)
_ERROR_TITLE = re.compile(r"^(?:404\s*[-:|]?\s*)?(?:page\s+)?not found\b", re.I)
_ERROR_BODY = re.compile(r"\b(?:404|page (?:was )?not found)\b", re.I)


def is_soft_404(title: str, body: str) -> bool:
    """Require both an error title and error text to identify a soft 404."""
    return bool(_ERROR_TITLE.search(title.strip()) and _ERROR_BODY.search(body))


def _due(state: dict, now: datetime) -> bool:
    next_due = state.get("next_due_at")
    return bool(state.get("phase") or not next_due or now >= datetime.fromisoformat(next_due))


async def verification_due() -> bool:
    db = await get_db()
    try:
        rows = await db.execute_fetchall("SELECT value FROM meta WHERE key = ?", (_STATE_KEY,))
        if not rows:
            return True
        state = json.loads(rows[0][0])
        return _due(state, datetime.now(timezone.utc))
    finally:
        await db.close()


async def verify_indexed_urls(
    max_seconds: int = 300,
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[int, int, bool]:
    """Check a time-bounded slice of a resumable, fortnightly verification sweep.

    Returns the number checked, the number newly hidden, and whether a sweep
    completed. Indexed HTTP 404/410 pages remain stored, allowing later recovery.
    """
    settings = get_settings()
    db = await get_db()
    try:
        rows = await db.execute_fetchall("SELECT value FROM meta WHERE key = ?", (_STATE_KEY,))
        state = json.loads(rows[0][0]) if rows else {}
        now = datetime.now(timezone.utc)
        if not state.get("phase"):
            if not _due(state, now):
                return 0, 0, False
            maximum = await db.execute_fetchall("SELECT COALESCE(MAX(id), 0) FROM pages")
            state = {
                "phase": "errors", "cursor": 0, "max_id": maximum[0][0],
                "next_due_at": (now + _INTERVAL).isoformat(),
            }

        checked = hidden = 0
        deadline = time.monotonic() + max_seconds
        robots = RobotsChecker(settings.user_agent)
        timeout = aiohttp.ClientTimeout(total=10)
        async with aiohttp.ClientSession(
            timeout=timeout, headers={"User-Agent": settings.user_agent}
        ) as session:
            while time.monotonic() < deadline and not (cancel_check and cancel_check()):
                priority = (
                    "AND (status_code IN (404, 410) OR lower(title) LIKE 'page not found%' "
                    "OR lower(title) LIKE '404%') "
                    if state["phase"] == "errors" else ""
                )
                pages = await db.execute_fetchall(
                    "SELECT id, url, status_code FROM pages "
                    "WHERE id > ? AND id <= ? " + priority + "ORDER BY id LIMIT 100",
                    (state["cursor"], state["max_id"]),
                )
                if not pages:
                    if state["phase"] == "errors":
                        state["phase"] = "all"
                        state["cursor"] = 0
                        continue
                    state = {"next_due_at": state["next_due_at"]}
                    await _save_state(db, state)
                    log.info(
                        "URL verification sweep completed: %d checked, %d hidden.", checked, hidden
                    )
                    return checked, hidden, True

                for page_id, url, old_status in pages:
                    if time.monotonic() >= deadline or (cancel_check and cancel_check()):
                        break
                    status = None
                    try:
                        if await robots.is_allowed(url, session):
                            await robots.wait_for_rate_limit(
                                urlparse(url).netloc, settings.crawl_delay
                            )
                            result = await _fetch_page(session, url)
                            checked += 1
                            if result is not None:
                                response_status, html = result
                                if response_status in (404, 410):
                                    status = response_status
                                elif 200 <= response_status < 300:
                                    parsed = parse_html(url, html)
                                    status = (
                                        404 if is_soft_404(parsed.title, parsed.body)
                                        else response_status
                                    )
                    except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                        log.warning("URL verification failed for %s: %s", url, exc)

                    if status is not None:
                        await db.execute(
                            "UPDATE pages SET status_code = ? WHERE id = ?", (status, page_id)
                        )
                        if status in (404, 410) and old_status not in (404, 410):
                            hidden += 1
                            log.info("URL verification hid HTTP %d: %s", status, url)
                    state["cursor"] = page_id
                    await _save_state(db, state)
        log.info("URL verification paused: %d checked, %d hidden.", checked, hidden)
        return checked, hidden, False
    finally:
        await db.close()


async def _save_state(db: aiosqlite.Connection, state: dict) -> None:
    await db.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (_STATE_KEY, json.dumps(state)),
    )
    await db.commit()
