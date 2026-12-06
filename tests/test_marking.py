from pathlib import Path

import pytest

from stocksync.marking import Code, apply, parse_codes, plan
from stocksync.storage import Store
from stocksync.wb_client import PutResult

SAMPLE = Path(__file__).parent / "marking_codes_sample.txt"  # файл заказчика как есть: CRLF, GS внутри
# Баркоды артикулов TS-0238 и TS-0545 из учебного WB
MARKED = {"2034143369418", "2014686289640", "2022810545142", "2054971639613", "2083960692506",
          "2051287793831", "2004441567458", "2074556149597", "2078520781486", "2072564848815"}
MAIN = 379010


def order(oid, sku, wid=MAIN):
    return {"id": oid, "skus": [sku], "warehouseId": wid}


def new(*ids, supplier="new", wb="waiting"):
    return {i: {"supplierStatus": supplier, "wbStatus": wb} for i in ids}


def test_real_codes_file():
    codes, bad = parse_codes(SAMPLE.read_text(encoding="utf-8"))
    assert bad == []
    assert [c.barcode for c in codes] == ["2051260037358", "2083960692506", "2014686289640", "2078520781486"]
    assert all("\x1d93" in c.code and not c.code.endswith("\r") for c in codes)  # GS сохранён, CR убран


@pytest.mark.parametrize("line,reason", [
    ("010208396069250621MNVU1uy4583V193g333", "нет разделителя GS перед 93"),  # GS потерян при копировании
    ("2083960692506", "не похоже на код DataMatrix Честного знака"),
    ("01020839606925062\x1d93g333", "не похоже на код DataMatrix Честного знака"),
])
def test_bad_codes(line, reason):
    codes, bad = parse_codes(line + "\n")
    assert codes == [] and bad == [(1, line, reason)]


def test_duplicate_code_used_once():
    line = "010208396069250621MNVU1uy4583V1\x1d93g333"
    codes, bad = parse_codes(f"{line}\n{line}\n")
    assert len(codes) == 1 and bad[0][2] == "код повторяется в файле"


def real_plan(taken=()):
    codes, _ = parse_codes(SAMPLE.read_text(encoding="utf-8"))
    # как в учебном WB на 06.12: L без кода, XXL и XL с кодами
    orders = [order(5000002487, "2022810545142"), order(5000002488, "2083960692506"), order(5000002489, "2078520781486")]
    return plan(codes, orders, new(5000002487, 5000002488, 5000002489), MARKED, {MAIN, 146108}, list(taken))


def test_codes_matched_by_gtin_not_by_order_of_lines():
    p = real_plan()
    assert [(oid, c.barcode) for oid, c in p.assign] == [(5000002488, "2083960692506"), (5000002489, "2078520781486")]
    assert [o["id"] for o in p.no_code] == [5000002487]                 # кода на размер L нет — ждём от заказчика
    assert [c.barcode for c in p.reserve] == ["2014686289640"]           # размер M: кода хватает, заданий нет
    assert [c.barcode for c in p.foreign] == ["2051260037358"]           # чужая партия — не используем


def test_taken_codes_and_orders_are_not_reused():
    first = real_plan()
    taken = [{"code": c.code, "order_id": oid} for oid, c in first.assign]
    again = real_plan(taken)
    assert again.assign == [] and [o["id"] for o in again.no_code] == [5000002487]


def test_only_new_not_canceled_orders_of_our_warehouses():
    c = Code(1, "X", "2083960692506")
    orders = [order(1, "2083960692506"), order(2, "2083960692506"), order(3, "2083960692506", wid=1),
              order(4, "2083960692506"), order(5, "1111111111111")]
    st = {**new(1), **new(2, supplier="confirm"), **new(3), **new(4, wb="canceled_by_client"), **new(5)}
    p = plan([c], orders, st, MARKED, {MAIN}, [])
    assert [oid for oid, _ in p.assign] == [1] and p.no_code == []


class FakeClient:
    def __init__(self, sgtin_ok=True, supply_ok=True):
        self.calls = []
        self.sgtin_ok, self.supply_ok = sgtin_ok, supply_ok

    def attach_sgtin(self, oid, code):
        self.calls.append(("sgtin", oid))
        return PutResult(self.sgtin_ok, 204 if self.sgtin_ok else 400, "" if self.sgtin_ok else "bad code")

    def create_supply(self, name):
        self.calls.append(("supply", name))
        return "WB-GI-1"

    def add_to_supply(self, sid, oid):
        self.calls.append(("add", oid))
        return PutResult(self.supply_ok, 204 if self.supply_ok else 409, "")


def test_apply_supply_then_code_and_rerun_does_nothing(tmp_path):
    """Учебный WB даёт 409 на код для задания вне поставки — поэтому сначала поставка."""
    store, c = Store(str(tmp_path / "db")), FakeClient()
    apply(real_plan(), c, store, "маркировка")
    assert c.calls == [("supply", "маркировка"), ("add", 5000002488), ("add", 5000002489),
                       ("sgtin", 5000002488), ("sgtin", 5000002489)]
    assert {(m["status"], m["supply_id"]) for m in store.marking()} == {("done", "WB-GI-1")}
    c.calls.clear()
    apply(real_plan(store.marking()), c, store, "маркировка")
    assert c.calls == []  # перезапуск: ни кода второй раз, ни второй поставки


def test_rejected_code_is_retried_next_run_without_new_supply(tmp_path):
    store, c = Store(str(tmp_path / "db")), FakeClient(sgtin_ok=False)
    out = apply(real_plan(), c, store, "маркировка")
    assert {m["status"] for m in store.marking()} == {"in_supply"} and "не принял код" in out[-1]
    c2 = FakeClient()
    apply(real_plan(store.marking()), c2, store, "маркировка")
    assert c2.calls == [("sgtin", 5000002488), ("sgtin", 5000002489)]
    assert {m["status"] for m in store.marking()} == {"done"}


def test_supply_failure_resumed_into_same_supply_and_code_only_after(tmp_path):
    store, c = Store(str(tmp_path / "db")), FakeClient(supply_ok=False)
    apply(real_plan(), c, store, "маркировка")
    assert ("sgtin", 5000002488) not in c.calls  # не в поставке — код не шлём
    assert {(m["status"], m["supply_id"]) for m in store.marking()} == {("reserved", "WB-GI-1")}
    c2 = FakeClient()
    apply(real_plan(store.marking()), c2, store, "маркировка")
    assert c2.calls == [("add", 5000002488), ("add", 5000002489), ("sgtin", 5000002488), ("sgtin", 5000002489)]


def test_old_failed_rows_are_retried_from_start(tmp_path):
    """Строки от прошлого порядка шагов (код отклонён 409, статус failed) повторяются с поставки."""
    store = Store(str(tmp_path / "db"))
    for oid, code in real_plan().assign:
        store.marking_reserve(code.code, oid, "t")
        store.marking_update(oid, "failed", "t", error="код: HTTP 409")
    c = FakeClient()
    apply(real_plan(store.marking()), c, store, "маркировка")
    assert c.calls[0] == ("supply", "маркировка") and {m["status"] for m in store.marking()} == {"done"}
