"""Local namespaces and explicit credential selection for independent shops."""

from hashlib import sha256
import os
from pathlib import Path
import re

from .seller import SellerClient


DEFAULT_STORE = "sportberry"


def store_alias(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9-]{0,31}", value):
        raise ValueError("Invalid store alias")
    return value


def seller_for_store(store_id, environ=None):
    alias = store_alias(store_id)
    env = os.environ if environ is None else environ
    prefix = "OZON_" + alias.upper().replace("-", "_")
    id_name, key_name = f"{prefix}_CLIENT_ID", f"{prefix}_API_KEY"
    if alias == DEFAULT_STORE and id_name not in env and key_name not in env:
        return SellerClient.from_env(env)
    if not env.get(id_name) or not env.get(key_name):
        raise ValueError(f"Missing credentials for store {alias}")
    return SellerClient(env[id_name], env[key_name])


def report_target(target, store_id):
    if target.get("store_id", DEFAULT_STORE) != store_alias(store_id):
        raise ValueError("Report target and selected store do not match")


def sheets_environ(store_id, environ=None):
    alias = store_alias(store_id)
    env = os.environ if environ is None else environ
    name = "GOOGLE_" + alias.upper().replace("-", "_") + "_SERVICE_ACCOUNT_JSON"
    value = env.get(name)
    if alias == DEFAULT_STORE and name not in env:
        value = env.get("GOOGLE_SERVICE_ACCOUNT_JSON")
    if not value:
        raise ValueError(f"Missing Google Sheets credentials for store {alias}")
    return {"GOOGLE_SERVICE_ACCOUNT_JSON": value}


def bind_store(data_dir, store_id, client):
    """Remember the local cabinet identity and reject a different cabinet at that alias."""
    alias = store_alias(store_id)
    root = Path(data_dir) / "connections"
    if Path(data_dir).is_symlink() or root.is_symlink():
        raise ValueError("Store bindings must be local")
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    # SellerClient validates and retains the account header for every API request.
    identity = sha256(client._headers["Client-Id"].encode()).hexdigest()
    path = root / f"{alias}.sha256"
    for other in root.glob("*.sha256"):
        if other.is_symlink():
            raise ValueError("Store bindings must be local files")
        if other != path and other.read_text(encoding="ascii").strip() == identity:
            raise ValueError("This Ozon cabinet is already assigned to a different store")
    try:
        with path.open("x", encoding="ascii") as file:
            file.write(identity + "\n")
    except FileExistsError:
        if path.is_symlink() or path.read_text(encoding="ascii").strip() != identity:
            raise ValueError("Configured Ozon cabinet does not match the local store binding") from None
