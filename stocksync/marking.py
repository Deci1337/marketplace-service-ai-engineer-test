"""Маркированные товары: коды Честного знака -> сборочные задания -> поставка.

Код DataMatrix: 01 + GTIN(14) + 21 + серийный номер + GS(0x1D) + 93 + крипто-хвост.
GTIN зашит в код, поэтому код подходит только к заданию с тем же баркодом
(EAN-13 = GTIN без ведущего нуля). Код другого товара Честный знак не примет.
"""
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone

from .storage import Store

GS = "\x1d"
CODE_RE = re.compile(r"01(\d{14})21([^\x1d]{1,20})\x1d93([^\x1d]{4})")
CANCELED = {"canceled", "canceled_by_client", "declined_by_client", "defect"}


@dataclass(frozen=True)
class Code:
    line: int
    code: str
    barcode: str


@dataclass
class Plan:
    assign: list[tuple[int, Code]] = field(default_factory=list)  # (id задания, код)
    no_code: list[dict] = field(default_factory=list)              # задания без подходящего кода
    reserve: list[Code] = field(default_factory=list)              # наш товар, но заданий на него нет
    foreign: list[Code] = field(default_factory=list)              # GTIN не наших маркированных артикулов
    bad: list[tuple[int, str, str]] = field(default_factory=list)  # (строка, текст, причина)


def parse_codes(text: str) -> tuple[list[Code], list[tuple[int, str, str]]]:
    """Перевод строки (в т.ч. CRLF) и пробелы по краям убираем; GS внутри кода — часть кода, не трогаем.
    Не splitlines(): он считает GS (0x1D) концом строки и режет каждый код пополам."""
    codes, bad, seen = [], [], set()
    for line_no, line in enumerate(text.split("\n"), start=1):
        raw = line.strip(" \t\r\n﻿")
        if not raw:
            continue
        m = CODE_RE.fullmatch(raw)
        if not m:
            no_gs = GS not in raw and re.fullmatch(r"01\d{14}21.+93.{4}", raw)
            reason = "нет разделителя GS перед 93" if no_gs else "не похоже на код DataMatrix Честного знака"
            bad.append((line_no, raw, reason))
        elif raw in seen:
            bad.append((line_no, raw, "код повторяется в файле"))
        else:
            seen.add(raw)
            gtin = m.group(1)
            codes.append(Code(line_no, raw, gtin[1:] if gtin.startswith("0") else gtin))
    return codes, bad


def plan(codes: list[Code], orders: list[dict], statuses: dict[int, dict], marked_barcodes: set[str],
         warehouses: set[int], taken: list[dict]) -> Plan:
    """orders — задания из GET /api/v3/orders; taken — строки таблицы marking (уже занятые коды и задания)."""
    p = Plan()
    used_codes = {t["code"] for t in taken}
    done_orders = {t["order_id"] for t in taken}
    free: dict[str, list[Code]] = {}
    for c in codes:
        if c.code in used_codes:
            continue
        if c.barcode not in marked_barcodes:
            p.foreign.append(c)
        else:
            free.setdefault(c.barcode, []).append(c)
    for o in sorted(orders, key=lambda o: int(o["id"])):
        oid = int(o["id"])
        sku = next((s for s in o.get("skus") or [] if s in marked_barcodes), None)
        st = statuses.get(oid) or {}
        if (sku is None or oid in done_orders or int(o.get("warehouseId", 0)) not in warehouses
                or st.get("supplierStatus") != "new" or st.get("wbStatus") in CANCELED):
            continue
        if free.get(sku):
            p.assign.append((oid, free[sku].pop(0)))
        else:
            p.no_code.append(o)
    p.reserve = [c for left in free.values() for c in left]
    return p


def apply(p: Plan, client, store: Store, supply_name: str, now=lambda: datetime.now(timezone.utc).isoformat()) -> list[str]:
    """Сначала задание в поставку, потом код: учебный WB отвечает 409 FailedToUpdateMeta на код
    для задания вне поставки (проверено 06.12). Поставку не закрываем — её закрывает склад (заказчик).

    Шаги записаны в таблице marking: reserved -> in_supply -> done. Код занимается в базе до
    запроса к WB, id поставки сохраняется сразу после создания. Повторный запуск продолжает
    с того шага, где остановился: код не уходит второй раз, вторая поставка не создаётся.
    failed — старый статус (до смены порядка шагов), повторяется с начала."""
    out: list[str] = []
    for oid, c in p.assign:
        try:
            store.marking_reserve(c.code, oid, now())
        except sqlite3.IntegrityError:
            out.append(f"задание {oid}: код уже занят — пропущено")
    rows = store.marking()
    todo = [m for m in rows if m["status"] in ("reserved", "attaching", "failed", "attached")]
    if todo:
        supply_id = next((m["supply_id"] for m in rows if m["supply_id"]), None)
        if supply_id is None:
            supply_id = client.create_supply(supply_name)
            for m in todo:
                store.marking_update(m["order_id"], m["status"], now(), supply_id=supply_id)
            out.append(f"создана поставка {supply_id}")
        for m in todo:
            r = client.add_to_supply(supply_id, m["order_id"])
            if r.ok:
                store.marking_update(m["order_id"], "in_supply", now(), supply_id=supply_id)
            else:
                store.marking_update(m["order_id"], "reserved", now(), supply_id=supply_id,
                                     error=f"поставка: HTTP {r.status}: {r.body[:300]}")
                out.append(f"задание {m['order_id']}: не добавлено в поставку {supply_id} (HTTP {r.status}) {r.body[:200]}")
    for m in store.marking():
        if m["status"] != "in_supply":
            continue
        r = client.attach_sgtin(m["order_id"], m["code"])
        if r.ok:
            store.marking_update(m["order_id"], "done", now())
            out.append(f"задание {m['order_id']}: в поставке {m['supply_id']}, код прикреплён")
        else:
            store.marking_update(m["order_id"], "in_supply", now(), error=f"код: HTTP {r.status}: {r.body[:300]}")
            out.append(f"задание {m['order_id']}: в поставке {m['supply_id']}, WB не принял код (HTTP {r.status}) {r.body[:200]}")
    return out
