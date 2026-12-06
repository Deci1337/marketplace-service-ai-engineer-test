"""HTTP-клиент WB: только чтение складов/карточек и запись остатков."""
import json
import logging
import time
from dataclasses import dataclass

import httpx

from .config import Settings

http_log = logging.getLogger("stocksync.http")
log = logging.getLogger("stocksync.wb")

RETRY_STATUSES = {429, 500, 502, 503, 504}
MAX_RETRY_WAIT_SEC = 60.0
CARDS_PAGE = 100
ORDERS_PAGE = 1000


class WBError(Exception):
    def __init__(self, message: str, status: int | None = None, body: str = ""):
        super().__init__(message)
        self.status = status
        self.body = body


@dataclass(frozen=True)
class PutResult:
    ok: bool
    status: int | None  # None — не достучались (сеть) после всех попыток
    body: str


def mask_token(token: str) -> str:
    return token[:4] + "***" if len(token) > 8 else "***"


class WBClient:
    def __init__(self, settings: Settings, http: httpx.Client | None = None, sleep=time.sleep, clock=time.monotonic):
        self.s = settings
        self.http = http or httpx.Client(timeout=30)
        self.sleep = sleep
        self.clock = clock
        self._last_request_at: float | None = None

    # --- публичные методы ---

    def ping(self) -> dict:
        return self._json("GET", f"{self.s.common_url}/ping")

    def list_warehouses(self) -> list[dict]:
        return self._json("GET", f"{self.s.marketplace_url}/api/v3/warehouses")

    def fetch_barcode_map(self) -> dict[str, int]:
        """Баркод -> chrtId по всем карточкам продавца.

        Учебный WB при обходе по убыванию (порядок по умолчанию) теряет часть карточек
        (19 из 603 на 06.12.2026), по возрастанию — отдаёт все. Обходим в обоих порядках
        и объединяем: один лишний обход дешевле, чем товары, которые молча не обновляются.
        """
        asc = self._scan_cards(ascending=True)
        desc = self._scan_cards(ascending=False)
        if asc.keys() != desc.keys():
            log.warning("обходы карточек разошлись: по возрастанию %d, по убыванию %d, объединение %d",
                        len(asc), len(desc), len(asc.keys() | desc.keys()))
        result: dict[str, int] = {}
        for card in {**desc, **asc}.values():
            for size in card.get("sizes") or []:
                for sku in size.get("skus") or []:
                    result[str(sku)] = int(size["chrtID"])
        return result

    def _scan_cards(self, ascending: bool) -> dict[int, dict]:
        """Все карточки одного обхода курсором: nmID -> карточка."""
        cards: dict[int, dict] = {}
        cursor: dict = {"limit": CARDS_PAGE}
        while True:
            body = {"settings": {"sort": {"ascending": ascending}, "cursor": cursor, "filter": {"withPhoto": -1}}}
            data = self._json("POST", f"{self.s.content_url}/content/v2/get/cards/list", body)
            page = data.get("cards") or []
            cards.update((int(c["nmID"]), c) for c in page)
            c = data.get("cursor") or {}
            if not page or c.get("total", 0) < CARDS_PAGE:
                return cards
            cursor = {"limit": CARDS_PAGE, "updatedAt": c["updatedAt"], "nmID": c["nmID"]}

    def list_orders(self, date_from: int, date_to: int) -> list[dict]:
        """Сборочные задания за период (unix-время), постранично курсором next."""
        orders: list[dict] = []
        cursor = 0
        while True:
            url = (f"{self.s.marketplace_url}/api/v3/orders"
                   f"?limit={ORDERS_PAGE}&next={cursor}&dateFrom={date_from}&dateTo={date_to}")
            data = self._json("GET", url)
            page = data.get("orders") or []
            orders += page
            if len(page) < ORDERS_PAGE:
                return orders
            cursor = data["next"]

    def order_statuses(self, ids: list[int]) -> dict[int, dict]:
        """id -> {supplierStatus, wbStatus}; WB принимает до 1000 id за запрос."""
        result: dict[int, dict] = {}
        for i in range(0, len(ids), ORDERS_PAGE):
            data = self._json("POST", f"{self.s.marketplace_url}/api/v3/orders/status", {"orders": ids[i:i + ORDERS_PAGE]})
            result.update((int(o["id"]), o) for o in data.get("orders") or [])
        return result

    def put_stocks(self, warehouse_id: int, items: list[tuple[int, int]]) -> PutResult:
        """items: [(chrtId, amount)]. Успех — 204."""
        body = {"stocks": [{"chrtId": c, "amount": a} for c, a in items]}
        try:
            r = self._request("PUT", f"{self.s.marketplace_url}/api/v3/stocks/{warehouse_id}", body)
        except httpx.TransportError as e:
            return PutResult(False, None, f"сетевая ошибка: {e!r}")
        return PutResult(r.is_success, r.status_code, r.text)

    def barcodes_of_articles(self, articles: set[str]) -> set[str]:
        """Все баркоды карточек с данными артикулами продавца (vendorCode). Обход в обоих порядках — см. выше."""
        cards = {**self._scan_cards(ascending=False), **self._scan_cards(ascending=True)}
        return {str(sku) for c in cards.values() if c.get("vendorCode") in articles
                for size in c.get("sizes") or [] for sku in size.get("skus") or []}

    def create_supply(self, name: str) -> str:
        """Повтор только на 429 (запрос не выполнен). На 5xx и сетевую ошибку не повторяем: POST не идемпотентен,
        повтор после потерянного ответа создал бы вторую поставку."""
        return str(self._json("POST", f"{self.s.marketplace_url}/api/v3/supplies", {"name": name}, only_429=True)["id"])

    def attach_sgtin(self, order_id: int, code: str) -> PutResult:
        """Код маркировки Честного знака к сборочному заданию. Успех — 204."""
        return self._put_result("PUT", f"{self.s.marketplace_url}/api/v3/orders/{order_id}/meta/sgtin", {"sgtins": [code]})

    def add_to_supply(self, supply_id: str, order_id: int) -> PutResult:
        # Старый PATCH /api/v3/supplies/{id}/orders/{orderId} учебный WB не знает (404 path not found)
        return self._put_result("PATCH", f"{self.s.marketplace_url}/api/marketplace/v3/supplies/{supply_id}/orders",
                                {"orders": [order_id]})

    def _put_result(self, method: str, url: str, body: dict | None) -> PutResult:
        try:
            r = self._request(method, url, body)
        except httpx.TransportError as e:
            return PutResult(False, None, f"сетевая ошибка: {e!r}")
        return PutResult(r.is_success, r.status_code, r.text)

    # --- внутреннее ---

    def _json(self, method: str, url: str, body: dict | None = None, only_429: bool = False):
        try:
            r = self._request(method, url, body, only_429)
        except httpx.TransportError as e:
            raise WBError(f"{method} {url}: сетевая ошибка {e!r}") from e
        if not r.is_success:
            raise WBError(f"{method} {url}: HTTP {r.status_code}", r.status_code, r.text)
        return r.json()

    def _request(self, method: str, url: str, body: dict | None, only_429: bool = False) -> httpx.Response:
        """Повторяет 429/5xx/сетевые ошибки с растущей паузой; 4xx возвращает сразу.
        only_429 — для неидемпотентных запросов: повторяем только 429."""
        headers = {"Authorization": self.s.wb_token}
        max_attempts = self.s.max_attempts
        retry_statuses = {429} if only_429 else RETRY_STATUSES
        for attempt in range(1, max_attempts + 1):
            self._throttle()
            try:
                req = self.http.build_request(method, url, json=body, headers=headers)
                self._log_request(req, body, attempt)
                r = self.http.send(req)
            except httpx.TransportError as e:
                http_log.warning("<- %s %s: сетевая ошибка %r", method, url, e)
                if only_429 or attempt == max_attempts:
                    raise
                self.sleep(self._backoff(attempt))
                continue
            http_log.info("<- %s %s: HTTP %s headers=%s body=%s", method, url, r.status_code,
                          json.dumps(dict(r.headers), ensure_ascii=False), r.text)
            if r.status_code not in retry_statuses or attempt == max_attempts:
                return r
            self.sleep(self._retry_wait(r, attempt))
        raise AssertionError("unreachable")

    def _throttle(self) -> None:
        if self._last_request_at is not None:
            wait = self.s.request_interval_sec - (self.clock() - self._last_request_at)
            if wait > 0:
                self.sleep(wait)
        self._last_request_at = self.clock()

    @staticmethod
    def _backoff(attempt: int) -> float:
        return min(2.0 ** (attempt - 1), MAX_RETRY_WAIT_SEC)  # 1, 2, 4, 8...

    def _retry_wait(self, r: httpx.Response, attempt: int) -> float:
        if r.status_code == 429:
            for h in ("X-Ratelimit-Retry", "Retry-After"):
                try:
                    return min(max(float(r.headers[h]), 0.0), MAX_RETRY_WAIT_SEC)
                except (KeyError, ValueError):
                    pass
        return self._backoff(attempt)

    def _log_request(self, req: httpx.Request, body: dict | None, attempt: int) -> None:
        headers = dict(req.headers)
        headers["authorization"] = mask_token(self.s.wb_token)
        http_log.info(
            "-> %s %s attempt=%d headers=%s body=%s",
            req.method, req.url, attempt, json.dumps(headers, ensure_ascii=False),
            json.dumps(body, ensure_ascii=False) if body is not None else "",
        )
