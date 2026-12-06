from __future__ import annotations
from datetime import datetime, date
from io import BytesIO
from typing import Any
import csv

from openpyxl import load_workbook
from sqlalchemy.orm import Session
from app.models import Product, SalesHistory, InventoryBatch


def _norm(s: Any) -> str:
    return str(s or "").strip().lower().replace("ё", "е")


def _parse_date(v: Any) -> date | None:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    s = str(v).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y.%m.%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    # try excel serial-like
    try:
        # pandas-less fallback not needed; openpyxl gives datetime usually
        return datetime.fromisoformat(s).date()
    except Exception:
        return None


def _parse_float(v: Any) -> float | None:
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    s = str(v).strip().replace(" ", "").replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def _read_table(filename: str, content: bytes) -> list[dict[str, Any]]:
    name = (filename or "").lower()
    if name.endswith(".csv"):
        # try utf-8-sig then cp1251
        text = None
        for enc in ("utf-8-sig", "utf-8", "cp1251"):
            try:
                text = content.decode(enc)
                break
            except Exception:
                continue
        if text is None:
            text = content.decode("utf-8", errors="ignore")
        # detect delimiter
        sample = text[:2000]
        delimiter = ";"
        try:
            dialect = csv.Sniffer().sniff(sample, delimiters=";,	,")
            delimiter = dialect.delimiter
        except Exception:
            if sample.count(",") > sample.count(";"):
                delimiter = ","
        reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
        return [dict(row) for row in reader]

    # excel
    try:
        wb = load_workbook(BytesIO(content), data_only=True)
    except Exception as e:
        raise ValueError("Не удалось прочитать Excel-файл. Поддерживается формат .xlsx/.csv. Для .xls сохраните файл как .xlsx или CSV.")
    ws = wb.active
    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        return []
    headers = [str(h).strip() if h is not None else "" for h in rows[0]]
    out = []
    for row in rows[1:]:
        if all(v is None or str(v).strip() == "" for v in row):
            continue
        item = {}
        for i, h in enumerate(headers):
            if not h:
                continue
            item[h] = row[i] if i < len(row) else None
        out.append(item)
    return out


def _find_col(row: dict[str, Any], candidates: list[str]) -> Any:
    norm_map = {_norm(k): k for k in row.keys()}
    for c in candidates:
        key = norm_map.get(_norm(c))
        if key is not None:
            return row.get(key)
    # partial match
    for nk, orig in norm_map.items():
        for c in candidates:
            if _norm(c) and _norm(c) in nk:
                return row.get(orig)
    return None


def _match_product(db: Session, sku_value: Any, name_value: Any) -> Product | None:
    sku = str(sku_value or "").strip()
    name = str(name_value or "").strip()
    if sku:
        p = db.query(Product).filter(Product.sku_code == sku).first()
        if p:
            return p
    if name:
        p = db.query(Product).filter(Product.name == name).first()
        if p:
            return p
        # case-insensitive simple match
        for prod in db.query(Product).all():
            if _norm(prod.name) == _norm(name):
                return prod
    if sku:
        for prod in db.query(Product).all():
            if _norm(prod.sku_code) == _norm(sku):
                return prod
    return None


def import_sales_history(db: Session, filename: str, content: bytes, mode: str = "replace") -> dict:
    rows = _read_table(filename, content)
    if not rows:
        return {"ok": False, "error": "Файл пустой или не удалось прочитать таблицу.", "imported": 0}

    if mode == "replace":
        db.query(SalesHistory).delete()
        db.flush()

    imported = 0
    skipped = 0
    unknown = []
    for row in rows:
        date_v = _find_col(row, ["Дата", "date", "sale_date", "День", "Дата продажи"])
        sku_v = _find_col(row, ["SKU", "sku", "sku_code", "Артикул", "Код"])
        name_v = _find_col(row, ["Номенклатура", "Товар", "name", "product", "Наименование"])
        qty_v = _find_col(row, ["Количество", "qty", "quantity", "sales", "Продажи", "Кол-во"])
        d = _parse_date(date_v)
        q = _parse_float(qty_v)
        if d is None or q is None:
            skipped += 1
            continue
        product = _match_product(db, sku_v, name_v)
        if not product:
            skipped += 1
            label = str(sku_v or name_v or "").strip()
            if label and label not in unknown and len(unknown) < 10:
                unknown.append(label)
            continue
        db.add(SalesHistory(product_id=product.id, sale_date=d, quantity=max(0.0, q)))
        imported += 1

    db.commit()
    return {"ok": True, "imported": imported, "skipped": skipped, "unknown": unknown, "total_rows": len(rows)}


def import_inventory(db: Session, filename: str, content: bytes, mode: str = "replace") -> dict:
    rows = _read_table(filename, content)
    if not rows:
        return {"ok": False, "error": "Файл пустой или не удалось прочитать таблицу.", "imported": 0}

    if mode == "replace":
        db.query(InventoryBatch).delete()
        db.flush()

    imported = 0
    skipped = 0
    unknown = []
    today = date.today()
    for row in rows:
        sku_v = _find_col(row, ["SKU", "sku", "sku_code", "Артикул", "Код"])
        name_v = _find_col(row, ["Номенклатура", "Товар", "name", "product", "Наименование"])
        qty_v = _find_col(row, ["Количество", "qty", "quantity", "Остаток", "Остатки", "Кол-во"])
        recv_v = _find_col(row, ["Дата поступления", "received_date", "Дата", "date"])
        exp_v = _find_col(row, ["Срок годности", "Годен до", "expiry_date", "expires_at", "Дата окончания срока"])
        q = _parse_float(qty_v)
        if q is None:
            skipped += 1
            continue
        product = _match_product(db, sku_v, name_v)
        if not product:
            skipped += 1
            label = str(sku_v or name_v or "").strip()
            if label and label not in unknown and len(unknown) < 10:
                unknown.append(label)
            continue
        received = _parse_date(recv_v) or today
        expiry = _parse_date(exp_v) or received
        db.add(InventoryBatch(
            product_id=product.id,
            quantity=max(0.0, q),
            remaining_quantity=max(0.0, q),
            received_date=received,
            expiry_date=expiry,
            note="Импорт из файла",
        ))
        imported += 1

    db.commit()
    return {"ok": True, "imported": imported, "skipped": skipped, "unknown": unknown, "total_rows": len(rows)}
