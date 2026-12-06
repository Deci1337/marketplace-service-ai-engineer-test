"""Один проход: файл -> проверка -> баркод->chrtId -> отправка пачками -> отчёт."""
import logging
import time
from datetime import datetime, timezone
from pathlib import Path

from .config import Settings
from .csv_parser import MAX_AMOUNT, FileFormatError, decode, parse_stocks
from .storage import Problem, RunReport, Store
from .wb_client import WBClient, WBError

log = logging.getLogger("stocksync.sync")

# Ответы WB на пачку, при которых виноват конкретный товар: делим пачку пополам, пока не найдём его.
PER_ITEM_FALLBACK_STATUSES = {400, 409, 422}
BODY_IN_REASON = 500
# Сборочное задание новое или на сборке: товар ещё на полке и в выгрузке, но уже продан на WB.
ON_SHELF_STATUSES = {"new", "confirm"}
CANCELED_WB_STATUSES = {"canceled", "canceled_by_client", "declined_by_client", "defect"}
ORDERS_LOOKBACK_SEC = 30 * 24 * 3600  # максимальный период метода /api/v3/orders
# Проблемы, которые показываем, но статус от них не желтеет
INFO_KINDS = {"not_found"}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Syncer:
    def __init__(self, settings: Settings, client: WBClient, store: Store, now=utcnow, sleep=time.sleep):
        self.s = settings
        self.client = client
        self.store = store
        self.now = now
        self.sleep = sleep
        self._warehouses_checked = False
        self._barcode_map: dict[str, int] | None = None
        self._map_fetched_at: datetime | None = None

    def run_once(self) -> RunReport:
        report = RunReport(started_at=self.now().isoformat())
        try:
            self._run(report)
        except (WBError, FileFormatError, OSError) as e:
            report.status, report.message = "error", str(e)
        except Exception as e:  # проход не должен ронять цикл; причина — в логе и на странице
            log.exception("непредвиденная ошибка прохода")
            report.status, report.message = "error", f"непредвиденная ошибка: {e!r}"
        report.finished_at = self.now().isoformat()
        self.store.save_run(report)
        level = logging.INFO if report.status in ("ok", "partial") else logging.ERROR
        log.log(level, "проход: status=%s строк=%d плохих=%d отправлено=%d обновлено=%d не прошло=%d не найдено=%d "
                "вычтено_заказов=%d %s", report.status, report.rows_total, report.rows_bad, report.sent,
                report.updated, report.failed, report.not_found, report.reserved, report.message)
        return report

    def _run(self, report: RunReport) -> None:
        path = Path(self.s.stocks_file)
        if not path.is_file():
            report.status = "no_file"
            report.message = f"файл {path} не найден — на WB ничего не отправлено"
            return
        raw, mtime = self._read_stable(path)
        report.file_mtime = datetime.fromtimestamp(mtime, timezone.utc).isoformat()
        parsed = parse_stocks(decode(raw), set(self.s.warehouses))
        report.rows_total = parsed.data_rows
        if parsed.data_rows == 0:
            report.status = "empty_file"
            report.message = f"файл {path} пустой — на WB ничего не отправлено"
            return
        report.rows_bad = len(parsed.bad_rows)
        report.problems += [Problem("bad_row", b.barcode, b.value, f"[{b.warehouse}] {b.reason}", b.line)
                            for b in parsed.bad_rows]
        report.problems += [Problem("zeroed", z.barcode, z.value, f"[{z.warehouse}] {z.reason}", z.line)
                            for z in parsed.zeroed]
        if not parsed.stocks:
            report.status = "error"
            report.message = "в файле нет ни одной корректной строки — на WB ничего не отправлено"
            return

        self._check_warehouses()
        # Все расчёты до первой записи: если заказы не получены, не пишем ни на один склад
        plan = []
        for name, warehouse_id in self.s.warehouses.items():
            stocks = parsed.stocks.get(name)
            if not stocks:
                continue  # склада нет в файле — его товары не трогаем, как и товары вне файла
            bad = {b.barcode for b in parsed.bad_rows if b.warehouse == name}
            plan.append((name, warehouse_id, self._items_by_size(name, stocks, bad, report)))
        reserved = self._reserved()
        for name, warehouse_id, items in plan:
            items = self._minus_reserved(name, reserved.get(warehouse_id, {}), items, report)
            for i in range(0, len(items), self.s.batch_size):
                self._send_batch(name, warehouse_id, items[i:i + self.s.batch_size], report)
        # ~20 баркодов, которых нет на WB, — норма (заказчик): показываем, но статус не портим
        serious = [p for p in report.problems if p.kind not in INFO_KINDS]
        report.status = "ok" if not serious and report.not_found <= self.s.not_found_warn else "partial"

    def _minus_reserved(self, name: str, reserved: dict[int, int], items: list[tuple[str, int, int]],
                        report: RunReport) -> list[tuple[str, int, int]]:
        """Собранный, но не отгруженный заказ лежит на полке и есть в выгрузке, а на WB он уже
        продан. Без вычитания мы вернули бы его в продажу и продали второй раз (заказчик).
        Каждый склад вычитает только свои заказы."""
        result = []
        for label, chrt_id, amount in items:
            r = reserved.get(chrt_id, 0)
            if r:
                report.reserved += min(r, amount)
                if r > amount:
                    report.problems.append(Problem(
                        "over_reserved", label, str(amount),
                        f"[{name}] несобранных/неотгруженных заказов {r} больше остатка в файле — на WB отправлен 0"))
            result.append((label, chrt_id, max(0, amount - r)))
        return result

    def _reserved(self) -> dict[int, dict[int, int]]:
        """склад -> chrtId -> заказов на полке. Читаем прямо перед отправкой, чтобы окно гонки
        с новым заказом было минимальным. Не удалось получить заказы — WBError, проход
        не отправляет ничего: лучше не обновить, чем перепродать."""
        now = int(self.now().timestamp())
        ours = set(self.s.warehouses.values())
        orders = [o for o in self.client.list_orders(now - ORDERS_LOOKBACK_SEC, now)
                  if int(o.get("warehouseId", 0)) in ours]
        statuses = self.client.order_statuses([int(o["id"]) for o in orders]) if orders else {}
        reserved: dict[int, dict[int, int]] = {}
        for o in orders:
            st = statuses.get(int(o["id"]))
            if st is None:
                raise WBError(f"нет статуса заказа {o['id']} — не могу посчитать резерв")
            if st.get("supplierStatus") in ON_SHELF_STATUSES and st.get("wbStatus") not in CANCELED_WB_STATUSES:
                by_chrt = reserved.setdefault(int(o["warehouseId"]), {})
                by_chrt[int(o["chrtId"])] = by_chrt.get(int(o["chrtId"]), 0) + 1
        return reserved

    def _items_by_size(self, name: str, stocks: dict[str, int], bad_barcodes: set[str],
                       report: RunReport) -> list[tuple[str, int, int]]:
        """Остаток на WB хранится на размер (chrtId), а у размера бывает несколько баркодов
        (старая и новая этикетка). Товар лежит вместе — остатки баркодов складываем.
        Если по одному из баркодов размера данных нет или они плохие — размер не трогаем."""
        mapping = self._mapping()
        by_chrt: dict[int, list[str]] = {}
        for barcode, chrt_id in mapping.items():
            by_chrt.setdefault(chrt_id, []).append(barcode)

        items: list[tuple[str, int, int]] = []  # (баркоды, chrtId, остаток)
        done: set[int] = set()
        for barcode, amount in sorted(stocks.items()):
            chrt_id = mapping.get(barcode)
            if chrt_id is None:
                report.not_found += 1
                report.problems.append(Problem("not_found", barcode, str(amount), f"[{name}] баркод не найден в карточках WB"))
                continue
            if chrt_id in done:
                continue
            done.add(chrt_id)
            siblings = sorted(by_chrt[chrt_id])
            label = "+".join(siblings)
            values = ", ".join(f"{b}={stocks.get(b, '?')}" for b in siblings)
            bad = [b for b in siblings if b in bad_barcodes]
            absent = [b for b in siblings if b not in stocks and b not in bad_barcodes]
            if bad or absent:
                why = (f"плохая строка у баркода {', '.join(bad)}" if bad
                       else f"баркода {', '.join(absent)} нет в файле")
                report.problems.append(Problem("skipped", label, values, f"[{name}] размер не обновлён: {why}"))
                continue
            total = sum(stocks[b] for b in siblings)
            if total > MAX_AMOUNT:
                report.problems.append(Problem("skipped", label, values, f"[{name}] сумма {total} больше {MAX_AMOUNT}"))
                continue
            items.append((label, chrt_id, total))
        return items

    def _send_batch(self, name: str, warehouse_id: int, batch: list[tuple[str, int, int]], report: RunReport) -> None:
        report.sent += len(batch)
        self._put_or_split(name, warehouse_id, batch, report)

    def _put_or_split(self, name: str, warehouse_id: int, batch: list[tuple[str, int, int]], report: RunReport) -> None:
        """Отклонённую из-за товара пачку делим пополам до одного товара: плохой товар находится
        за ~2·log2(1000) ≈ 20 запросов вместо 1000 — при лимите WB это секунды, а не минуты."""
        r = self.client.put_stocks(warehouse_id, [(c, a) for _, c, a in batch])
        if r.ok:
            report.updated += len(batch)
        elif r.status in PER_ITEM_FALLBACK_STATUSES and len(batch) > 1:
            log.warning("пачка из %d товаров отклонена (HTTP %s) — делю пополам", len(batch), r.status)
            mid = len(batch) // 2
            self._put_or_split(name, warehouse_id, batch[:mid], report)
            self._put_or_split(name, warehouse_id, batch[mid:], report)
        else:
            self._fail(name, report, batch, r.status, r.body)

    @staticmethod
    def _fail(name: str, report: RunReport, items, status: int | None, body: str) -> None:
        reason = f"[{name}] " + (f"HTTP {status}: {body[:BODY_IN_REASON]}" if status else body[:BODY_IN_REASON])
        report.failed += len(items)
        report.problems += [Problem("wb_rejected", b, str(a), reason) for b, _, a in items]

    def _read_stable(self, path: Path, attempts: int = 3) -> tuple[bytes, float]:
        """Складская программа пишет файл поверх раз в несколько минут (заказчик), поэтому:
        ждём, пока файл не простоит FILE_QUIET_SEC без изменений, и проверяем, что за время
        чтения он не поменялся. Оборванную последнюю строку отбраковывает парсер."""
        for _ in range(attempts):
            # mtime — время файловой системы, сравниваем с настоящими часами. Время из будущего
            # (часы сетевой папки спешат) не ждём, иначе проход завис бы на часы.
            age = time.time() - path.stat().st_mtime
            if 0 <= age < self.s.file_quiet_sec:
                self.sleep(self.s.file_quiet_sec - age)
                continue
            before = path.stat()
            raw = path.read_bytes()
            after = path.stat()
            if (before.st_mtime, before.st_size) == (after.st_mtime, after.st_size) == (after.st_mtime, len(raw)):
                return raw, after.st_mtime
            self.sleep(1)
        raise OSError(f"файл {path} сейчас пишется — пропускаю проход, повторю через минуту")

    def _check_warehouses(self) -> None:
        """Все склады из настроек должны быть у продавца: опечатка в id — не пишем никуда."""
        if self._warehouses_checked:
            return
        ids = {int(w["id"]): w.get("name", "") for w in self.client.list_warehouses()}
        missing = {n: w for n, w in self.s.warehouses.items() if w not in ids}
        if missing:
            raise WBError(f"склады WB_WAREHOUSES {missing} не найдены у продавца, есть: {ids}")
        self._warehouses_checked = True

    def _mapping(self) -> dict[str, int]:
        fresh = (self._map_fetched_at is not None
                 and (self.now() - self._map_fetched_at).total_seconds() < self.s.mapping_ttl_sec)
        if self._barcode_map is not None and fresh:
            return self._barcode_map
        try:
            self._barcode_map = self.client.fetch_barcode_map()
            self._map_fetched_at = self.now()
            log.info("соответствие баркод->chrtId обновлено: %d баркодов", len(self._barcode_map))
        except WBError:
            if self._barcode_map is None:
                raise
            log.warning("не удалось обновить карточки WB, использую прошлое соответствие", exc_info=True)
        return self._barcode_map
