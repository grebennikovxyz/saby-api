"""Conservative local at-most-once protection for order creation."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import sqlite3
from client import SabyClient
from contextlib import closing
from pathlib import Path


def reserve(request_id: str, body: dict) -> dict | None:
    root = Path(os.environ.get("SABY_STATE_DIR", Path.home() / ".saby-mcp"))
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    credentials = SabyClient.credentials()
    key = credentials["secret_key"].encode()
    scope = hmac.new(key, credentials["app_client_id"].encode(), hashlib.sha256).hexdigest()
    fingerprint = hmac.new(key, json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(), hashlib.sha256).hexdigest()
    with closing(sqlite3.connect(root / "operations.sqlite3", timeout=10)) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS operations (scope TEXT, request_id TEXT, fingerprint TEXT NOT NULL, status TEXT NOT NULL, external_id TEXT, PRIMARY KEY(scope,request_id))")
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT fingerprint,status,external_id FROM operations WHERE scope=? AND request_id=?", (scope, request_id)).fetchone()
        if old:
            if old[0] != fingerprint:
                raise ValueError("Этот request_id уже использован с другими параметрами.")
            return {"status": old[1], "externalId": old[2], "message": "Повторная запись не выполнена. При неизвестном результате сначала сверьте заказы в Saby."}
        db.execute("INSERT INTO operations VALUES (?,?,?,'unknown',NULL)", (scope, request_id, fingerprint))
    return None


def complete(request_id: str, external_id: str) -> None:
    root = Path(os.environ.get("SABY_STATE_DIR", Path.home() / ".saby-mcp"))
    credentials = SabyClient.credentials()
    scope = hmac.new(credentials["secret_key"].encode(), credentials["app_client_id"].encode(), hashlib.sha256).hexdigest()
    with closing(sqlite3.connect(root / "operations.sqlite3", timeout=10)) as db, db:
        db.execute("UPDATE operations SET status='created', external_id=? WHERE scope=? AND request_id=?", (external_id, scope, request_id))
