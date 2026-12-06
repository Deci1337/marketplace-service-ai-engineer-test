"""Разбор выгрузки склада: `баркод;склад;остаток` (старый формат `баркод;остаток` — один склад).
Чистые функции, без ввода-вывода."""
import re
from dataclasses import dataclass, field

HEADER_V1 = ("баркод", "остаток")  # до появления второго склада: всё — «Основной»
HEADER = ("баркод", "склад", "остаток")
DEFAULT_WAREHOUSE = "Основной"
MAX_AMOUNT = 100_000  # верхняя граница остатка в API WB
_AMOUNT_RE = re.compile(r"\d+")


class FileFormatError(Exception):
    """Файл целиком не похож на выгрузку — на WB ничего не отправляем."""


@dataclass(frozen=True)
class BadRow:
    line: int
    barcode: str
    value: str
    reason: str
    warehouse: str = DEFAULT_WAREHOUSE


@dataclass
class ParseResult:
    stocks: dict[str, dict[str, int]] = field(default_factory=dict)  # склад -> баркод -> остаток
    bad_rows: list[BadRow] = field(default_factory=list)
    # Отрицательный остаток — ошибка учёта, товара скорее всего нет (заказчик): отправляем 0 и показываем.
    zeroed: list[BadRow] = field(default_factory=list)
    data_rows: int = 0  # непустых строк данных (без заголовка)


def decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise FileFormatError(f"файл не в UTF-8: {e}") from e


def parse_stocks(text: str, warehouses: set[str] | None = None) -> ParseResult:
    """warehouses — склады из настроек; строка с другим складом плохая (не угадываем, куда её писать)."""
    lines = text.splitlines()  # понимает и CRLF, и LF вперемешку
    if not lines or not lines[0].strip():
        return ParseResult()
    header = tuple(c.strip().lower() for c in lines[0].split(";"))
    if header not in (HEADER, HEADER_V1):
        raise FileFormatError(f"неожиданный заголовок: {lines[0]!r}, ожидается 'баркод;склад;остаток'")
    ncols = len(header)

    # Файл пишется поверх: если в конце нет перевода строки, последняя строка могла оборваться
    # («152» -> «1»). Такую строку не отправляем.
    truncated_line = len(lines) if not text.endswith(("\n", "\r")) else None

    result = ParseResult()
    # Один баркод на двух складах — не дубль, поэтому ключ (склад, баркод)
    seen: dict[tuple[str, str], tuple[int, int]] = {}  # -> (остаток, строка)
    conflicts: dict[tuple[str, str], list[tuple[int, str]]] = {}

    for line_no, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        result.data_rows += 1
        parts = line.split(";")
        if len(parts) != ncols:
            result.bad_rows.append(BadRow(line_no, parts[0].strip(), line, f"ожидается {ncols} колонки"))
            continue
        barcode, value = parts[0].strip(), parts[-1].strip()
        wh = parts[1].strip() if ncols == 3 else DEFAULT_WAREHOUSE
        if line_no == truncated_line:
            reason = "нет перевода строки в конце файла — строка могла оборваться"
        elif warehouses is not None and wh not in warehouses:
            reason = f"неизвестный склад {wh!r}, в настройках: {', '.join(sorted(warehouses))}"
        else:
            reason = _validate(barcode, value)
        if reason:
            result.bad_rows.append(BadRow(line_no, barcode, value, reason, wh))
            continue
        amount = int(value)
        if amount < 0:
            result.zeroed.append(BadRow(line_no, barcode, value, "отрицательный остаток — ошибка учёта, на WB отправлен 0", wh))
            amount = 0
        key = (wh, barcode)
        if key in conflicts:
            conflicts[key].append((line_no, value))
        elif key in seen:
            prev_amount, prev_line = seen[key]
            if prev_amount != amount:  # одинаковые дубли просто схлопываем
                conflicts[key] = [(prev_line, str(prev_amount)), (line_no, value)]
                del seen[key]
        else:
            seen[key] = (amount, line_no)

    for (wh, barcode), occurrences in conflicts.items():
        values = ", ".join(v for _, v in occurrences)
        for line_no, value in occurrences:
            result.bad_rows.append(
                BadRow(line_no, barcode, value, f"баркод повторяется с разными остатками ({values})", wh)
            )
    result.bad_rows.sort(key=lambda r: r.line)
    for (wh, barcode), (amount, _) in seen.items():
        result.stocks.setdefault(wh, {})[barcode] = amount
    # конфликт важнее
    result.zeroed = [z for z in result.zeroed if z.barcode in result.stocks.get(z.warehouse, {})]
    return result


def _validate(barcode: str, value: str) -> str | None:
    if not barcode:
        return "пустой баркод"
    if any(c.isspace() for c in barcode):
        return "пробел в баркоде"
    if not value:
        return "пустой остаток"
    if value.startswith("-") and _AMOUNT_RE.fullmatch(value[1:]):
        return None  # отрицательный остаток: не ошибка строки, а ошибка учёта — см. ParseResult.zeroed
    if not _AMOUNT_RE.fullmatch(value):
        return "остаток не целое число"
    if int(value) > MAX_AMOUNT:
        return f"остаток больше {MAX_AMOUNT}"
    return None
