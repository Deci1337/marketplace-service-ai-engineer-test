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
        p = parse_stocks(decode(path.read_bytes()), set(s.warehouses))
        per_wh = ", ".join(f"{n}={len(v)}" for n, v in p.stocks.items())
        print(f"OK   файл {path}: строк={p.data_rows} корректных: {per_wh} плохих={len(p.bad_rows)}")
    else:
        ok = False
        print(f"FAIL файл {path} не найден")
    return 0 if ok else 1


MARKED_ARTICLES = {"TS-0238", "TS-0545"}  # маркированные с 06.12.2026 (заказчик)


def cmd_mark(s: Settings, codes_file: str, do_apply: bool) -> int:
    """Без --apply только показывает план и ничего не меняет на WB."""
    import time
    from .marking import apply, parse_codes, plan
    from .sync import ORDERS_LOOKBACK_SEC
    c, store = WBClient(s), Store(s.db_path)
    codes, bad = parse_codes(Path(codes_file).read_text(encoding="utf-8-sig"))
    now = int(time.time())
    orders = c.list_orders(now - ORDERS_LOOKBACK_SEC, now)
    p = plan(codes, orders, c.order_statuses([int(o["id"]) for o in orders]) if orders else {},
             c.barcodes_of_articles(MARKED_ARTICLES), set(s.warehouses.values()), store.marking())
    for line, raw, reason in bad:
        print(f"ПЛОХОЙ КОД строка {line}: {reason}: {raw!r}")
    for code in p.foreign:
        print(f"НЕ ИСПОЛЬЗУЕМ строка {code.line}: баркод {code.barcode} не TS-0238/TS-0545 (другая партия)")
    for code in p.reserve:
        print(f"РЕЗЕРВ строка {code.line}: баркод {code.barcode} — заданий на этот размер нет")
    for o in p.no_code:
        print(f"БЕЗ КОДА задание {o['id']} ({o.get('article')}, баркод {', '.join(o.get('skus') or [])}) — в поставку не добавляем")
    for oid, code in p.assign:
        print(f"ПЛАН задание {oid} <- код строки {code.line} (баркод {code.barcode})")
    if not do_apply:
        print("Это план. Ничего не изменено. Для записи на WB: mark <файл> --apply")
        return 0
    for line in apply(p, c, store, f"Маркировка {time.strftime('%Y-%m-%d')}"):
        print(line)
    return 0


def main() -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8")  # консоль Windows
    ap = argparse.ArgumentParser(prog="stocksync", description="Синхронизация остатков склада с WB (FBS)")
    ap.add_argument("command", choices=["run", "once", "check", "mark"], nargs="?", default="run",
                    help="run — сервис со страницей статуса (по умолчанию); once — один проход; check — проверка доступа без записи; "
                         "mark <файл кодов> [--apply] — коды Честного знака к заданиям и поставка")
    ap.add_argument("codes_file", nargs="?", help="для mark: файл кодов маркировки")
    ap.add_argument("--apply", action="store_true", help="для mark: записать на WB (без флага — только план)")
    args = ap.parse_args()
    try:
        s = Settings.from_env()
    except (ConfigError, ValueError) as e:
        print(f"Ошибка настройки: {e}", file=sys.stderr)
        return 2
    setup_logging(s.log_dir)
    if args.command == "mark":
        if not args.codes_file:
            print("mark: укажите файл кодов", file=sys.stderr)
            return 2
        return cmd_mark(s, args.codes_file, args.apply)
    return {"run": cmd_run, "once": cmd_once, "check": cmd_check}[args.command](s)


if __name__ == "__main__":
    sys.exit(main())
