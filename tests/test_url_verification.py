"""Regression tests for broken-result verification."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import pytest

from platysearch import config, crawler, database, ranker, scheduler, url_verification
from platysearch.crawler import _fetch_page
from platysearch.database import get_db, init_db


@pytest.fixture(autouse=True)
def temporary_database(tmp_path, monkeypatch):
    settings = config.Settings(_env_file=None, db_path=tmp_path / "test.db", crawl_delay=0)
    monkeypatch.setattr(config, "_settings", settings)


@pytest.mark.parametrize(
    ("title", "body", "expected"),
    [
        ("Page Not Found - NASA", "404 The page is missing", True),
        ("Page not found - NASA Science", "404 The page is missing", True),
        ("Page not found: a novel", "A review of a novel", False),
        ("HTTP 404 explained", "What does 404 mean?", False),
    ],
)
def test_soft_404_requires_title_and_body(title, body, expected):
    assert url_verification.is_soft_404(title, body) is expected


@pytest.mark.asyncio
async def test_fetch_reports_missing_non_html_responses():
    class Response:
        status = 404
        headers = {"Content-Type": "text/plain"}

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

    class Session:
        def get(self, *args, **kwargs):
            return Response()

    assert await _fetch_page(Session(), "https://example.test/missing") == (404, "")


@pytest.mark.asyncio
async def test_crawler_does_not_index_http_errors_or_soft_404(monkeypatch):
    await init_db()

    async def fetch(session, url):
        if url.endswith("/missing"):
            return 404, ""
        if url.endswith("/soft"):
            return 200, "<title>Page Not Found - NASA</title><body>404 missing</body>"
        return 200, "<title>NASA</title><body>space</body>"

    async def allow(*args):
        return True

    monkeypatch.setattr(crawler, "_fetch_page", fetch)
    monkeypatch.setattr(crawler.RobotsChecker, "is_allowed", allow)
    urls = [f"https://example.test/{name}" for name in ("missing", "soft", "good")]
    assert await crawler.crawl(urls, max_pages=3) == 1
    db = await get_db()
    try:
        pages = await db.execute_fetchall("SELECT url FROM pages")
        assert [row[0] for row in pages] == ["https://example.test/good"]
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sweep_hides_missing_restores_recovered_and_preserves_transient(monkeypatch):
    await init_db()
    db = await get_db()
    try:
        await db.executemany(
            "INSERT INTO pages (url, domain, title, body, status_code) VALUES (?, ?, ?, ?, ?)",
            [
                ("https://example.test/missing", "example.test", "NASA", "space", 200),
                ("https://example.test/gone", "example.test", "NASA", "space", 200),
                ("https://example.test/soft", "example.test", "NASA", "space", 200),
                ("https://example.test/transient", "example.test", "NASA", "space", 200),
                ("https://example.test/recovered", "example.test", "Page Not Found", "404", 404),
            ],
        )
        await db.commit()
    finally:
        await db.close()

    good_html = "<html><title>NASA</title><body>space</body></html>"
    soft_html = "<html><title>Page Not Found - NASA</title><body>404 missing</body></html>"

    async def fetch(session, url):
        name = url.rsplit("/", 1)[-1]
        if name == "transient":
            raise asyncio.TimeoutError()
        return {
            "missing": (404, ""),
            "gone": (410, ""),
            "soft": (200, soft_html),
            "recovered": (200, good_html),
        }[name]

    async def allow(*args):
        return True

    monkeypatch.setattr(url_verification, "_fetch_page", fetch)
    monkeypatch.setattr(url_verification.RobotsChecker, "is_allowed", allow)

    checked, hidden, complete = await url_verification.verify_indexed_urls()
    assert (hidden, complete) == (3, True)
    assert checked >= 4
    assert not await url_verification.verification_due()
    db = await get_db()
    try:
        rows = await db.execute_fetchall("SELECT url, status_code FROM pages")
        statuses = {row[0].rsplit("/", 1)[-1]: row[1] for row in rows}
        assert statuses == {
            "missing": 404, "gone": 410, "soft": 404, "transient": 200, "recovered": 200,
        }
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_sweep_resumes_after_cancellation_and_runs_again_after_14_days(monkeypatch):
    await init_db()
    db = await get_db()
    try:
        await db.executemany(
            "INSERT INTO pages (url, domain, status_code) VALUES (?, ?, 200)",
            [(f"https://example.test/{i}", "example.test") for i in range(3)],
        )
        await db.commit()
    finally:
        await db.close()

    calls = []

    async def fetch(session, url):
        calls.append(url)
        return 200, "<html><title>OK</title><body>Working</body></html>"

    async def allow(*args):
        return True

    monkeypatch.setattr(url_verification, "_fetch_page", fetch)
    monkeypatch.setattr(url_verification.RobotsChecker, "is_allowed", allow)
    first = await url_verification.verify_indexed_urls(cancel_check=lambda: len(calls) == 1)
    assert first == (1, 0, False)
    assert await url_verification.verification_due()
    assert (await url_verification.verify_indexed_urls())[2]
    assert len(calls) == 3
    assert not await url_verification.verification_due()

    db = await get_db()
    try:
        next_due = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        await db.execute(
            "UPDATE meta SET value = ? WHERE key = ?",
            (json.dumps({"next_due_at": next_due}), "url_verification"),
        )
        await db.commit()
    finally:
        await db.close()
    assert await url_verification.verification_due()


@pytest.mark.asyncio
async def test_job_reservation_prevents_overlapping_scheduler_jobs(monkeypatch):
    started = asyncio.Event()
    release = asyncio.Event()

    async def save_job(**kwargs):
        started.set()
        await release.wait()
        return 1

    monkeypatch.setattr(database, "save_job", save_job)
    monkeypatch.setattr(scheduler, "_current_job", None)
    task = asyncio.create_task(scheduler._start_job("url_verification"))
    await started.wait()
    try:
        with pytest.raises(RuntimeError, match="already running"):
            await scheduler._start_job("full")
    finally:
        release.set()
        await task


@pytest.mark.asyncio
async def test_search_filters_broken_results_before_candidate_limit(monkeypatch):
    await init_db()
    monkeypatch.setattr(ranker, "tokenize", lambda _: ["nasa"])
    db = await get_db()
    try:
        await db.executemany(
            "INSERT INTO pages (url, domain, title, body, status_code) VALUES (?, ?, ?, ?, ?)",
            [
                (f"https://example.test/{i}", "example.test", "NASA", "space", 404)
                for i in range(201)
            ] + [("https://example.test/good", "example.test", "NASA", "space", 200)],
        )
        await db.execute("INSERT INTO terms (term) VALUES ('nasa')")
        await db.execute("INSERT INTO postings SELECT 1, id, 1, '' FROM pages")
        await db.execute(
            "INSERT INTO page_images (page_id, src_url) SELECT id, url || '.jpg' FROM pages"
        )
        await db.commit()
    finally:
        await db.close()

    for tab in ("all", "images"):
        results = await ranker.search("nasa", tab=tab)
        assert [result.url for result in results] == ["https://example.test/good"]
