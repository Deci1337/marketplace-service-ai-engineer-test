from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from stocksync.storage import Store
from stocksync.sync import Syncer
from stocksync.wb_client import PutResult, WBError

SAMPLE = Path(__file__).parent / "stocks_sample.csv"


class FakeClient:
    def __init__(self, mapping, warehouses=({"id": 7, "name": "Склад"},), reject_chrt=(), batch_status=409):
        self.mapping = mapping
        self.warehouses = list(warehouses)
        self.reject_chrt = set(reject_chrt)
        self.batch_status = batch_status
        self.puts: list[tuple[int, list]] = []
        self.map_calls = 0
        self.orders: list[dict] = []  # [{"id", "warehouseId", "chrtId", "supplierStatus", "wbStatus"}]
        self.orders_error: Exception | None = None

    def list_warehouses(self):
        return self.warehouses

    def list_orders(self, date_from, date_to):
        if self.orders_error:
            raise self.orders_error
        return [{k: o[k] for k in ("id", "warehouseId", "chrtId")} for o in self.orders]

    def order_statuses(self, ids):
        return {o["id"]: o for o in self.orders if o["id"] in ids}

    def fetch_barcode_map(self):
        self.map_calls += 1
        if isinstance(self.mapping, Exception):
            raise self.mapping
        return dict(self.mapping)

    def put_stocks(self, wid, items):
        self.puts.append((wid, items))
        bad = [c for c, _ in items if c in self.reject_chrt]
        if not bad:
            return PutResult(True, 204, "")
        status = self.batch_status if len(items) > 1 else 409
        return PutResult(False, status, f'{{"chrtId": {bad[0]}}}')


class Clock:
    def __init__(self):
        self.t = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.t


def write(settings, text):
    Path(settings.stocks_file).write_text(text, encoding="utf-8")


def make(settings, client, clock=None):
    return Syncer(settings, client, Store(settings.db_path), now=clock or Clock(), sleep=lambda s: None)


def test_no_file_touches_nothing(settings):
    c = FakeClient({})
    r = make(settings, c).run_once()
    assert r.status == "no_file" and c.puts == []


@pytest.mark.parametrize("text", ["", "баркод;остаток\r\n", "баркод;остаток\n\n  \n"])
def test_empty_file_touches_nothing(settings, text):
    write(settings, text)
    c = FakeClient({})
    r = make(settings, c).run_once()
    assert r.status == "empty_file" and c.puts == []


def test_wrong_format_touches_nothing(settings):
    write(settings, "sku,qty\n111,5\n")
    c = FakeClient({"111": 1})
    r = make(settings, c).run_once()
    assert r.status == "error" and "заголовок" in r.message and c.puts == []


def test_all_rows_bad_touches_nothing(settings):
    write(settings, "баркод;остаток\n111;н/д\n")
    c = FakeClient({"111": 1})
    r = make(settings, c).run_once()
    assert r.status == "error" and c.puts == [] and r.rows_bad == 1


def test_real_export_sent_in_batches(make_settings):
    s = make_settings(stocks_file=str(SAMPLE))
    from stocksync.csv_parser import decode, parse_stocks
    barcodes = sorted(parse_stocks(decode(SAMPLE.read_bytes())).stocks["Основной"])
    c = FakeClient({b: i for i, b in enumerate(barcodes)})
    r = make(s, c).run_once()
    assert r.status == "partial"  # битые строки в файле есть
    assert [len(items) for _, items in c.puts] == [1000, 1000, 1000, 31]
    assert all(wid == 7 for wid, _ in c.puts)
    assert r.updated == r.sent == 3031 and r.failed == 0
    assert r.rows_total == 3038 and r.rows_bad == 5
    assert sorted(p.barcode for p in r.problems if p.kind == "zeroed") == ["2016451280692", "2092366999706"]


def test_rejected_batch_split_until_bad_item_found(make_settings, settings):
    s = make_settings(batch_size=3)
    write(s, "баркод;остаток\n111;1\n222;2\n333;3\n444;4\n")
    c = FakeClient({"111": 1, "222": 2, "333": 3, "444": 4}, reject_chrt={2})
    r = make(s, c).run_once()
    # пачка [1,2,3] отклонена -> [1] ok, [2,3] отклонена -> [2] fail, [3] ok; пачка [4] ok
    assert [[ch for ch, _ in items] for _, items in c.puts] == [[1, 2, 3], [1], [2, 3], [2], [3], [4]]
    assert r.updated == 3 and r.failed == 1 and r.status == "partial"
    (p,) = [p for p in r.problems if p.kind == "wb_rejected"]
    assert p.barcode == "222" and p.value == "2" and "HTTP 409" in p.reason


def test_non_item_error_fails_batch_without_per_item_storm(make_settings):
    s = make_settings(batch_size=10)
    write(s, "баркод;остаток\n111;1\n222;2\n")
    c = FakeClient({"111": 1, "222": 2}, reject_chrt={1}, batch_status=503)
    r = make(s, c).run_once()
    assert len(c.puts) == 1 and r.failed == 2 and r.updated == 0


def test_unknown_barcode_reported_others_sent(settings):
    write(settings, "баркод;остаток\n111;1\n999;9\n")
    c = FakeClient({"111": 1})
    r = make(settings, c).run_once()
    assert c.puts == [(7, [(1, 1)])]
    assert r.not_found == 1 and r.problems[0].kind == "not_found" and r.problems[0].barcode == "999"


def test_configured_warehouse_missing_on_wb_touches_nothing(make_settings):
    s = make_settings(warehouses={"Основной": 7, "Люберцы": 8})
    write(s, "баркод;остаток\n111;1\n")
    c = FakeClient({"111": 1}, warehouses=[{"id": 7}, {"id": 2}])
    r = make(s, c).run_once()
    assert r.status == "error" and "WB_WAREHOUSES" in r.message and c.puts == []


def test_mapping_cached_until_ttl(settings):
    write(settings, "баркод;остаток\n111;1\n")
    c, clock = FakeClient({"111": 1}), Clock()
    syncer = make(settings, c, clock)
    syncer.run_once()
    clock.t += timedelta(seconds=60)
    syncer.run_once()
    assert c.map_calls == 1
    clock.t += timedelta(seconds=600)
    syncer.run_once()
    assert c.map_calls == 2


def test_mapping_failure_without_cache_is_error(settings):
    write(settings, "баркод;остаток\n111;1\n")
    c = FakeClient(WBError("HTTP 401", 401))
    r = make(settings, c).run_once()
    assert r.status == "error" and c.puts == []


def test_run_is_persisted(settings):
    write(settings, "баркод;остаток\n111;1\n111;2\n222;5\n")
    store = Store(settings.db_path)
    Syncer(settings, FakeClient({"222": 2}), store, now=Clock()).run_once()
    (run,) = store.last_runs()
    assert run["status"] == "partial" and run["updated"] == 1
    assert [p["kind"] for p in store.problems(run["id"])] == ["bad_row", "bad_row"]


def csv(*rows):
    return "\n".join(["баркод;остаток", *rows]) + "\n"


def test_barcodes_of_one_size_are_summed(settings):
    write(settings, csv("old;146", "new;45", "333;3"))
    c = FakeClient({"old": 9, "new": 9, "333": 3})
    r = make(settings, c).run_once()
    assert sorted(c.puts[0][1]) == [(3, 3), (9, 191)]  # один размер — одна позиция с суммой
    assert r.status == "ok" and r.updated == 2


def test_size_skipped_if_sibling_barcode_is_bad(settings):
    write(settings, csv("old;н/д", "new;45", "333;3"))
    c = FakeClient({"old": 9, "new": 9, "333": 3})
    r = make(settings, c).run_once()
    assert c.puts == [(7, [(3, 3)])]
    (p,) = [p for p in r.problems if p.kind == "skipped"]
    assert p.barcode == "new+old" and "плохая строка у баркода old" in p.reason


def test_size_skipped_if_sibling_barcode_absent_from_file(settings):
    write(settings, csv("new;45", "333;3"))
    c = FakeClient({"old": 9, "new": 9, "333": 3})
    r = make(settings, c).run_once()
    assert c.puts == [(7, [(3, 3)])]
    assert r.status == "partial" and "баркода old нет в файле" in r.problems[0].reason


def test_few_unknown_barcodes_keep_status_ok(make_settings):
    s = make_settings(not_found_warn=1)
    write(s, csv("111;1", "998;1"))
    assert make(s, FakeClient({"111": 1})).run_once().status == "ok"
    write(s, csv("111;1", "998;1", "999;1"))
    assert make(s, FakeClient({"111": 1})).run_once().status == "partial"



def test_split_finds_one_bad_item_in_1000_with_few_requests(make_settings):
    rows = [f"{i};1" for i in range(1000)]
    s = make_settings()
    write(s, csv(*rows))
    c = FakeClient({str(i): i for i in range(1000)}, reject_chrt={737})
    r = make(s, c).run_once()
    assert r.updated == 999 and r.failed == 1
    assert [p.barcode for p in r.problems if p.kind == "wb_rejected"] == ["737"]
    assert len(c.puts) <= 21  # 1 + 2·log2(1000), а не 1001


def test_negative_stock_sent_as_zero_and_shown(settings):
    write(settings, csv("111;-3", "222;5"))
    c = FakeClient({"111": 1, "222": 2})
    r = make(settings, c).run_once()
    assert sorted(c.puts[0][1]) == [(1, 0), (2, 5)]
    assert r.status == "partial"  # жёлтый: заказчик хочет видеть эти позиции
    (z,) = [p for p in r.problems if p.kind == "zeroed"]
    assert z.barcode == "111" and z.value == "-3" and z.line == 2


def order(oid, chrt, supplier="new", wb="waiting", wid=7):
    return {"id": oid, "warehouseId": wid, "chrtId": chrt, "supplierStatus": supplier, "wbStatus": wb}


def test_orders_on_shelf_are_subtracted(settings):
    """Утром купили и собрали, товар на полке и в выгрузке — на WB он уже продан."""
    write(settings, csv("111;5", "222;5", "333;5"))
    c = FakeClient({"111": 1, "222": 2, "333": 3})
    c.orders = [
        order(1, 1, "new"), order(2, 1, "confirm"),          # 2 шт. размера 1 ещё на полке
        order(3, 2, "complete", "sorted"),                    # отгружен — склад уже списал
        order(4, 2, "new", "canceled_by_client"),             # отменён — товар свободен
        order(5, 3, "new", wid=99),                           # другой склад
    ]
    r = make(settings, c).run_once()
    assert sorted(c.puts[0][1]) == [(1, 3), (2, 5), (3, 5)]
    assert r.reserved == 2 and r.status == "ok"


def test_more_orders_than_stock_sends_zero_and_shows(settings):
    write(settings, csv("111;1"))
    c = FakeClient({"111": 1})
    c.orders = [order(1, 1), order(2, 1)]
    r = make(settings, c).run_once()
    assert c.puts == [(7, [(1, 0)])]
    assert r.status == "partial" and r.problems[0].kind == "over_reserved"


def test_orders_unavailable_sends_nothing(settings):
    """Без заказов не знаем, что уже продано: лучше не обновить, чем перепродать."""
    write(settings, csv("111;5"))
    c = FakeClient({"111": 1})
    c.orders_error = WBError("HTTP 500", 500)
    r = make(settings, c).run_once()
    assert r.status == "error" and c.puts == []


def test_file_being_written_is_not_read(make_settings, monkeypatch):
    s = make_settings(file_quiet_sec=5)
    write(s, csv("111;5"))  # только что изменён
    sleeps = []
    c = FakeClient({"111": 1})
    r = Syncer(s, c, Store(s.db_path), now=Clock(), sleep=sleeps.append).run_once()
    assert r.status == "error" and "пишется" in r.message and c.puts == []
    assert len(sleeps) == 3


SAMPLE_V2 = Path(__file__).parent / "stocks_sample_v2.csv"
TWO = {"Основной": 7, "Люберцы": 8}
BOTH = [{"id": 7}, {"id": 8}]


def two_wh(make_settings, **kw):
    return make_settings(warehouses=TWO, **kw)


def v2(*rows):
    return "\n".join(["баркод;склад;остаток", *rows]) + "\n"


def test_two_warehouses_each_gets_its_stock(make_settings):
    s = two_wh(make_settings)
    write(s, v2("111;Основной;5", "111;Люберцы;7", "222;Люберцы;1"))
    c = FakeClient({"111": 1, "222": 2}, warehouses=BOTH)
    r = make(s, c).run_once()
    assert c.puts == [(7, [(1, 5)]), (8, [(1, 7), (2, 1)])]
    assert r.status == "ok" and r.updated == 3


def test_orders_subtracted_per_warehouse(make_settings):
    """Заказ с Люберец не уменьшает остаток Основного и наоборот."""
    s = two_wh(make_settings)
    write(s, v2("111;Основной;5", "111;Люберцы;5"))
    c = FakeClient({"111": 1}, warehouses=BOTH)
    c.orders = [order(1, 1, wid=8), order(2, 1, "confirm", wid=8), order(3, 1, wid=7), order(4, 1, wid=99)]
    r = make(s, c).run_once()
    assert c.puts == [(7, [(1, 4)]), (8, [(1, 3)])]
    assert r.reserved == 3


def test_orders_unavailable_touches_no_warehouse(make_settings):
    s = two_wh(make_settings)
    write(s, v2("111;Основной;5", "111;Люберцы;5"))
    c = FakeClient({"111": 1}, warehouses=BOTH)
    c.orders_error = WBError("HTTP 500", 500)
    assert make(s, c).run_once().status == "error" and c.puts == []


def test_unconfigured_warehouse_rows_are_bad_others_sent(settings):
    """В настройках только Основной: строки Люберец не уходят никуда и видны на странице."""
    write(settings, v2("111;Основной;5", "111;Люберцы;7"))
    c = FakeClient({"111": 1})
    r = make(settings, c).run_once()
    assert c.puts == [(7, [(1, 5)])]
    (p,) = r.problems
    assert p.kind == "bad_row" and "неизвестный склад" in p.reason and r.status == "partial"


def test_warehouse_absent_from_file_is_not_touched(make_settings):
    s = two_wh(make_settings)
    write(s, v2("111;Основной;5"))
    c = FakeClient({"111": 1}, warehouses=BOTH)
    make(s, c).run_once()
    assert [wid for wid, _ in c.puts] == [7]


def test_size_sum_is_per_warehouse(make_settings):
    """Баркоды одного размера складываются внутри склада; плохая строка на одном складе не мешает другому."""
    s = two_wh(make_settings)
    write(s, v2("old;Основной;1", "new;Основной;2", "old;Люберцы;н/д", "new;Люберцы;4"))
    c = FakeClient({"old": 9, "new": 9}, warehouses=BOTH)
    r = make(s, c).run_once()
    assert c.puts == [(7, [(9, 3)])]
    (p,) = [p for p in r.problems if p.kind == "skipped"]
    assert p.reason.startswith("[Люберцы]")


def test_real_export_v2(make_settings):
    s = two_wh(make_settings, stocks_file=str(SAMPLE_V2))
    from stocksync.csv_parser import decode, parse_stocks
    parsed = parse_stocks(decode(SAMPLE_V2.read_bytes()), set(TWO))
    barcodes = sorted(set(parsed.stocks["Основной"]) | set(parsed.stocks["Люберцы"]))
    c = FakeClient({b: i for i, b in enumerate(barcodes)}, warehouses=BOTH)
    r = make(s, c).run_once()
    sent = {}
    for wid, items in c.puts:
        sent[wid] = sent.get(wid, 0) + len(items)
    assert sent == {7: len(parsed.stocks["Основной"]), 8: 601}
    assert r.failed == 0 and r.rows_bad == 6
