"""Страница статуса и /health для мониторинга."""
import html
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import HTMLResponse, JSONResponse

from .config import Settings
from .storage import Store
from .sync import utcnow

MSK = timezone(timedelta(hours=3))
RED_STATUSES = {"no_file": "Файла нет", "empty_file": "Файл пустой", "error": "Ошибка прохода"}
KIND_TITLES = {
    "wb_rejected": "Не приняты WB",
    "over_reserved": "Заказов на полке больше, чем в файле — отправлен 0, проверьте учёт",
    "zeroed": "Отрицательный остаток в файле — на WB отправлен 0, проверьте учёт",
    "skipped": "Размер пропущен (несколько баркодов на размер)",
    "not_found": "Нет на WB (пропущены)",
    "bad_row": "Плохие строки файла (пропущены)",
}
STATUS_TITLES = {"ok": "ок", "partial": "есть проблемы", **{k: v.lower() for k, v in RED_STATUSES.items()}}


@dataclass
class Health:
    level: str  # green | yellow | red
    reasons: list[str] = field(default_factory=list)
    last_run: dict | None = None
    runs_last_hour: int = 0
    file_age_sec: float | None = None


def evaluate(settings: Settings, store: Store, now: datetime) -> Health:
    runs = store.last_runs(1)
    h = Health("green", last_run=runs[0] if runs else None)
    h.runs_last_hour = store.count_runs_since((now - timedelta(hours=1)).isoformat())
    path = Path(settings.stocks_file)
    if path.is_file():
        h.file_age_sec = now.timestamp() - path.stat().st_mtime

    red: list[str] = []
    if not runs:
        red.append("Проходов ещё не было")
    else:
        last = runs[0]
        age = (now - datetime.fromisoformat(last["finished_at"])).total_seconds()
        if age > settings.stale_run_sec:
            red.append(f"Сервис не обновлял остатки {int(age // 60)} мин")
        if last["status"] in RED_STATUSES:
            red.append(f"{RED_STATUSES[last['status']]}: {last['message']}")
    if h.file_age_sec is not None and h.file_age_sec > settings.stale_file_sec:
        red.append(f"Файл склада не обновлялся {int(h.file_age_sec // 60)} мин — на WB уходят старые остатки")
    if red:
        h.level, h.reasons = "red", red
    elif runs[0]["status"] == "partial":
        last = runs[0]
        h.level = "yellow"
        h.reasons = [f"Не приняты WB: {last['failed']}, нет на WB: {last['not_found']}, "
                     f"плохих строк в файле: {last['rows_bad']}; подробности — в списках ниже"]
    return h


def create_app(settings: Settings, store: Store, now=utcnow) -> FastAPI:
    app = FastAPI(title="WB stocks sync", docs_url=None, redoc_url=None)

    @app.get("/health")
    def health():
        h = evaluate(settings, store, now())
        return JSONResponse(h.__dict__, status_code=503 if h.level == "red" else 200)

    @app.get("/", response_class=HTMLResponse)
    def index():
        h = evaluate(settings, store, now())
        runs = store.last_runs(20)
        problems = store.problems(runs[0]["id"]) if runs else []
        return render(h, runs, problems)

    return app


def _t(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone(MSK).strftime("%d.%m %H:%M:%S") if iso else "—"


def render(h: Health, runs: list[dict], problems: list[dict]) -> str:
    e = html.escape
    title = {"green": "Всё в порядке", "yellow": "Работает, есть проблемы", "red": "Внимание"}[h.level]
    reasons = "".join(f"<li>{e(r)}</li>" for r in h.reasons)
    last = h.last_run or {}
    file_age = f"{int(h.file_age_sec // 60)} мин назад" if h.file_age_sec is not None else "файла нет"
    metrics = [
        ("Последний проход", _t(last.get("finished_at"))),
        ("Проходов за час", h.runs_last_hour),
        ("Файл склада изменён", file_age),
        ("Строк в файле / плохих", f"{last.get('rows_total', 0)} / {last.get('rows_bad', 0)}"),
        ("Отправлено / обновлено на WB", f"{last.get('sent', 0)} / {last.get('updated', 0)}"),
        ("Вычтено: собраны, но не отгружены", f"{last.get('reserved', 0)} шт."),
        ("Не принято WB", last.get("failed", 0)),
        ("Не найдено на WB", last.get("not_found", 0)),
    ]
    metrics_html = "".join(f"<tr><th>{e(k)}</th><td>{e(str(v))}</td></tr>" for k, v in metrics)

    sections = []
    for kind, kind_title in KIND_TITLES.items():
        rows = [p for p in problems if p["kind"] == kind]
        if not rows:
            continue
        body = "".join(
            f"<tr><td>{e(str(p['line'] or ''))}</td><td>{e(p['barcode'])}</td><td>{e(p['value'])}</td><td>{e(p['reason'])}</td></tr>"
            for p in rows
        )
        sections.append(
            f"<details open><summary>{e(kind_title)}: {len(rows)}</summary><table>"
            f"<tr><th>Строка</th><th>Баркод</th><th>Остаток</th><th>Причина</th></tr>{body}</table></details>"
        )
    history = "".join(
        f"<tr><td>{_t(r['finished_at'])}</td><td>{e(STATUS_TITLES.get(r['status'], r['status']))}</td>"
        f"<td>{r['updated']}/{r['sent']}</td><td>{r['failed']}</td><td>{r['not_found']}</td><td>{r['rows_bad']}</td>"
        f"<td>{e(r['message'])}</td></tr>"
        for r in runs
    )
    return f"""<!DOCTYPE html><html lang="ru"><head><meta charset="utf-8">
<meta http-equiv="refresh" content="30"><title>Остатки WB — {e(title)}</title>
<style>
body{{font-family:system-ui,sans-serif;margin:24px;max-width:1100px;color:#222}}
.banner{{padding:16px;border-radius:8px;color:#fff;margin-bottom:16px}}
.green{{background:#2e7d32}}.yellow{{background:#b26a00}}.red{{background:#c62828}}
.banner h1{{margin:0;font-size:22px}}.banner ul{{margin:8px 0 0}}
table{{border-collapse:collapse;margin:8px 0 16px}}td,th{{border:1px solid #ddd;padding:4px 8px;text-align:left;font-size:14px}}
summary{{font-weight:600;cursor:pointer;margin-top:8px}}
</style></head><body>
<div class="banner {h.level}"><h1>{e(title)}</h1><ul>{reasons}</ul></div>
<table>{metrics_html}</table>
{''.join(sections)}
<h2>Последние проходы</h2>
<table><tr><th>Время (МСК)</th><th>Статус</th><th>Обновлено/отправлено</th><th>Не принято</th><th>Не найдено</th><th>Плохих строк</th><th>Сообщение</th></tr>{history}</table>
</body></html>"""
