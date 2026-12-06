"""python -m stocksync run|once|check"""
import argparse
import logging
import sys
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import ConfigError, Settings
from .csv_parser import decode, parse_stocks
from .storage import Store
from .sync import Syncer
from .wb_client import WBClient, WBError

log = logging.getLogger("stocksync")


def setup_logging(log_dir: str) -> None:
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s")

    def rotating(name: str) -> RotatingFileHandler:
        h = RotatingFileHandler(Path(log_dir) / name, maxBytes=20 * 1024 * 1024, backupCount=5, encoding="utf-8")
        h.setFormatter(fmt)
        return h

    root = logging.getLogger("stocksync")
    root.setLevel(logging.INFO)
    console = logging.StreamHandler()
    console.setFormatter(fmt)
    console.addFilter(lambda r: r.name != "stocksync.http")  # полные запросы — только в файл
    root.addHandler(console)
    root.addHandler(rotating("service.log"))
    http = logging.getLogger("stocksync.http")
    http.addHandler(rotating("requests.log"))
    http.propagate = False


def loop(syncer: Syncer, interval: float, stop: threading.Event) -> None:
    while not stop.is_set():
        started = time.monotonic()
        try:
            syncer.run_once()
        except Exception:  # напр. БД недоступна: цикл не останавливаем, /health покрасится сам
            log.exception("проход упал")
        stop.wait(max(0.0, interval - (time.monotonic() - started)))


def cmd_run(s: Settings) -> int:
    import uvicorn

    from .web import create_app

    store = Store(s.db_path)
    syncer = Syncer(s, WBClient(s), store)
    stop = threading.Event()
    threading.Thread(target=loop, args=(syncer, s.interval_sec, stop), daemon=True, name="sync").start()
    log.info("страница статуса: http://localhost:%d/", s.port)
    try:
        uvicorn.run(create_app(s, store), host=s.host, port=s.port, log_level="warning")
    finally:
        stop.set()
    return 0


def cmd_once(s: Settings) -> int:
    r = Syncer(s, WBClient(s), Store(s.db_path)).run_once()
    print(f"status={r.status} строк={r.rows_total} плохих={r.rows_bad} отправлено={r.sent} "
          f"обновлено={r.updated} не_прошло={r.failed} не_найдено={r.not_found} {r.message}")
    for p in r.problems:
        print(f"  [{p.kind}] строка={p.line or '-'} баркод={p.barcode} остаток={p.value}: {p.reason}")
    return 0 if r.status in ("ok", "partial") else 1


def cmd_check(s: Settings) -> int:
    """Только чтение: доступ к API, склады, карточки, файл. На WB ничего не меняет."""
    c = WBClient(s)
    ok = True
    for name, fn in [
        ("ping", c.ping),
        ("склады", lambda: [(w["id"], w.get("name")) for w in c.list_warehouses()]),
        ("баркодов в карточках", lambda: len(c.fetch_barcode_map())),
    ]:
        try:
            print(f"OK   {name}: {fn()}")
        except WBError as e:
            ok = False
            print(f"FAIL {name}: {e} {e.body[:300]}")
    path = Path(s.stocks_file)
    if path.is_file():
        p = parse_stocks(decode(path.read_bytes()))
        print(f"OK   файл {path}: строк={p.data_rows} корректных={len(p.stocks)} плохих={len(p.bad_rows)}")
    else:
        ok = False
        print(f"FAIL файл {path} не найден")
    return 0 if ok else 1


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # консоль Windows
    ap = argparse.ArgumentParser(prog="stocksync", description="Синхронизация остатков склада с WB (FBS)")
    ap.add_argument("command", choices=["run", "once", "check"], nargs="?", default="run",
                    help="run — сервис со страницей статуса (по умолчанию); once — один проход; check — проверка доступа без записи")
    args = ap.parse_args()
    try:
        s = Settings.from_env()
    except (ConfigError, ValueError) as e:
        print(f"Ошибка настройки: {e}", file=sys.stderr)
        return 2
    setup_logging(s.log_dir)
    return {"run": cmd_run, "once": cmd_once, "check": cmd_check}[args.command](s)


if __name__ == "__main__":
    sys.exit(main())
