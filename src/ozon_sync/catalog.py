"""Read an Ozon shop catalog and publish a complete local SKU register."""

from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from .connections import store_alias
from .group_mapping import group_mapping
from .seller import _moscow_midnight


LIST = "/v3/product/list"
INFO = "/v3/product/info/list"


def _id(value):
    text = str(value)
    if type(value) not in (str, int) or not text.isascii() or not text.isdecimal():
        raise ValueError("Ozon returned an invalid catalog identifier")
    return text


def _call(client, path, data):
    payload, _ = client._request_page(path, data)
    if not isinstance(payload, dict):
        raise ValueError("Ozon returned an invalid catalog payload")
    return payload


def _listed(client, visibility, limit=100):
    products, cursors = {}, set()
    cursor = ""
    total = None
    for page in range(1, 1001):
        response = _call(client, LIST, {
            "filter": {"visibility": visibility}, "last_id": cursor, "limit": limit,
        }).get("result")
        if not isinstance(response, dict) or not isinstance(response.get("items"), list):
            raise ValueError("Ozon returned an invalid catalog page")
        count = response.get("total")
        if type(count) is not int or count < 0 or (total is not None and total != count):
            raise ValueError("Ozon catalog total changed or was omitted")
        total = count
        for item in response["items"]:
            product_id = _id(item.get("product_id")) if isinstance(item, dict) else _id(None)
            if product_id in products:
                raise ValueError("Ozon returned a duplicate catalog product")
            products[product_id] = item
        if len(products) == total:
            return products, page
        cursor = response.get("last_id")
        if (
            len(products) > total or not response["items"] or
            not isinstance(cursor, str) or not cursor or cursor in cursors
        ):
            raise ValueError("Ozon catalog pagination did not reach its declared total")
        cursors.add(cursor)
    raise ValueError("Ozon catalog exceeded the page budget")


def collect_catalog(client, store_id, *, observed_at):
    alias = store_alias(store_id)
    observed = datetime.fromisoformat(observed_at)
    if observed.utcoffset() is None:
        raise ValueError("Use a timezone-aware catalog timestamp")
    catalog_day = observed.astimezone(_moscow_midnight(observed.date()).tzinfo).date()
    populations = {state: _listed(client, state) for state in ("ALL", "ARCHIVED")}
    listed = {}
    for state, (products, _) in populations.items():
        for product_id, product in products.items():
            listed.setdefault(product_id, {})[state] = product
    ids = sorted(listed)
    cards = {}
    for offset in range(0, len(ids), 100):
        requested = set(ids[offset:offset + 100])
        items = _call(client, INFO, {"product_id": sorted(requested)}).get("items")
        if not isinstance(items, list):
            raise ValueError("Ozon omitted the requested catalog details")
        returned = {}
        for item in items:
            product_id = _id(item.get("id")) if isinstance(item, dict) else _id(None)
            if product_id in returned:
                raise ValueError("Ozon returned duplicate catalog details")
            returned[product_id] = item
        if set(returned) != requested:
            raise ValueError("Catalog details do not cover every listed product")
        cards.update(returned)

    rows, without_sku = {}, []
    for product_id, card in cards.items():
        sources = card.get("sources") or []
        if not isinstance(sources, list) or any(not isinstance(item, dict) for item in sources):
            raise ValueError("Ozon returned invalid SKU sources")
        sku_sources = {}
        views = listed[product_id]
        for value in [card.get("sku"), *(p.get("sku") for p in views.values())]:
            if value not in (None, 0, "0", ""):
                sku_sources.setdefault(_id(value), [])
        for source in sources:
            value = source.get("sku")
            if value not in (None, 0, "0", ""):
                sku_sources.setdefault(_id(value), []).append({
                    field: source.get(field) for field in ("source", "shipment_type")
                })
        if not sku_sources:
            without_sku.append(product_id)
        statuses = card.get("statuses") or {}
        if not isinstance(statuses, dict):
            raise ValueError("Ozon returned invalid catalog statuses")
        archived = card.get("is_archived")
        archived = archived if type(archived) is bool else "ARCHIVED" in views
        for sku, sources in sku_sources.items():
            if sku in rows:
                raise ValueError("The same SKU belongs to multiple catalog cards")
            rows[sku] = {
                "store_id": alias, "key": [alias, sku], "sku": sku, "product_id": product_id,
                "offer_id": card.get("offer_id"), "name": card.get("name"),
                "description_category_id": card.get("description_category_id"),
                "type_id": card.get("type_id"), "archived": archived,
                "status": statuses.get("status"), "status_name": statuses.get("status_name"),
                "visibility_sources": sorted(views), "sku_sources": sources,
                **group_mapping(alias, sku, catalog_day, sku_sources),
                "source": [LIST, INFO], "observed_at_utc": observed_at,
            }
    summary = {
        "store_id": alias, "complete": True, "schema_version": 1,
        "observed_at_utc": observed_at, "products": len(cards), "skus": len(rows),
        "products_without_sku": len(without_sku), "archived_skus": sum(row["archived"] for row in rows.values()),
        "populations": {name: {"products": len(items), "pages": pages}
                        for name, (items, pages) in populations.items()},
    }
    return summary, [rows[key] for key in sorted(rows)], without_sku


def capture_catalog(client, store_id, data_dir):
    alias = store_alias(store_id)
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    summary, records, without_sku = collect_catalog(client, alias, observed_at=now)
    root = Path(data_dir) / "catalog" / alias
    root.mkdir(parents=True, exist_ok=True)
    if any(p.is_symlink() for p in (Path(data_dir), root.parent, root)):
        raise ValueError("Catalog directories must be local")
    target = root / uuid4().hex
    with TemporaryDirectory(dir=root, prefix=".pending-") as tmp:
        stage = Path(tmp)
        lines = "".join(json.dumps(record, ensure_ascii=False) + "\n" for record in records)
        body = lines.encode("utf-8")
        (stage / "sku.jsonl").write_bytes(body)
        manifest = {**summary, "sha256": sha256(body).hexdigest(), "product_ids_without_sku": without_sku}
        (stage / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False) + "\n", encoding="utf-8")
        stage.rename(target)
    return {**summary, "catalog": str(target / "sku.jsonl")}
