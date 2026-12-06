import os
from dataclasses import dataclass

from dotenv import load_dotenv


class ConfigError(Exception):
    pass


# Оба склада наши (заказчик, раунд 2): «Склад Люберцы» ведёт та же складская программа
DEFAULT_WAREHOUSES = "Основной=379010,Люберцы=146108"


def parse_warehouses(raw: str) -> dict[str, int]:
    """«Основной=379010,Люберцы=146108» -> {"Основной": 379010, "Люберцы": 146108}."""
    result: dict[str, int] = {}
    for part in raw.split(","):
        name, sep, wid = part.partition("=")
        name, wid = name.strip(), wid.strip()
        if not sep or not name or not wid.isdigit():
            raise ConfigError(f"WB_WAREHOUSES: ожидается «название=id», получено {part!r}")
        if name in result or int(wid) in result.values():
            raise ConfigError(f"WB_WAREHOUSES: склад {part!r} указан дважды")
        result[name] = int(wid)
    return result


@dataclass(frozen=True)
class Settings:
    wb_token: str
    content_url: str
    marketplace_url: str
    common_url: str
    warehouses: dict[str, int]  # название склада в выгрузке -> id склада WB
    stocks_file: str
    interval_sec: float
    batch_size: int
    request_interval_sec: float
    max_attempts: int
    mapping_ttl_sec: float
    stale_run_sec: float
    stale_file_sec: float
    not_found_warn: int
    file_quiet_sec: float
    db_path: str
    log_dir: str
    host: str
    port: int

    @classmethod
    def from_env(cls) -> "Settings":
        load_dotenv()
        token = os.getenv("WB_TOKEN", "").strip()
        if not token:
            raise ConfigError("WB_TOKEN не задан (см. .env.example)")
        warehouses = parse_warehouses(os.getenv("WB_WAREHOUSES", DEFAULT_WAREHOUSES))
        batch = int(os.getenv("BATCH_SIZE", "1000"))
        if not 1 <= batch <= 1000:
            raise ConfigError("BATCH_SIZE должен быть от 1 до 1000")
        return cls(
            wb_token=token,
            content_url=os.getenv("WB_CONTENT_URL", "https://content-api.essentq.ru").rstrip("/"),
            marketplace_url=os.getenv("WB_MARKETPLACE_URL", "https://marketplace-api.essentq.ru").rstrip("/"),
            common_url=os.getenv("WB_COMMON_URL", "https://common-api.essentq.ru").rstrip("/"),
            warehouses=warehouses,
            stocks_file=os.getenv("STOCKS_FILE", "exchange/stocks.csv"),
            interval_sec=float(os.getenv("INTERVAL_SEC", "60")),
            batch_size=batch,
            request_interval_sec=float(os.getenv("REQUEST_INTERVAL_SEC", "0.6")),
            max_attempts=int(os.getenv("MAX_ATTEMPTS", "5")),
            mapping_ttl_sec=float(os.getenv("MAPPING_TTL_SEC", "600")),
            stale_run_sec=float(os.getenv("STALE_RUN_SEC", "180")),
            stale_file_sec=float(os.getenv("STALE_FILE_SEC", "600")),
            not_found_warn=int(os.getenv("NOT_FOUND_WARN", "50")),
            file_quiet_sec=float(os.getenv("FILE_QUIET_SEC", "5")),
            db_path=os.getenv("DB_PATH", "data/stocksync.db"),
            log_dir=os.getenv("LOG_DIR", "logs"),
            host=os.getenv("HOST", "0.0.0.0"),
            port=int(os.getenv("PORT", "8080")),
        )
