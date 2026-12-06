import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from stocksync.storage import Problem, RunReport, Store
from stocksync.web import create_app

NOW = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)


def run(minutes_ago=0, **kw):
    t = (NOW - timedelta(minutes=minutes_ago)).isoformat()
    return RunReport(started_at=t, finished_at=t, **kw)


def client(settings, store, file_age_min: float | None = 0):
    if file_age_min is not None:
        p = Path(settings.stocks_file)
        p.write_text("баркод;остаток\n1;1\n", encoding="utf-8")
        ts = NOW.timestamp() - file_age_min * 60
        os.utime(p, (ts, ts))
    return TestClient(create_app(settings, store, now=lambda: NOW))


def test_green(settings):
    store = Store(settings.db_path)
    store.save_run(run(sent=5, updated=5))
    c = client(settings, store)
    r = c.get("/health")
    assert r.status_code == 200 and r.json()["level"] == "green" and r.json()["runs_last_hour"] == 1
    assert "Всё в порядке" in c.get("/").text


def test_no_runs_is_red(settings):
    assert client(settings, Store(settings.db_path)).get("/health").status_code == 503


def test_stale_run_is_red(settings):
    store = Store(settings.db_path)
    store.save_run(run(minutes_ago=10))
    r = client(settings, store).get("/health")
    assert r.status_code == 503 and "не обновлял остатки 10 мин" in r.json()["reasons"][0]


def test_no_file_is_red(settings):
    store = Store(settings.db_path)
    store.save_run(run(status="no_file", message="файл не найден"))
    r = client(settings, store, file_age_min=None).get("/health")
    assert r.status_code == 503 and "Файла нет" in r.json()["reasons"][0]


def test_stale_file_is_red(settings):
    store = Store(settings.db_path)
    store.save_run(run())
    r = client(settings, store, file_age_min=30).get("/health")
    assert r.status_code == 503 and "не обновлялся 30 мин" in r.json()["reasons"][0]


def test_partial_is_yellow_and_problems_listed(settings):
    store = Store(settings.db_path)
    store.save_run(run(status="partial", failed=1, rows_bad=1, problems=[
        Problem("wb_rejected", "222", "2", "HTTP 409: <conflict>"),
        Problem("bad_row", "111", "-1", "отрицательный остаток", 5),
    ]))
    c = client(settings, store)
    assert c.get("/health").json()["level"] == "yellow"
    page = c.get("/").text
    assert "Не приняты WB: 1" in page and "Плохие строки файла (пропущены): 1" in page
    assert "&lt;conflict&gt;" in page  # ответ WB экранирован
