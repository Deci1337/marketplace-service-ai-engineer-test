import dataclasses

import pytest

from stocksync.config import Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        wb_token="secret-token-123456",
        content_url="https://content.test",
        marketplace_url="https://mp.test",
        common_url="https://common.test",
        warehouses={"Основной": 7},
        stocks_file=str(tmp_path / "stocks.csv"),
        interval_sec=60,
        batch_size=1000,
        request_interval_sec=0,
        max_attempts=5,
        mapping_ttl_sec=600,
        stale_run_sec=180,
        stale_file_sec=600,
        not_found_warn=50,
        file_quiet_sec=0,
        db_path=str(tmp_path / "db.sqlite"),
        log_dir=str(tmp_path / "logs"),
        host="127.0.0.1",
        port=0,
    )


@pytest.fixture
def make_settings(settings):
    return lambda **kw: dataclasses.replace(settings, **kw)
