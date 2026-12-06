import json
import logging

import httpx
import pytest

from stocksync.wb_client import WBClient, WBError


def client_with(settings, handler):
    sleeps: list[float] = []
    c = WBClient(settings, httpx.Client(transport=httpx.MockTransport(handler)), sleep=sleeps.append)
    return c, sleeps


def test_put_sends_chrt_ids_and_auth(settings):
    seen = {}

    def h(req):
        seen["url"] = str(req.url)
        seen["auth"] = req.headers["Authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(204)

    c, _ = client_with(settings, h)
    r = c.put_stocks(7, [(11, 5), (12, 0)])
    assert r.ok and r.status == 204
    assert seen["url"] == "https://mp.test/api/v3/stocks/7"
    assert seen["auth"] == "secret-token-123456"
    assert seen["body"] == {"stocks": [{"chrtId": 11, "amount": 5}, {"chrtId": 12, "amount": 0}]}


def test_retries_5xx_then_succeeds_with_backoff(settings):
    statuses = iter([503, 500, 204])
    c, sleeps = client_with(settings, lambda req: httpx.Response(next(statuses)))
    assert c.put_stocks(1, [(1, 1)]).ok
    assert sleeps == [1.0, 2.0]


def test_429_honours_retry_header(settings):
    responses = iter([httpx.Response(429, headers={"X-Ratelimit-Retry": "3"}), httpx.Response(204)])
    c, sleeps = client_with(settings, lambda req: next(responses))
    assert c.put_stocks(1, [(1, 1)]).ok
    assert sleeps == [3.0]


def test_4xx_is_not_retried(settings):
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(409, json={"code": "Conflict"})

    c, sleeps = client_with(settings, h)
    r = c.put_stocks(1, [(1, 1)])
    assert not r.ok and r.status == 409 and "Conflict" in r.body
    assert len(calls) == 1 and sleeps == []


def test_gives_up_after_max_attempts(make_settings):
    calls = []

    def h(req):
        calls.append(1)
        return httpx.Response(500)

    c, sleeps = client_with(make_settings(max_attempts=3), h)
    r = c.put_stocks(1, [(1, 1)])
    assert not r.ok and r.status == 500
    assert len(calls) == 3 and sleeps == [1.0, 2.0]


def test_network_error_retried_then_reported(make_settings):
    def h(req):
        raise httpx.ConnectError("boom")

    c, sleeps = client_with(make_settings(max_attempts=2), h)
    r = c.put_stocks(1, [(1, 1)])
    assert not r.ok and r.status is None and "сетевая ошибка" in r.body
    assert sleeps == [1.0]


def test_token_never_logged(settings, caplog):
    c, _ = client_with(settings, lambda req: httpx.Response(204))
    with caplog.at_level(logging.INFO, logger="stocksync.http"):
        c.put_stocks(1, [(1, 1)])
    assert "secret-token-123456" not in caplog.text
    assert '"chrtId": 1' in caplog.text and "HTTP 204" in caplog.text


def card(nm):
    return {"nmID": nm, "sizes": [{"chrtID": nm * 10, "skus": [f"b{nm}"]}]}


def test_fetch_barcode_map_paginates_and_unions_both_orders(settings):
    """Учебный WB при обходе по убыванию теряет карточки — берём объединение двух обходов."""
    requests = []

    def h(req):
        s = json.loads(req.content)["settings"]
        requests.append(s)
        asc, cur = s["sort"]["ascending"], s["cursor"]
        if "nmID" not in cur:  # первая страница: 100 карточек
            return httpx.Response(200, json={"cards": [card(i) for i in range(100)],
                                             "cursor": {"updatedAt": "t1", "nmID": 99, "total": 100}})
        # вторая страница: по убыванию карточка 104 «теряется»
        last = [card(i) for i in range(100, 105 if asc else 104)]
        return httpx.Response(200, json={"cards": last, "cursor": {"updatedAt": "t2", "nmID": 0, "total": len(last)}})

    c, _ = client_with(settings, h)
    m = c.fetch_barcode_map()
    assert len(m) == 105 and m["b0"] == 0 and m["b104"] == 1040
    assert [r["sort"]["ascending"] for r in requests] == [True, True, False, False]
    assert requests[1]["cursor"] == {"limit": 100, "updatedAt": "t1", "nmID": 99}


def test_read_error_raises(settings):
    c, _ = client_with(settings, lambda req: httpx.Response(401, text="unauthorized"))
    with pytest.raises(WBError) as e:
        c.list_warehouses()
    assert e.value.status == 401


def test_list_orders_pages_by_next_cursor(settings, monkeypatch):
    from stocksync import wb_client
    monkeypatch.setattr(wb_client, "ORDERS_PAGE", 2)
    urls = []

    def h(req):
        urls.append(req.url.params["next"])
        if req.url.params["next"] == "0":
            return httpx.Response(200, json={"orders": [{"id": 1}, {"id": 2}], "next": 2})
        return httpx.Response(200, json={"orders": [{"id": 3}], "next": 3})

    c, _ = client_with(settings, h)
    assert [o["id"] for o in c.list_orders(0, 10)] == [1, 2, 3]
    assert urls == ["0", "2"]


def test_create_supply_is_not_retried_on_5xx(settings):
    """POST не идемпотентен: повтор после потерянного ответа создал бы вторую поставку."""
    calls = []

    def h(req):
        calls.append(req.method)
        return httpx.Response(503)

    c, _ = client_with(settings, h)
    with pytest.raises(WBError):
        c.create_supply("маркировка")
    assert calls == ["POST"]


def test_sgtin_body_keeps_gs_separator(settings):
    seen = {}

    def h(req):
        seen["url"], seen["body"] = str(req.url), json.loads(req.content)
        return httpx.Response(204)

    c, _ = client_with(settings, h)
    code = "010208396069250621MNVU1uy4583V1\x1d93g333"
    assert c.attach_sgtin(5, code).ok
    assert seen == {"url": "https://mp.test/api/v3/orders/5/meta/sgtin", "body": {"sgtins": [code]}}


def test_create_supply_retries_429(settings):
    calls = []

    def h(req):
        calls.append(req.method)
        return httpx.Response(429) if len(calls) == 1 else httpx.Response(200, json={"id": "WB-GI-7"})

    c, _ = client_with(settings, h)
    assert c.create_supply("маркировка") == "WB-GI-7" and calls == ["POST", "POST"]


def test_add_to_supply_uses_current_method(settings):
    seen = {}

    def h(req):
        seen.update(method=req.method, url=str(req.url), body=json.loads(req.content))
        return httpx.Response(204)

    c, _ = client_with(settings, h)
    assert c.add_to_supply("WB-GI-1", 5).ok
    assert seen == {"method": "PATCH", "url": "https://mp.test/api/marketplace/v3/supplies/WB-GI-1/orders", "body": {"orders": [5]}}
