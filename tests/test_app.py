from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import sqlite3
import tarfile
import threading
import uuid
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from app import database, orange_sticker
from app.main import app
from app import providers
from app.providers import ProviderError, _normalize_upcitemdb, provider_statuses, run_provider
from app.security import hash_password
from scripts import update_server


@pytest.fixture
def client(tmp_path, monkeypatch):
    data_dir = tmp_path / "data"
    monkeypatch.setattr(database, "DATA_DIR", data_dir)
    monkeypatch.setattr(database, "DB_PATH", data_dir / "inventory.sqlite3")
    monkeypatch.setattr(database, "UPLOAD_DIR", data_dir / "uploads")
    monkeypatch.setattr(database, "INTAKE_UPLOAD_DIR", data_dir / "intake")
    monkeypatch.setattr("app.main.UPLOAD_DIR", data_dir / "uploads")
    monkeypatch.setattr("app.main.INTAKE_UPLOAD_DIR", data_dir / "intake")
    monkeypatch.setenv("INVENTORY_USERS", "")
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def admin_headers(monkeypatch):
    password = "correct horse battery staple 2026"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({"owner": hash_password(password)}))
    token = base64.b64encode(f"owner:{password}".encode()).decode()
    return {"Authorization": f"Basic {token}"}


def create_item(client: TestClient, headers: dict, **overrides) -> dict:
    item = {
        "name": "LED pendant light",
        "brand": "Example",
        "model": "L-100",
        "barcode": "123456789012",
        "category": "Lighting",
        "description": "Dimmable ceiling light",
        "condition": "open_box",
        "quantity": 3,
        "reserved_quantity": 0,
        "sold_quantity": 0,
        "availability": "available",
        "asking_price": 24.95,
        "private_notes": "Inspect wiring before sale",
        "storage_location": "Garage / shelf B / bin 4",
        "is_published": True,
    }
    item.update(overrides)
    response = client.post("/api/admin/items", json=item, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_private_system_health_owner_and_machine_access(client, admin_headers, monkeypatch):
    from app import monitoring

    password = "secondary-user-test-password"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "other": hash_password(password),
    }))
    other_headers = {"Authorization": "Basic " + base64.b64encode(f"other:{password}".encode()).decode()}
    monkeypatch.setattr(monitoring, "public_health", lambda: {
        "public_catalog": {"status": "ok", "http_status": 200},
        "public_esl_api": {"status": "ok", "http_status": 401},
    })
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/system-health").status_code == 401
    assert client.get("/system-health", headers=other_headers).status_code == 403
    assert client.get("/system-health", headers=admin_headers).status_code == 200
    assert client.get("/api/admin/system/health", headers=other_headers).status_code == 403
    failed_headers = {"Authorization": "Basic " + base64.b64encode(b"other:incorrect").decode()}
    assert client.get("/api/admin/items", headers=failed_headers).status_code == 401
    login_page = client.get("/login")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text).group(1)
    assert client.post("/login", data={"username": "other", "password": "wrong", "csrf_token": csrf}).status_code == 401
    response = client.get("/api/admin/system/health", headers=admin_headers)
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["checks"]["security"]["failed_signins_24h"] == 2
    assert response.json()["checks"]["database"]["status"] == "ok"

    token = "independent-monitoring-test-token"
    monkeypatch.setenv("MONITORING_TOKEN_SHA256", hashlib.sha256(token.encode()).hexdigest())
    assert client.get("/api/monitoring/health", headers={"Authorization": f"Bearer {token}"}).status_code == 403
    monkeypatch.setenv("MONITORING_ALLOW_INSECURE_HTTP", "1")
    assert client.get("/api/monitoring/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/monitoring/health", headers={"Authorization": f"Bearer {token}"}).status_code == 200
    monkeypatch.setenv("APP_ENV", "production")
    assert client.get("/api/monitoring/health", headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_public_health_probes_expected_endpoints_without_credentials(monkeypatch):
    import httpx
    from app import monitoring

    requests = []
    def handler(request):
        requests.append(request)
        if request.url.path == "/":
            return httpx.Response(200, headers={"content-type": "text/html"}, text="catalog")
        return httpx.Response(401, headers={"content-type": "application/json"}, json={"detail": "Authentication required"})

    real_client = httpx.Client
    monkeypatch.setattr(monitoring.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(handler), **kwargs))
    monkeypatch.setenv("PUBLIC_CATALOG_URL", "https://example.test")
    checks = monitoring.public_health()
    assert checks["public_catalog"]["status"] == "ok"
    assert checks["public_esl_api"]["status"] == "ok"
    assert "unauthenticated probe was rejected" in checks["public_esl_api"]["detail"]
    assert "Device credentials are not tested" in checks["public_esl_api"]["detail"]
    assert [request.url.path for request in requests] == ["/", "/api/esl/device/poll"]
    assert all("authorization" not in request.headers for request in requests)
    def unexpected_response(request):
        return httpx.Response(200, headers={"content-type": "application/json"}, json={})
    monkeypatch.setattr(monitoring.httpx, "Client", lambda **kwargs: real_client(transport=httpx.MockTransport(unexpected_response), **kwargs))
    checks = monitoring.public_health()
    assert checks["public_esl_api"]["status"] == "failed"
    assert "Expected an HTTP 401 JSON response" in checks["public_esl_api"]["detail"]
    monkeypatch.setenv("PUBLIC_CATALOG_URL", "http://example.test")
    assert monitoring.public_health()["public_catalog"]["status"] == "unavailable"


def test_esl_tracks_latest_item_state_and_requires_display_ack(client, admin_headers, monkeypatch):
    client.post("/api/admin/categories", headers=admin_headers, json={"name": "Lighting"})
    item = create_item(client, admin_headers)
    created = client.post("/api/esl/devices", headers=admin_headers, json={"name": "Shelf A"})
    assert created.status_code == 201
    device = created.json()
    device_headers = {"Authorization": f"Bearer {device['token']}"}
    assert client.post("/api/esl/device/poll", headers=device_headers, json={}).status_code == 403
    monkeypatch.setenv("ESL_ALLOW_INSECURE_HTTP", "1")
    monkeypatch.setenv("APP_ENV", "production")
    assert client.post("/api/esl/device/poll", headers=device_headers, json={}).status_code == 403
    monkeypatch.setenv("APP_ENV", "development")
    assert client.put(
        f"/api/esl/devices/{device['id']}/assignment", headers=admin_headers, json={"item_id": item["id"]}
    ).status_code == 200
    first = client.post("/api/esl/device/poll", headers=device_headers, json={}).json()
    assert first["content"] == {
        "name": item["name"], "condition": "open_box", "price_cents": 2495, "availability": "available"
    }
    assert client.get("/api/esl/devices", headers=admin_headers).json()[0]["status"] == "pending"
    assert client.post(
        "/api/esl/device/poll", headers=device_headers, json={"displayed_version": first["version"] + 1}
    ).status_code == 409
    ack = client.post(
        "/api/esl/device/poll", headers=device_headers, json={"displayed_version": first["version"]}
    )
    assert ack.status_code == 200
    assert client.get("/api/esl/devices", headers=admin_headers).json()[0]["status"] == "updated"

    assert client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"asking_price": 17.50}).status_code == 200
    assert client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"asking_price": 12.00}).status_code == 200
    pending = client.get("/api/esl/devices", headers=admin_headers).json()[0]
    assert pending["status"] == "pending"
    latest = client.post("/api/esl/device/poll", headers=device_headers, json={}).json()
    assert latest["version"] == first["version"] + 2
    assert latest["content"]["price_cents"] == 1200
    assert client.post(
        "/api/esl/device/poll", headers=device_headers, json={"displayed_version": first["version"]}
    ).json()["version"] == latest["version"]
    assert client.get("/api/esl/devices", headers=admin_headers).json()[0]["status"] == "pending"
    assert client.post(
        "/api/esl/device/poll", headers=device_headers, json={"displayed_version": latest["version"]}
    ).status_code == 200
    assert client.get("/api/esl/devices", headers=admin_headers).json()[0]["status"] == "updated"
    assert client.delete(f"/api/admin/items/{item['id']}", headers=admin_headers).status_code == 204
    cleared = client.post("/api/esl/device/poll", headers=device_headers, json={}).json()
    assert cleared["version"] == latest["version"] + 1
    assert cleared["content"] is None


def test_esl_image_modes_versioning_and_generated_qr(client, admin_headers, monkeypatch):
    import zxingcpp

    monkeypatch.setenv("ESL_ALLOW_INSECURE_HTTP", "1")
    item = create_item(client, admin_headers)
    device = client.post("/api/esl/devices", headers=admin_headers, json={"name": "Image display"}).json()
    headers = {"Authorization": f"Bearer {device['token']}"}
    path = f"/api/esl/devices/{device['id']}"
    assert client.put(f"{path}/assignment", headers=admin_headers, json={"item_id": item["id"]}).status_code == 200
    assert client.put(f"{path}/mode", headers=admin_headers, json={"mode": "image"}).status_code == 422
    assert client.put(f"{path}/mode", headers=admin_headers, json={"mode": "label"}).status_code == 200
    snapshot = client.post("/api/esl/device/poll", headers=headers, json={}).json()
    assert snapshot["content"] == {"image": True}
    response = client.get("/api/esl/device/image", headers=headers, params={"version": snapshot["version"]})
    assert response.status_code == 200
    assert len(response.content) == 320 * 240 * 2
    pixels = []
    for offset in range(0, len(response.content), 2):
        pixel = int.from_bytes(response.content[offset:offset + 2], "big")
        pixels.append(((pixel >> 11) * 255 // 31, ((pixel >> 5) & 63) * 255 // 63, (pixel & 31) * 255 // 31))
    image = Image.new("RGB", (320, 240))
    image.putdata(pixels)
    assert item["item_number"] in [code.text for code in zxingcpp.read_barcodes(image)]

    original = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(original, format="PNG")
    assert client.put(
        f"{path}/image", headers=admin_headers, files={"file": ("red.png", original.getvalue(), "image/png")}
    ).status_code == 200
    assert client.get("/api/esl/device/image", headers=headers, params={"version": snapshot["version"]}).status_code == 409
    latest = client.post("/api/esl/device/poll", headers=headers, json={}).json()
    response = client.get("/api/esl/device/image", headers=headers, params={"version": latest["version"]})
    assert response.status_code == 200
    assert response.content[:2] == b"\xff\xff"
    center = (120 * 320 + 160) * 2
    assert response.content[center:center + 2] == b"\xf8\x00"
    assert client.get("/api/esl/device/image", params={"version": latest["version"]}).status_code == 401
    assert client.put(f"{path}/mode", json={"mode": "text"}).status_code == 401
    assert client.put(
        f"{path}/image", headers=admin_headers, files={"file": ("bad.png", b"bad", "image/png")}
    ).status_code == 415
    assert client.put(f"{path}/mode", headers=admin_headers, json={"mode": "text"}).status_code == 200
    assert client.post("/api/esl/device/poll", headers=headers, json={}).json()["content"]["name"] == item["name"]


def test_esl_trigger_rolls_back_and_revoked_token_cannot_poll(client, admin_headers, monkeypatch):
    monkeypatch.setenv("ESL_ALLOW_INSECURE_HTTP", "1")
    client.post("/api/admin/categories", headers=admin_headers, json={"name": "Lighting"})
    item = create_item(client, admin_headers)
    device = client.post("/api/esl/devices", headers=admin_headers, json={"name": "Screen"}).json()
    headers = {"Authorization": f"Bearer {device['token']}"}
    client.put(f"/api/esl/devices/{device['id']}/assignment", headers=admin_headers, json={"item_id": item["id"]})
    initial = client.post("/api/esl/device/poll", headers=headers, json={}).json()
    with pytest.raises(RuntimeError):
        with database.connect_db() as connection:
            connection.execute("UPDATE items SET asking_price_cents = 1 WHERE id = ?", (item["id"],))
            raise RuntimeError("roll back")
    unchanged = client.post("/api/esl/device/poll", headers=headers, json={}).json()
    assert unchanged == initial
    with database.connect_db() as connection:
        connection.execute("UPDATE items SET asking_price_cents = 199 WHERE id = ?", (item["id"],))
    changed = client.post("/api/esl/device/poll", headers=headers, json={}).json()
    assert changed["version"] == initial["version"] + 1
    assert changed["content"]["price_cents"] == 199
    assert client.delete(f"/api/esl/devices/{device['id']}", headers=admin_headers).status_code == 204
    assert client.post("/api/esl/device/poll", headers=headers, json={}).status_code == 401


def test_esl_long_poll_returns_after_price_change(client, admin_headers, monkeypatch):
    from app import esl

    monkeypatch.setenv("ESL_ALLOW_INSECURE_HTTP", "1")
    client.post("/api/admin/categories", headers=admin_headers, json={"name": "Lighting"})
    item = create_item(client, admin_headers)
    device = client.post("/api/esl/devices", headers=admin_headers, json={"name": "Screen"}).json()
    headers = {"Authorization": f"Bearer {device['token']}"}
    client.put(f"/api/esl/devices/{device['id']}/assignment", headers=admin_headers, json={"item_id": item["id"]})
    first = client.post("/api/esl/device/poll", headers=headers, json={}).json()
    waiting = threading.Event()
    original = esl.device_version

    def signal_wait(token_hash):
        result = original(token_hash)
        waiting.set()
        return result

    monkeypatch.setattr(esl, "device_version", signal_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(
            client.post, "/api/esl/device/poll", headers=headers,
            json={"displayed_version": first["version"], "wait_version": first["version"]},
        )
        assert waiting.wait(5)
        assert client.patch(
            f"/api/admin/items/{item['id']}", headers=admin_headers, json={"asking_price": 8.75}
        ).status_code == 200
        response = future.result(timeout=5)
    assert response.status_code == 200
    assert response.json()["version"] == first["version"] + 1
    assert response.json()["content"]["price_cents"] == 875


def test_esl_workspace_isolation_and_backup_secrets(client, admin_headers, monkeypatch, tmp_path):
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("owner-password"), "seller": hash_password("seller-password")
    }))
    owner_headers = {"Authorization": "Basic " + base64.b64encode(b"owner:owner-password").decode()}
    seller_headers = {"Authorization": "Basic " + base64.b64encode(b"seller:seller-password").decode()}
    client.post("/api/admin/categories", headers=seller_headers, json={"name": "Lighting"})
    item = create_item(client, seller_headers)
    device = client.post("/api/esl/devices", headers=owner_headers, json={"name": "Owner"}).json()
    with database.connect_db() as connection:
        connection.execute(
            "INSERT INTO user_accounts(username, password_hash, created_at) VALUES (?, ?, ?)",
            ("backup-only-test", "sensitive-account-hash-marker", 1),
        )
    assert client.get("/api/esl/devices", headers=seller_headers).json() == []
    assert client.put(
        f"/api/esl/devices/{device['id']}/assignment", headers=owner_headers, json={"item_id": item["id"]}
    ).status_code == 404
    assert client.delete(f"/api/esl/devices/{device['id']}", headers=seller_headers).status_code == 404
    backup = client.get("/api/admin/backups/download", headers=owner_headers)
    with zipfile.ZipFile(io.BytesIO(backup.content)) as archive:
        db_path = tmp_path / "scoped.sqlite3"
        snapshot = archive.read("inventory.sqlite3")
        db_path.write_bytes(snapshot)
    with sqlite3.connect(db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM esl_devices").fetchone()[0] == 0
    assert device["token"] not in backup.text
    assert hashlib.sha256(device["token"].encode("ascii")).hexdigest().encode("ascii") not in snapshot
    assert b"sensitive-account-hash-marker" not in snapshot


def test_invitation_creates_isolated_account_once(client, admin_headers, monkeypatch):
    monkeypatch.setattr("app.accounts.DEFAULT_OWNER", "owner")
    response = client.post("/api/admin/account-invitations", headers=admin_headers)
    assert response.status_code == 201
    invitation = response.json()["invitation"]
    form = client.get("/signup")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', form.text).group(1)
    payload = {
        "username": "new-seller", "password": "a sufficiently long password",
        "invitation": invitation, "csrf_token": csrf,
    }
    assert client.post("/signup", data={**payload, "csrf_token": "wrong"}).status_code == 403
    form = client.get("/signup")
    payload["csrf_token"] = re.search(r'name="csrf_token" value="([^"]+)"', form.text).group(1)
    assert client.post("/signup", data=payload, follow_redirects=False).status_code == 303
    form = client.get("/signup")
    payload["csrf_token"] = re.search(r'name="csrf_token" value="([^"]+)"', form.text).group(1)
    assert client.post("/signup", data={**payload, "username": "another-seller"}).status_code == 400
    seller_headers = {
        "Authorization": "Basic " + base64.b64encode(b"new-seller:a sufficiently long password").decode()
    }
    assert client.get("/api/admin/workspaces", headers=seller_headers).json() == [{"username": "new-seller"}]
    assert client.post("/api/admin/account-invitations", headers=seller_headers).status_code == 403
    assert client.get("/api/admin/items", headers={**seller_headers, "X-Inventory-Owner": "owner"}).status_code == 404
    assert client.get("/api/public/categories?owner=new-seller").status_code == 200
    assert client.post("/api/admin/items", headers=seller_headers, json={
        "name": "New item", "category": "Lighting", "condition": "open_box", "quantity": 1,
        "availability": "available", "asking_price": 5,
    }).status_code == 201


def test_expired_invitation_is_rejected(client, admin_headers, monkeypatch):
    monkeypatch.setattr("app.accounts.DEFAULT_OWNER", "owner")
    invitation = client.post("/api/admin/account-invitations", headers=admin_headers).json()["invitation"]
    with database.connect_db() as connection:
        connection.execute("UPDATE account_invitations SET expires_at = 0")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/signup").text).group(1)
    response = client.post("/signup", data={
        "username": "new-seller", "password": "a sufficiently long password",
        "invitation": invitation, "csrf_token": csrf,
    })
    assert response.status_code == 400
    assert "invalid or expired" in response.text


def test_admin_can_download_database_and_all_photo_directories(client, admin_headers, tmp_path):
    item = create_item(client, admin_headers, is_published=False)
    database.UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    database.INTAKE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    (database.UPLOAD_DIR / "item-photo.jpg").write_bytes(b"item-photo")
    (database.INTAKE_UPLOAD_DIR / "staged-photo.jpg").write_bytes(b"staged-photo")
    with database.connect_db() as connection:
        connection.execute(
            """
            INSERT INTO item_photos(id, item_id, kind, filename, media_type, created_at)
            VALUES (?, ?, 'product', 'item-photo.jpg', 'image/jpeg', '2026-01-01T00:00:00+00:00')
            """,
            ("owner-photo", item["id"]),
        )
        connection.execute(
            """
            INSERT INTO assisted_intakes(id, owner_username, created_at, expires_at)
            VALUES ('owner-intake', 'owner', '2026-01-01T00:00:00+00:00', ?)
            """,
            (2_000_000_000,),
        )
        connection.execute(
            """
            INSERT INTO assisted_intake_photos(
                id, intake_id, kind, filename, media_type, created_at
            ) VALUES ('staged-photo', 'owner-intake', 'package', 'staged-photo.jpg',
                      'image/jpeg', '2026-01-01T00:00:00+00:00')
            """
        )

    response = client.get("/api/admin/backups/download", headers=admin_headers)
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    assert "items-for-sale-owner-backup-" in response.headers["content-disposition"]

    archive_path = tmp_path / "download.zip"
    archive_path.write_bytes(response.content)
    with zipfile.ZipFile(archive_path) as archive:
        assert set(archive.namelist()) == {
            "inventory.sqlite3",
            "backup-info.json",
            "uploads/item-photo.jpg",
            "intake/staged-photo.jpg",
        }
        assert archive.read("uploads/item-photo.jpg") == b"item-photo"
        assert archive.read("intake/staged-photo.jpg") == b"staged-photo"
        backup_info = json.loads(archive.read("backup-info.json"))
        assert set(backup_info["photo_directories"]) == {"uploads/", "intake/"}
        database_path = tmp_path / "restored.sqlite3"
        database_path.write_bytes(archive.read("inventory.sqlite3"))

    with sqlite3.connect(database_path) as restored:
        row = restored.execute("SELECT id, name FROM items WHERE id = ?", (item["id"],)).fetchone()
    assert row == (item["id"], item["name"])


def test_server_backup_requires_mounted_configured_directory_and_replaces_zip(
    client, admin_headers, tmp_path, monkeypatch
):
    backup_status = client.get("/api/admin/backups/status", headers=admin_headers)
    assert backup_status.status_code == 200
    assert backup_status.json()["available"] is False
    unavailable = client.post("/api/admin/backups/server", headers=admin_headers)
    assert unavailable.status_code == 503
    assert "INVENTORY_BACKUP_DIR" in unavailable.json()["detail"]

    server_usb = tmp_path / "server-usb"
    server_usb.mkdir()
    existing_backup = server_usb / "items-for-sale-owner-backup.zip"
    existing_backup.write_bytes(b"old backup")
    monkeypatch.setenv("INVENTORY_BACKUP_DIR", str(server_usb))

    available = client.get("/api/admin/backups/status", headers=admin_headers)
    assert available.json()["available"] is True
    saved = client.post("/api/admin/backups/server", headers=admin_headers)
    assert saved.status_code == 200
    assert saved.json()["filename"] == existing_backup.name

    with zipfile.ZipFile(existing_backup) as archive:
        assert "inventory.sqlite3" in archive.namelist()
        assert json.loads(archive.read("backup-info.json"))["database"] == "inventory.sqlite3"


def test_backup_endpoints_require_admin(client, admin_headers):
    assert client.get("/api/admin/backups/status").status_code == 401
    assert client.get("/api/admin/backups/download").status_code == 401
    assert client.post("/api/admin/backups/server").status_code == 401


def test_system_update_is_disabled_without_deployment_setup(client, admin_headers, monkeypatch, tmp_path):
    monkeypatch.setattr("app.main.SYSTEM_UPDATE_SUPPORTED", True)
    monkeypatch.setattr("app.main.SYSTEM_UPDATE_HELPER", tmp_path / "missing-update-helper.py")
    monkeypatch.setattr("app.main.SYSTEM_UPDATE_SUDO", tmp_path / "missing-sudo")

    status_response = client.get("/api/admin/system/update", headers=admin_headers)
    assert status_response.status_code == 200
    assert status_response.json()["enabled"] is False
    update_headers = {**admin_headers, "Origin": "http://testserver"}
    assert client.post("/api/admin/system/update", headers=update_headers).status_code == 503
    assert client.post("/api/admin/system/update").status_code == 401


def test_system_update_is_owner_only_and_starts_the_fixed_service(
    client, monkeypatch, tmp_path
):
    password = "correct horse battery staple 2026"
    helper_password = "helper password for tests"
    monkeypatch.setenv(
        "INVENTORY_USERS",
        json.dumps(
            {
                "owner": hash_password(password),
                "helper": hash_password(helper_password),
            }
        ),
    )
    helper = tmp_path / "update_server.py"
    helper.write_text("", encoding="utf-8")
    sudo = tmp_path / "sudo"
    sudo.write_text("", encoding="utf-8")
    monkeypatch.setattr("app.main.SYSTEM_UPDATE_SUPPORTED", True)
    monkeypatch.setattr("app.main.SYSTEM_UPDATE_HELPER", helper)
    monkeypatch.setattr("app.main.SYSTEM_UPDATE_SUDO", sudo)
    observed = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["kwargs"] = kwargs
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("app.main.subprocess.run", fake_run)
    owner_token = base64.b64encode(f"owner:{password}".encode()).decode()
    helper_token = base64.b64encode(f"helper:{helper_password}".encode()).decode()

    started = client.post(
        "/api/admin/system/update",
        headers={"Authorization": f"Basic {owner_token}", "Origin": "http://testserver"},
    )
    assert started.status_code == 202
    assert observed["command"] == [
        str(sudo),
        "-n",
        "/usr/bin/systemctl",
        "start",
        "--no-block",
        "items-for-sale-update.service",
    ]
    assert observed["kwargs"]["timeout"] == 10

    denied = client.post(
        "/api/admin/system/update",
        headers={"Authorization": f"Basic {helper_token}", "Origin": "http://testserver"},
    )
    assert denied.status_code == 403


def test_system_update_restores_service_permissions_before_start(monkeypatch, tmp_path):
    source = tmp_path / "source"
    (source / ".git").mkdir(parents=True)
    monkeypatch.setattr(update_server, "APP_DIR", source)
    monkeypatch.setattr(update_server, "VENV_PYTHON", source / ".venv" / "bin" / "python")
    monkeypatch.setattr(update_server, "UPDATE_HELPER", tmp_path / "helper.py")
    monkeypatch.setattr(update_server.os, "geteuid", lambda: 0, raising=False)
    monkeypatch.setattr(update_server.os, "chdir", lambda _: None)
    monkeypatch.setattr(update_server.os, "chmod", lambda *_: None)
    monkeypatch.setattr(update_server.shutil, "copyfile", lambda *_: None)
    monkeypatch.setattr(update_server, "write_status", lambda *_: None)
    monkeypatch.setattr(update_server, "create_data_backup", lambda: tmp_path / "backup.tar.gz")
    monkeypatch.setattr(update_server, "wait_for_health", lambda: None)
    monkeypatch.setattr(update_server.subprocess, "run", lambda *_, **__: SimpleNamespace(returncode=0))
    calls = []

    def fake_run(label, *args, **kwargs):
        calls.append((label, args))
        return {
            "Checking the current branch": "main",
            "Reading the installed commit": "old",
            "Reading origin/main": "new",
        }.get(label, "")

    monkeypatch.setattr(update_server, "run_command", fake_run)

    assert update_server.main() == 0
    labels = [label for label, _ in calls]
    assert labels.index("Installing application dependencies") < labels.index("Setting application ownership")
    assert labels.index("Setting application ownership") < labels.index("Setting application permissions")
    assert labels.index("Setting application permissions") < labels.index("Starting the application")
    assert dict(calls)["Setting application ownership"] == (
        "chown", "-R", "root:items-for-sale", str(source / "app"), str(source / ".venv")
    )
    assert dict(calls)["Setting application permissions"] == (
        "chmod", "-R", "g+rX,g-w,o-rwx", str(source / "app"), str(source / ".venv")
    )


def test_system_update_backup_contains_data_without_archiving_itself(monkeypatch, tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    data_dir = tmp_path / "data"
    upload_dir = data_dir / "uploads"
    intake_dir = data_dir / "intake"
    upload_dir.mkdir(parents=True)
    intake_dir.mkdir()
    (data_dir / "inventory.sqlite3").write_bytes(b"database")
    (upload_dir / "item.jpg").write_bytes(b"item-photo")
    (intake_dir / "intake.jpg").write_bytes(b"intake-photo")
    monkeypatch.setattr(update_server, "APP_DIR", source_dir)
    monkeypatch.setattr(update_server, "DATA_DIR", data_dir)
    monkeypatch.setattr(update_server, "dotenv_values", lambda _: {"INVENTORY_DATA_DIR": str(data_dir)})

    backup = update_server.create_data_backup()
    with tarfile.open(backup, "r:gz") as archive:
        member_names = archive.getnames()

    assert any(name.endswith("inventory.sqlite3") for name in member_names)
    assert any(name.endswith("uploads/item.jpg") for name in member_names)
    assert any(name.endswith("intake/intake.jpg") for name in member_names)
    assert not any("system-update-backups" in name for name in member_names)
    assert update_server.create_data_backup().is_file()


def test_system_update_backup_accepts_subdirectory_of_explicit_mount(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "inventory.sqlite3").write_bytes(b"database")
    mount_dir = tmp_path / "usb"
    backup_dir = mount_dir / "backups"
    backup_dir.mkdir(parents=True)
    monkeypatch.setattr(update_server, "APP_DIR", tmp_path / "source")
    monkeypatch.setattr(update_server, "dotenv_values", lambda _: {
        "INVENTORY_DATA_DIR": str(data_dir),
        "INVENTORY_BACKUP_DIR": str(backup_dir),
        "INVENTORY_UPDATE_BACKUP_MOUNT_DIR": str(mount_dir),
    })
    monkeypatch.setattr(update_server.os.path, "ismount", lambda path: path == mount_dir)

    backup = update_server.create_data_backup()
    assert backup.parent == backup_dir
    with tarfile.open(backup, "r:gz") as archive:
        assert any(name.endswith("inventory.sqlite3") for name in archive.getnames())


def test_system_update_backup_rejects_unmounted_or_unrelated_mount(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    mount_dir = tmp_path / "usb"
    backup_dir = mount_dir / "backups"
    backup_dir.mkdir(parents=True)
    config = {
        "INVENTORY_DATA_DIR": str(data_dir),
        "INVENTORY_BACKUP_DIR": str(backup_dir),
        "INVENTORY_UPDATE_BACKUP_MOUNT_DIR": str(mount_dir),
    }
    monkeypatch.setattr(update_server, "APP_DIR", tmp_path / "source")
    monkeypatch.setattr(update_server, "dotenv_values", lambda _: config)
    monkeypatch.setattr(update_server.os.path, "ismount", lambda _: False)

    with pytest.raises(update_server.UpdateError, match="not mounted"):
        update_server.create_data_backup()
    assert not list(backup_dir.iterdir())

    config["INVENTORY_UPDATE_BACKUP_MOUNT_DIR"] = str(tmp_path / "other-usb")
    with pytest.raises(update_server.UpdateError, match="inside the configured backup mount"):
        update_server.create_data_backup()


def test_system_update_backup_without_mount_setting_requires_backup_directory_mount(monkeypatch, tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    backup_dir = tmp_path / "usb" / "backups"
    backup_dir.mkdir(parents=True)
    monkeypatch.setattr(update_server, "APP_DIR", tmp_path / "source")
    monkeypatch.setattr(update_server, "dotenv_values", lambda _: {
        "INVENTORY_DATA_DIR": str(data_dir),
        "INVENTORY_BACKUP_DIR": str(backup_dir),
    })
    monkeypatch.setattr(update_server.os.path, "ismount", lambda path: path == backup_dir.parent)

    with pytest.raises(update_server.UpdateError, match="not mounted"):
        update_server.create_data_backup()

    monkeypatch.setattr(update_server.os.path, "ismount", lambda path: path == backup_dir)
    assert update_server.create_data_backup().parent == backup_dir


def test_system_update_backup_mount_setting_requires_backup_directory(monkeypatch, tmp_path):
    monkeypatch.setattr(update_server, "dotenv_values", lambda _: {
        "INVENTORY_UPDATE_BACKUP_MOUNT_DIR": str(tmp_path),
    })
    with pytest.raises(update_server.UpdateError, match="Set INVENTORY_BACKUP_DIR"):
        update_server.configured_paths()


def test_database_upgrade_adds_manufacturer_part_number_columns(tmp_path, monkeypatch):
    monkeypatch.setenv("INVENTORY_USERS", "")
    monkeypatch.setattr(database, "DEFAULT_OWNER", "owner")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "inventory.sqlite3")
    monkeypatch.setattr(database, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(database, "INTAKE_UPLOAD_DIR", tmp_path / "intake")
    with sqlite3.connect(database.DB_PATH) as connection:
        connection.execute("CREATE TABLE items (id TEXT PRIMARY KEY, model TEXT, barcode TEXT)")
        connection.execute(
            "CREATE TABLE assisted_intakes (id TEXT PRIMARY KEY, barcode TEXT, created_at TEXT, expires_at INTEGER)"
        )

    database.initialize_database()

    with database.connect_db() as connection:
        for table in ("items", "assisted_intakes"):
            columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()
            }
            assert "manufacturer_part_number" in columns


def test_legacy_category_uniqueness_migrates_without_breaking_item_references(tmp_path, monkeypatch):
    monkeypatch.setenv("INVENTORY_USERS", "")
    monkeypatch.setattr(database, "DEFAULT_OWNER", "owner")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "inventory.sqlite3")
    monkeypatch.setattr(database, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(database, "INTAKE_UPLOAD_DIR", tmp_path / "intake")
    with sqlite3.connect(database.DB_PATH) as connection:
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute(
            "CREATE TABLE categories (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE)"
        )
        connection.execute("INSERT INTO categories(id, name) VALUES (7, 'Lighting')")
        connection.execute(
            "CREATE TABLE items (id TEXT PRIMARY KEY, category_id INTEGER REFERENCES categories(id))"
        )
        connection.execute("INSERT INTO items(id, category_id) VALUES ('existing-item', 7)")

    database.initialize_database()

    with database.connect_db() as connection:
        connection.execute(
            "INSERT INTO categories(owner_username, name) VALUES ('seller', 'Lighting')"
        )
        assert connection.execute(
            "SELECT owner_username FROM categories WHERE id = 7"
        ).fetchone()[0] == "owner"
        assert connection.execute(
            "SELECT category_id FROM items WHERE id = 'existing-item'"
        ).fetchone()[0] == 7
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_scratch_and_dent_migration_preserves_existing_items_and_references(tmp_path, monkeypatch):
    monkeypatch.setenv("INVENTORY_USERS", "")
    monkeypatch.setattr(database, "DEFAULT_OWNER", "owner")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "inventory.sqlite3")
    monkeypatch.setattr(database, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(database, "INTAKE_UPLOAD_DIR", tmp_path / "intake")
    with sqlite3.connect(database.DB_PATH) as connection:
        connection.executescript(
            database.SCHEMA.replace(", 'scratch_and_dent'", "").replace("    label_printed_version TEXT,\n", "")
        )
        connection.execute("INSERT INTO categories(id, owner_username, name) VALUES (7, 'owner', 'Lighting')")
        connection.execute(
            """INSERT INTO items(id, owner_username, name, category_id, condition, quantity, availability,
               asking_price_cents, created_at, updated_at)
               VALUES ('existing', 'owner', 'Lamp', 7, 'open_box', 1, 'available', 500, '2026-01-01', '2026-01-01')"""
        )
        connection.execute("INSERT INTO item_labels(item_id, item_number) VALUES ('existing', 'IFS1-EXISTING')")
        connection.execute(
            """INSERT INTO item_photos(id, item_id, kind, filename, media_type, created_at)
               VALUES ('photo', 'existing', 'product', 'photo.jpg', 'image/jpeg', '2026-01-01')"""
        )
        connection.execute("CREATE INDEX test_item_name_idx ON items(name)")
        connection.execute("CREATE TRIGGER test_item_trigger AFTER UPDATE ON items BEGIN SELECT 1; END")

    database.initialize_database()
    database.initialize_database()

    with database.connect_db() as connection:
        assert connection.execute("SELECT item_number FROM item_labels WHERE item_id = 'existing'").fetchone()[0] == "IFS1-EXISTING"
        assert connection.execute("SELECT label_printed_version FROM items WHERE id = 'existing'").fetchone()[0] is None
        assert connection.execute("SELECT item_id FROM item_photos WHERE id = 'photo'").fetchone()[0] == "existing"
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []
        assert connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE name IN ('test_item_name_idx', 'test_item_trigger')"
        ).fetchone()[0] == 2
        connection.execute("UPDATE items SET condition = 'scratch_and_dent' WHERE id = 'existing'")
        assert connection.execute("SELECT condition FROM items WHERE id = 'existing'").fetchone()[0] == "scratch_and_dent"


def test_database_initialization_creates_category_sets_for_configured_workspaces(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "inventory.sqlite3")
    monkeypatch.setattr(database, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(database, "INTAKE_UPLOAD_DIR", tmp_path / "intake")
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({"owner": "hash", "seller": "hash"}))
    monkeypatch.setattr(database, "DEFAULT_OWNER", "owner")

    database.initialize_database()

    with database.connect_db() as connection:
        for username in ("owner", "seller"):
            categories = connection.execute(
                "SELECT name FROM categories WHERE owner_username = ? ORDER BY name", (username,)
            ).fetchall()
            assert [row["name"] for row in categories] == ["Home", "Lighting", "Tools"]


def test_admin_fails_closed_until_accounts_are_configured(client):
    assert client.get("/manage").status_code == 503
    assert client.get("/api/admin/items").status_code == 503


def test_owner_workspaces_are_isolated_and_agents_can_edit_granted_workspaces(
    client, admin_headers, monkeypatch
):
    seller_password = "seller password for testing 2026"
    agent_password = "agent password for testing 2026"
    monkeypatch.setenv(
        "INVENTORY_USERS",
        json.dumps(
            {
                "owner": hash_password("correct horse battery staple 2026"),
                "seller": hash_password(seller_password),
                "agent": hash_password(agent_password),
            }
        ),
    )
    monkeypatch.setenv("INVENTORY_AGENT_OWNERS", json.dumps({"agent": ["seller"]}))
    owner_headers = admin_headers
    seller_headers = {
        "Authorization": "Basic "
        + base64.b64encode(f"seller:{seller_password}".encode()).decode()
    }
    agent_headers = {
        "Authorization": "Basic "
        + base64.b64encode(f"agent:{agent_password}".encode()).decode()
    }

    owner_item = create_item(client, owner_headers, name="Owner-only item")
    for name in ("Lighting", "Tools", "Home"):
        assert client.post(
            "/api/admin/categories", headers=seller_headers, json={"name": name}
        ).status_code == 201
    seller_item = create_item(client, seller_headers, name="Seller-only item")
    assert client.post(
        "/api/admin/categories", headers=seller_headers, json={"name": "Seller custom"}
    ).status_code == 201
    owner_intake = client.post("/api/admin/intakes", headers=owner_headers, json={}).json()
    seller_intake = client.post("/api/admin/intakes", headers=seller_headers, json={}).json()
    owner_event = {
        "title": "Owner sale",
        "starts_at": "2027-01-02T10:00:00Z",
        "ends_at": "2027-01-02T14:00:00Z",
        "address": "Owner private address",
    }
    seller_event = {**owner_event, "title": "Seller sale", "address": "Seller private address"}
    assert client.post("/api/admin/events", headers=owner_headers, json=owner_event).status_code == 201
    assert client.post("/api/admin/events", headers=seller_headers, json=seller_event).status_code == 201
    image_bytes = io.BytesIO()
    Image.new("RGB", (2, 2), color="red").save(image_bytes, format="JPEG")
    uploaded_photo = client.post(
        f"/api/admin/items/{seller_item['id']}/photos",
        headers=seller_headers,
        data={"kind": "product", "is_public": "true"},
        files={"file": ("seller.jpg", image_bytes.getvalue(), "image/jpeg")},
    )
    assert uploaded_photo.status_code == 201
    seller_photo_id = uploaded_photo.json()["id"]

    assert [row["id"] for row in client.get("/api/admin/items", headers=owner_headers).json()] == [
        owner_item["id"]
    ]
    assert [row["id"] for row in client.get("/api/admin/items", headers=seller_headers).json()] == [
        seller_item["id"]
    ]
    assert client.get("/api/admin/categories", headers=owner_headers).json() == ["Home", "Lighting", "Tools"]
    assert client.get("/api/admin/categories", headers=seller_headers).json() == [
        "Home",
        "Lighting",
        "Seller custom",
        "Tools",
    ]
    assert [row["id"] for row in client.get("/api/admin/intakes", headers=owner_headers).json()] == [
        owner_intake["id"]
    ]
    assert [row["id"] for row in client.get("/api/admin/intakes", headers=seller_headers).json()] == [
        seller_intake["id"]
    ]
    assert client.get(
        f"/api/admin/intakes/{seller_intake['id']}", headers=owner_headers
    ).status_code == 404
    assert [row["title"] for row in client.get("/api/admin/events", headers=owner_headers).json()] == [
        "Owner sale"
    ]
    assert [row["title"] for row in client.get("/api/admin/events", headers=seller_headers).json()] == [
        "Seller sale"
    ]
    assert client.get(
        "/api/admin/items",
        headers={**owner_headers, "X-Inventory-Owner": "seller"},
    ).status_code == 404
    assert client.get("/api/admin/workspaces", headers=agent_headers).json() == [
        {"username": "agent"},
        {"username": "seller"},
    ]
    agent_workspace_headers = {**agent_headers, "X-Inventory-Owner": "seller"}
    assert [row["id"] for row in client.get("/api/admin/items", headers=agent_workspace_headers).json()] == [
        seller_item["id"]
    ]
    assert client.get(
        f"/api/admin/intakes/{seller_intake['id']}", headers=agent_workspace_headers
    ).status_code == 200
    updated = client.patch(
        f"/api/admin/items/{seller_item['id']}",
        headers=agent_workspace_headers,
        json={"private_notes": "Updated by the assigned agent"},
    )
    assert updated.status_code == 200
    assert updated.json()["private_notes"] == "Updated by the assigned agent"
    assert client.patch(
        f"/api/admin/items/{owner_item['id']}",
        headers=agent_workspace_headers,
        json={"private_notes": "Must not cross workspace"},
    ).status_code == 404
    assert client.get(
        f"/api/admin/photos/{seller_photo_id}?owner=seller",
        headers=owner_headers,
    ).status_code == 404
    assert client.get(
        f"/api/admin/photos/{seller_photo_id}?owner=seller",
        headers=agent_workspace_headers,
    ).status_code == 200
    assert client.get(f"/media/{seller_photo_id}?owner=owner").status_code == 404
    assert client.get(f"/media/{seller_photo_id}?owner=seller").status_code == 200

    owner_catalog = client.get("/api/public/items", params={"owner": "owner"}).json()
    seller_catalog = client.get("/api/public/items", params={"owner": "seller"}).json()
    assert [row["name"] for row in owner_catalog] == ["Owner-only item"]
    assert [row["name"] for row in seller_catalog] == ["Seller-only item"]
    assert [row["title"] for row in client.get("/api/public/events", params={"owner": "owner"}).json()] == [
        "Owner sale"
    ]
    assert [row["title"] for row in client.get("/api/public/events", params={"owner": "seller"}).json()] == [
        "Seller sale"
    ]
    assert "Owner-only item" not in client.get("/catalog/seller").text
    assert "Seller-only item" in client.get("/catalog/seller").text

    assert client.delete(f"/api/admin/items/{seller_item['id']}").status_code == 401
    assert client.delete(
        f"/api/admin/items/{seller_item['id']}", headers=owner_headers
    ).status_code == 404
    assert client.get(f"/media/{seller_photo_id}?owner=seller").status_code == 200
    assert client.delete(
        f"/api/admin/items/{seller_item['id']}", headers=agent_workspace_headers
    ).status_code == 204
    assert client.get(f"/media/{seller_photo_id}?owner=seller").status_code == 404
    assert client.get("/api/public/items", params={"owner": "seller"}).json() == []
    assert not (database.UPLOAD_DIR / f"{seller_photo_id}.jpg").exists()
    with database.connect_db() as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM item_labels WHERE item_id = ?", (seller_item["id"],)
        ).fetchone()[0] == 0
    assert client.delete(
        f"/api/admin/items/{seller_item['id']}", headers=seller_headers
    ).status_code == 404


def test_workspace_backup_excludes_other_users_inventory(client, admin_headers, monkeypatch, tmp_path):
    seller_password = "seller password for testing 2026"
    monkeypatch.setenv(
        "INVENTORY_USERS",
        json.dumps({"owner": hash_password("correct horse battery staple 2026"), "seller": hash_password(seller_password)}),
    )
    owner_item = create_item(client, admin_headers, name="Owner backup item")
    image_bytes = io.BytesIO()
    Image.new("RGB", (2, 2), color="blue").save(image_bytes, format="JPEG")
    owner_photo = client.post(
        f"/api/admin/items/{owner_item['id']}/photos",
        headers=admin_headers,
        data={"kind": "product", "is_public": "false"},
        files={"file": ("owner.jpg", image_bytes.getvalue(), "image/jpeg")},
    )
    assert owner_photo.status_code == 201
    seller_headers = {
        "Authorization": "Basic "
        + base64.b64encode(f"seller:{seller_password}".encode()).decode()
    }
    for name in ("Lighting", "Tools", "Home"):
        assert client.post(
            "/api/admin/categories", headers=seller_headers, json={"name": name}
        ).status_code == 201
    create_item(client, seller_headers, name="Seller private backup item")
    seller_item = client.get("/api/admin/items", headers=seller_headers).json()[0]
    seller_photo = client.post(
        f"/api/admin/items/{seller_item['id']}/photos",
        headers=seller_headers,
        data={"kind": "product", "is_public": "false"},
        files={"file": ("seller.jpg", image_bytes.getvalue(), "image/jpeg")},
    )
    assert seller_photo.status_code == 201

    response = client.get("/api/admin/backups/download", headers=admin_headers)
    assert response.status_code == 200
    archive_path = tmp_path / "owner-backup.zip"
    archive_path.write_bytes(response.content)
    with zipfile.ZipFile(archive_path) as archive:
        assert json.loads(archive.read("backup-info.json"))["workspace"] == "owner"
        assert "uploads/" + owner_photo.json()["id"] + ".jpg" in archive.namelist()
        assert "uploads/" + seller_photo.json()["id"] + ".jpg" not in archive.namelist()
        database_path = tmp_path / "owner-backup.sqlite3"
        database_path.write_bytes(archive.read("inventory.sqlite3"))
    with sqlite3.connect(database_path) as restored:
        names = restored.execute("SELECT name FROM items ORDER BY name").fetchall()
        assert names == [("Owner backup item",)]
        assert restored.execute("SELECT COUNT(*) FROM admin_sessions").fetchone() == (0,)
        assert restored.execute("SELECT username FROM admin_sessions").fetchall() == []
    assert owner_item["name"] == "Owner backup item"


def test_admin_page_redirects_to_login_when_accounts_are_configured(client, admin_headers):
    response = client.get("/manage")
    assert response.status_code == 200
    assert response.url.path == "/login"
    assert "Sign in to manage your inventory" in response.text


def test_login_creates_session_and_logout_clears_it(client, admin_headers):
    client.get("/api/admin/items", headers=admin_headers)
    login_page = client.get("/login")
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', login_page.text)
    assert csrf

    login_response = client.post(
        "/login",
        data={
            "username": "owner",
            "password": "correct horse battery staple 2026",
            "csrf_token": csrf.group(1),
        },
        follow_redirects=False,
    )
    assert login_response.status_code == 303
    assert login_response.headers["location"] == "/manage"
    cookie = client.cookies.get("items_admin_session")
    assert cookie
    assert client.get("/api/admin/items").status_code == 200

    logout_response = client.post(
        "/logout",
        headers={"origin": "http://testserver"},
        follow_redirects=False,
    )
    assert logout_response.status_code == 303
    assert client.cookies.get("items_admin_session") is None
    assert client.get("/api/admin/items").status_code == 401
    client.cookies.set("items_admin_session", cookie)
    assert client.get("/api/admin/items").status_code == 401


def test_login_rejects_invalid_credentials_and_bad_csrf(client, admin_headers):
    csrf = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").text)
    assert csrf
    invalid_password = client.post(
        "/login",
        data={"username": "owner", "password": "wrong password", "csrf_token": csrf.group(1)},
    )
    assert invalid_password.status_code == 401
    assert "Username or password is incorrect" in invalid_password.text

    bad_csrf = client.post(
        "/login",
        data={"username": "owner", "password": "correct horse battery staple 2026", "csrf_token": "bad-token"},
    )
    assert bad_csrf.status_code == 403


def test_intake_stages_private_photos_without_running_a_provider(client, admin_headers):
    intake_response = client.post(
        "/api/admin/intakes",
        json={"barcode": "012345678905"},
        headers=admin_headers,
    )
    assert intake_response.status_code == 201, intake_response.text
    intake = intake_response.json()
    assert intake["barcode"] == "012345678905"
    assert len(intake["photos"]) == 0
    assert client.get(f"/api/admin/intakes/{intake['id']}").status_code == 401

    image_bytes = io.BytesIO()
    Image.new("RGB", (4, 4), color="red").save(image_bytes, format="PNG")
    photo_response = client.post(
        f"/api/admin/intakes/{intake['id']}/photos",
        headers=admin_headers,
        data={"kind": "barcode"},
        files={"file": ("barcode.png", image_bytes.getvalue(), "image/png")},
    )
    assert photo_response.status_code == 201, photo_response.text
    photo = photo_response.json()
    assert photo["url"].startswith("/api/admin/intakes/")
    assert client.get(photo["url"]).status_code == 401
    assert client.get(photo["url"], headers=admin_headers).content == image_bytes.getvalue()


def orange_sticker_photo(rotation=0):
    image = Image.new("RGB", (800, 600), (190, 150, 90))
    draw = ImageDraw.Draw(image)
    draw.rectangle((200, 150, 600, 410), fill=(255, 130, 20))
    draw.rectangle((225, 316, 280, 330), fill=(30, 20, 10))
    image = image.rotate(rotation, expand=True)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_orange_sticker_crop_handles_rotations_without_ocr(monkeypatch, rotation):
    monkeypatch.setattr(orange_sticker, "_tesseract_path", lambda: None)
    result = orange_sticker.scan_orange_sticker(orange_sticker_photo(rotation))
    assert "unavailable" in result["warning"]
    assert len(result["results"]) == 2
    assert all(not crop["number"] for crop in result["results"])
    crops = [
        Image.open(io.BytesIO(base64.b64decode(crop["crop"]))).convert("L")
        for crop in result["results"]
    ]
    assert any(min(crop.getextrema()) < 50 for crop in crops)


@pytest.mark.parametrize("color", [(180, 50, 5), (105, 35, 3), (200, 170, 0), (165, 80, 35)])
def test_sticker_detects_dim_or_yellow_labels_and_keeps_last_digit(monkeypatch, color):
    image = Image.new("RGB", (800, 600), (245, 165, 80))
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 480, 799, 590), fill=(220, 95, 0))
    draw.rectangle((200, 150, 600, 410), fill=color)
    draw.rectangle((317, 317, 326, 330), fill=(0, 0, 0))
    bounds = orange_sticker._sticker_bounds(image)
    assert all(abs(actual - expected) <= 6 for actual, expected in zip(bounds, (200, 150, 601, 411)))
    output = io.BytesIO()
    image.save(output, format="PNG")
    monkeypatch.setattr(orange_sticker, "_tesseract_path", lambda: None)
    result = orange_sticker.scan_orange_sticker(output.getvalue())
    crop = Image.open(io.BytesIO(base64.b64decode(result["results"][0]["crop"]))).convert("L")
    right_side = crop.crop((int(crop.width * 0.7), 0, crop.width, crop.height))
    assert right_side.getextrema()[0] == 0


def test_orange_sticker_ocr_and_missing_sticker(monkeypatch):
    import pytesseract

    monkeypatch.setattr(orange_sticker, "_tesseract_path", lambda: "test-tesseract")
    monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "test-tesseract")
    readings = iter(["1001653734-\n", "1001653734", "", ""])
    monkeypatch.setattr(pytesseract, "image_to_string", lambda *args, **kwargs: next(readings))
    result = orange_sticker.scan_orange_sticker(orange_sticker_photo())
    assert result["warning"] == ""
    assert [crop["number"] for crop in result["results"]] == ["1001653734", ""]
    assert all(not crop["alternatives"] for crop in result["results"])
    image = io.BytesIO()
    Image.new("RGB", (800, 600), "white").save(image, format="PNG")
    with pytest.raises(ProviderError, match="No orange sticker"):
        orange_sticker.scan_orange_sticker(image.getvalue())
    image = io.BytesIO()
    Image.new("RGB", (800, 600), (165, 95, 30)).save(image, format="PNG")
    with pytest.raises(ProviderError, match="No orange sticker"):
        orange_sticker.scan_orange_sticker(image.getvalue())
    def failed_ocr(*args, **kwargs):
        raise RuntimeError("timeout")

    monkeypatch.setattr(pytesseract, "image_to_string", failed_ocr)
    with pytest.raises(ProviderError, match="timed out or failed"):
        orange_sticker.scan_orange_sticker(orange_sticker_photo())


def test_orange_sticker_disagreeing_ocr_requires_review(monkeypatch):
    import pytesseract

    monkeypatch.setattr(orange_sticker, "_tesseract_path", lambda: "test-tesseract")
    monkeypatch.setattr(pytesseract.pytesseract, "tesseract_cmd", "test-tesseract")
    readings = iter(["1014884161-", "101488416", "", ""])
    monkeypatch.setattr(pytesseract, "image_to_string", lambda *args, **kwargs: next(readings))
    result = orange_sticker.scan_orange_sticker(orange_sticker_photo())
    assert result["results"][0]["number"] == ""
    assert result["results"][0]["alternatives"] == ["1014884161", "101488416"]


def test_orange_sticker_intake_is_private_and_number_is_saved_only_on_confirmation(client, admin_headers, monkeypatch):
    monkeypatch.setattr(orange_sticker, "_tesseract_path", lambda: None)
    intake = client.post("/api/admin/intakes", json={}, headers=admin_headers).json()
    photo = client.post(
        f"/api/admin/intakes/{intake['id']}/photos",
        headers=admin_headers,
        data={"kind": "package"},
        files={"file": ("sticker.png", orange_sticker_photo(), "image/png")},
    ).json()
    url = f"/api/admin/intakes/{intake['id']}/photos/{photo['id']}/orange-sticker"
    assert client.post(url).status_code == 401
    response = client.post(url, headers=admin_headers)
    assert response.status_code == 200, response.text
    assert "unavailable" in response.json()["warning"]
    assert client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers).json()["home_depot_product_number"] == ""
    saved = client.patch(
        f"/api/admin/intakes/{intake['id']}",
        json={"home_depot_product_number": "1001653734", "lowes_product_number": "2887500"},
        headers=admin_headers,
    )
    assert saved.json()["home_depot_product_number"] == "1001653734"
    assert client.post(
        f"/api/admin/intakes/{intake['id']}/photos/not-a-photo/orange-sticker", headers=admin_headers
    ).status_code == 404
    client.post("/api/admin/categories", headers=admin_headers, json={"name": "Tools"})
    draft = client.post(
        f"/api/admin/intakes/{intake['id']}/create-draft",
        headers=admin_headers,
        json={
            "item": {"name": "Reviewed sticker", "category": "Tools", "condition": "open_box", "asking_price": 5},
            "selected_product_links": [{
                "store": "lowes",
                "identifier": "2887500",
                "product_url": "https://www.lowes.com/pd/example/2887500",
            }],
        },
    )
    assert draft.status_code == 201, draft.text
    assert draft.json()["is_published"] is False
    assert any(link["product_number"] == "1001653734" for link in draft.json()["product_links"])
    assert any(link["product_number"] == "2887500" for link in draft.json()["product_links"])
    assert any(link["product_url"] == "https://www.lowes.com/pd/example/2887500" for link in draft.json()["product_links"])
    assert not any(item["name"] == "Reviewed sticker" for item in client.get("/api/public/items").json())


def test_intake_manual_identifiers_and_sequential_live_provider_runs(client, admin_headers, monkeypatch):
    intake_response = client.post(
        "/api/admin/intakes",
        json={"manufacturer_part_number": "MFR-123"},
        headers=admin_headers,
    )
    assert intake_response.status_code == 201, intake_response.text
    intake = intake_response.json()
    assert intake["manufacturer_part_number"] == "MFR-123"
    assert intake["barcode"] == ""

    corrected = client.patch(
        f"/api/admin/intakes/{intake['id']}",
        json={"barcode": "012345678905", "manufacturer_part_number": "MFR-456"},
        headers=admin_headers,
    )
    assert corrected.status_code == 200, corrected.text
    assert corrected.json()["barcode"] == "012345678905"
    assert corrected.json()["manufacturer_part_number"] == "MFR-456"

    barcode_only_update = client.patch(
        f"/api/admin/intakes/{intake['id']}",
        json={"barcode": "012345678905"},
        headers=admin_headers,
    )
    assert barcode_only_update.json()["manufacturer_part_number"] == "MFR-456"

    provider_calls = []

    def fake_run_provider(method, *, barcode, manufacturer_part_number, photos):
        provider_calls.append((method, barcode, manufacturer_part_number, photos))
        if method == "upcitemdb":
            return [{
                "source_name": "UPCitemdb",
                "source_type": "upcitemdb",
                "fields": {
                    "barcode": barcode,
                    "manufacturer_part_number": manufacturer_part_number,
                    "name": "Catalog product",
                },
                "price_evidence": [],
            }]
        return [{
            "source_name": "eBay Browse API (active listings)",
            "source_type": "ebay_active",
            "fields": {"name": "Active listing product"},
            "price_evidence": [],
        }]

    monkeypatch.setattr("app.main.run_provider", fake_run_provider)
    catalog = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        json={"method": "upcitemdb"},
        headers=admin_headers,
    )
    assert catalog.status_code == 200, catalog.text
    catalog_candidate = catalog.json()["candidates"][0]
    assert catalog_candidate["fields"]["barcode"] == "012345678905"
    assert catalog_candidate["fields"]["manufacturer_part_number"] == "MFR-456"

    ebay = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        json={"method": "ebay_active"},
        headers=admin_headers,
    )
    assert ebay.status_code == 200, ebay.text
    candidates = ebay.json()["candidates"]
    assert {candidate["source_type"] for candidate in candidates} == {
        "upcitemdb",
        "ebay_active",
    }
    assert all(candidate["is_fixture"] is False for candidate in candidates)
    assert provider_calls == [
        ("upcitemdb", "012345678905", "MFR-456", []),
        ("ebay_active", "012345678905", "MFR-456", []),
    ]

    response = client.post(
        f"/api/admin/intakes/{intake['id']}/create-draft",
        headers=admin_headers,
        json={
            "item": {
                "name": "Manual identifier test",
                "manufacturer_part_number": "MFR-456",
                "barcode": "012345678905",
                "category": "Lighting",
                "condition": "open_box",
                "asking_price": 12.50,
            },
            "selected_field_sources": {"manufacturer_part_number": catalog_candidate["id"]},
            "selected_evidence_ids": [],
        },
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["manufacturer_part_number"] == "MFR-456"
    public = client.get("/api/public/items").json()
    assert all("manufacturer_part_number" not in item for item in public)


def test_confirmed_retailer_product_links_are_saved_privately(client, admin_headers):
    intake = client.post(
        "/api/admin/intakes",
        json={"barcode": "012345678905"},
        headers=admin_headers,
    ).json()
    response = client.post(
        f"/api/admin/intakes/{intake['id']}/create-draft",
        headers=admin_headers,
        json={
            "item": {
                "name": "Owner-confirmed bulb",
                "category": "Lighting",
                "condition": "new_sealed",
                "asking_price": 10,
            },
            "selected_product_links": [
                {
                    "store": "home_depot",
                    "identifier": "012345678905",
                    "product_url": "https://www.homedepot.com/p/example/12345",
                },
                {
                    "store": "ebay",
                    "identifier": "012345678905",
                    "product_url": "https://www.ebay.com/itm/123456789",
                },
                {
                    "store": "lowes",
                    "identifier": "012345678905",
                    "product_url": "https://www.lowes.com/pd/example/12345",
                },
            ],
        },
    )
    assert response.status_code == 201, response.text
    links = response.json()["product_links"]
    assert {link["store"] for link in links} == {"home_depot", "ebay", "lowes"}
    assert all(link["identifier"] == "012345678905" for link in links)

    admin_items = client.get("/api/admin/items", headers=admin_headers)
    assert admin_items.status_code == 200
    assert admin_items.json()[0]["product_links"] == links

    public_items = client.get("/api/public/items")
    assert public_items.status_code == 200
    assert all("product_links" not in item for item in public_items.json())


def test_intake_stores_retailer_product_numbers(client, admin_headers):
    created = client.post(
        "/api/admin/intakes",
        json={"lowes_product_number": "2887500", "home_depot_product_number": "100123456"},
        headers=admin_headers,
    )
    assert created.status_code == 201, created.text
    intake = created.json()
    assert intake["lowes_product_number"] == "2887500"
    assert intake["home_depot_product_number"] == "100123456"

    updated = client.patch(
        f"/api/admin/intakes/{intake['id']}",
        json={"lowes_product_number": "999"},
        headers=admin_headers,
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["lowes_product_number"] == "999"
    assert updated.json()["home_depot_product_number"] == "100123456"

    draft = client.post(
        f"/api/admin/intakes/{intake['id']}/create-draft",
        headers=admin_headers,
        json={"item": {"name": "Retailer numbers", "category": "Tools", "condition": "open_box", "asking_price": 5}},
    )
    assert draft.status_code == 201, draft.text
    references = draft.json()["product_links"]
    assert {(link["store"], link["product_number"], link["product_url"]) for link in references} == {
        ("lowes", "999", ""), ("home_depot", "100123456", ""),
    }
    assert client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers).status_code == 404
    assert client.get("/api/admin/items", headers=admin_headers).json()[0]["product_links"] == references


def test_store_references_edit_round_trip_and_privacy(client, admin_headers):
    item = create_item(client, admin_headers)
    other_item = create_item(client, admin_headers, name="Other")
    first = client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"product_links": [
            {"store": "lowes", "product_number": "2887500", "product_url": "https://www.lowes.com/pd/item/123"},
            {"store": "New store", "product_number": "X-42"},
            {"store": "amazon", "product_url": "https://www.amazon.com/dp/example"},
        ]},
    )
    assert first.status_code == 200, first.text
    refs = first.json()["product_links"]
    lowes = next(row for row in refs if row["store"] == "lowes")
    amazon = next(row for row in refs if row["store"] == "amazon")
    changed = client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"product_links": [
            {"id": lowes["id"], "store": "lowes", "product_number": "corrected",
             "identifier": "search term", "product_url": "https://www.lowes.com/pd/corrected/456"},
            {"id": amazon["id"], "store": "amazon", "product_url": "https://www.amazon.com/dp/example"},
        ]},
    )
    assert changed.status_code == 200, changed.text
    changed_refs = changed.json()["product_links"]
    assert len(changed_refs) == 2
    updated = next(row for row in changed_refs if row["id"] == lowes["id"])
    assert updated["product_number"] == "corrected"
    assert updated["identifier"] == "search term"
    assert updated["created_at"] == lowes["created_at"]
    assert updated["product_url"].endswith("/corrected/456")
    listed = next(row for row in client.get("/api/admin/items", headers=admin_headers).json() if row["id"] == item["id"])
    assert listed["product_links"] == changed_refs
    assert all("product_links" not in row for row in client.get("/api/public/items").json())

    wrong_item = client.patch(
        f"/api/admin/items/{other_item['id']}", headers=admin_headers,
        json={"product_links": [{"id": lowes["id"], "store": "lowes", "product_number": "stolen"}]},
    )
    assert wrong_item.status_code == 422
    unrelated = client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"name": "Renamed"})
    assert unrelated.json()["product_links"] == changed_refs
    assert client.patch(f"/api/admin/items/{item['id']}", json={"product_links": []}).status_code == 401
    cleared = client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"product_links": []})
    assert cleared.status_code == 200
    assert cleared.json()["product_links"] == []


@pytest.mark.parametrize("reference", [
    {"store": "lowes", "product_url": "https://www.lowes.com/search?q=123"},
    {"store": "lowes", "product_url": "https://lowes.com.evil.example/p/123"},
    {"store": "Other", "product_url": "javascript:alert(1)"},
    {"store": "Other", "product_url": "https://user:pass@example.com/item"},
    {"store": "Other"},
])
def test_invalid_store_reference_is_rejected_without_changing_item(client, admin_headers, reference):
    item = create_item(client, admin_headers)
    response = client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"name": "Should not save", "product_links": [reference]},
    )
    assert response.status_code == 422
    listed = client.get("/api/admin/items", headers=admin_headers).json()[0]
    assert listed["name"] == item["name"]
    assert listed["product_links"] == []


def test_store_reference_database_upgrade_preserves_existing_links(client, admin_headers):
    item = create_item(client, admin_headers)
    with database.connect_db() as connection:
        connection.execute("DROP TABLE item_product_links")
        connection.execute("""
            CREATE TABLE item_product_links (
                id TEXT PRIMARY KEY, item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
                store TEXT NOT NULL CHECK (store IN ('home_depot', 'lowes', 'ebay')),
                identifier TEXT NOT NULL, product_url TEXT NOT NULL, created_at TEXT NOT NULL
            )
        """)
        connection.execute(
            "INSERT INTO item_product_links VALUES (?, ?, ?, ?, ?, ?)",
            ("legacy", item["id"], "lowes", "barcode", "https://www.lowes.com/pd/item/1", "2026-01-01"),
        )
    database.initialize_database()
    database.initialize_database()
    links = client.get("/api/admin/items", headers=admin_headers).json()[0]["product_links"]
    assert links == [{
        "id": "legacy", "store": "lowes", "identifier": "barcode",
        "product_url": "https://www.lowes.com/pd/item/1", "product_number": "", "created_at": "2026-01-01",
    }]
    response = client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"product_links": [
            {"id": "legacy", "store": "lowes", "identifier": "barcode",
             "product_url": "https://www.lowes.com/pd/item/1", "product_number": "123"},
            {"store": "Other store", "product_number": "456"},
        ]},
    )
    assert response.status_code == 200, response.text
    with database.connect_db() as connection:
        assert connection.execute("PRAGMA foreign_key_check").fetchall() == []


def test_price_evidence_source_url_can_be_corrected_privately(client, admin_headers):
    item = create_item(client, admin_headers)
    other_item = create_item(client, admin_headers, name="Other")
    with database.connect_db() as connection:
        connection.execute(
            """
            INSERT INTO item_price_evidence(
                id, item_id, evidence_type, title, source_name, product_url,
                amount_cents, currency, retrieved_at
            ) VALUES ('evidence-1', ?, 'active_listing', 'Listing', 'Shop', ?, 1250, 'USD', '2026-01-01')
            """,
            (item["id"], "https://example.com/old"),
        )
    invalid = client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"product_links": [{"store": "Other", "product_number": "123"}],
              "evidence_urls": [{"id": "missing", "product_url": "https://example.com/new"}]},
    )
    assert invalid.status_code == 422
    own = next(row for row in client.get("/api/admin/items", headers=admin_headers).json() if row["id"] == item["id"])
    assert own["product_links"] == []
    assert own["price_evidence"][0]["product_url"] == "https://example.com/old"
    assert client.patch(
        f"/api/admin/items/{other_item['id']}", headers=admin_headers,
        json={"evidence_urls": [{"id": "evidence-1", "product_url": "https://example.com/new"}]},
    ).status_code == 422
    assert client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"evidence_urls": [{"id": "evidence-1", "product_url": "javascript:alert(1)"}]},
    ).status_code == 422
    updated = client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers,
        json={"evidence_urls": [{"id": "evidence-1", "product_url": "https://example.com/new"}]},
    )
    assert updated.status_code == 200
    own = next(row for row in client.get("/api/admin/items", headers=admin_headers).json() if row["id"] == item["id"])
    evidence = own["price_evidence"][0]
    assert evidence["product_url"] == "https://example.com/new"
    assert evidence["amount"] == 12.5
    assert evidence["retrieved_at"] == "2026-01-01"
    assert all("price_evidence" not in row for row in client.get("/api/public/items").json())


@pytest.mark.parametrize(
    ("store", "product_url"),
    [
        ("home_depot", "javascript:alert(1)"),
        ("home_depot", "https://homedepot.com.evil.example/p/fake"),
        ("home_depot", "https://www.homedepot.com/s/012345678905"),
        ("lowes", "https://www.lowes.com/search?searchTerm=012345678905"),
        ("ebay", "https://www.ebay.com/sch/i.html?_nkw=012345678905"),
    ],
)
def test_retailer_product_link_rejects_search_or_untrusted_urls(client, admin_headers, store, product_url):
    intake = client.post("/api/admin/intakes", json={}, headers=admin_headers).json()
    response = client.post(
        f"/api/admin/intakes/{intake['id']}/create-draft",
        headers=admin_headers,
        json={
            "item": {
                "name": "Invalid link test",
                "category": "Lighting",
                "condition": "open_box",
                "asking_price": 1,
            },
            "selected_product_links": [
                {"store": store, "identifier": "12345", "product_url": product_url},
            ],
        },
    )
    assert response.status_code == 422


def test_provider_registry_reports_configuration_without_secrets(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "private-test-key")
    monkeypatch.setenv("OPENAI_API_KEY", "")
    monkeypatch.setenv("GROQ_API_KEY", "private-test-key")
    monkeypatch.setenv("UPCDATABASE_API_KEY", "")
    monkeypatch.setenv("EBAY_CLIENT_ID", "")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "")
    providers = provider_statuses()
    provider_map = {provider["id"]: provider for provider in providers}
    assert provider_map["vision_gemini"]["configured"] is True
    assert provider_map["vision_openai"]["configured"] is False
    assert provider_map["vision_groqcloud"]["configured"] is True
    assert provider_map["upcitemdb"]["configured"] is True
    assert provider_map["upcdatabase"]["configured"] is False
    assert provider_map["ebay_active"]["configured"] is False
    assert "private-test-key" not in json.dumps(providers)


def test_groqcloud_intake_route_accepts_photos_and_limits_each_run(client, admin_headers, monkeypatch):
    intake = client.post("/api/admin/intakes", json={}, headers=admin_headers).json()
    image_bytes = io.BytesIO()
    Image.new("RGB", (8, 8), color="purple").save(image_bytes, format="PNG")
    photo_response = client.post(
        f"/api/admin/intakes/{intake['id']}/photos",
        headers=admin_headers,
        data={"kind": "product"},
        files={"file": ("product.png", image_bytes.getvalue(), "image/png")},
    )
    assert photo_response.status_code == 201
    photo_id = photo_response.json()["id"]
    observed: dict[str, Any] = {}

    def fake_provider(method, *, barcode, manufacturer_part_number, photos):
        observed.update({"method": method, "photos": photos})
        return [{
            "source_name": "GroqCloud vision",
            "source_type": method,
            "fields": {"name": "Unverified GroqCloud suggestion"},
            "price_evidence": [],
        }]

    monkeypatch.setattr("app.main.run_provider", fake_provider)
    response = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        headers=admin_headers,
        json={"method": "vision_groqcloud", "photo_ids": [photo_id]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["candidates"][0]["source_type"] == "vision_groqcloud"
    assert observed["method"] == "vision_groqcloud"
    assert observed["photos"][0][1] == image_bytes.getvalue()

    too_many_photos = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        headers=admin_headers,
        json={
            "method": "vision_groqcloud",
            "photo_ids": [photo_id, str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())],
        },
    )
    assert too_many_photos.status_code == 422
    assert "no more than 3 photos" in too_many_photos.json()["detail"]


def test_unconfigured_live_provider_is_attempted_and_reports_setup_error(client, admin_headers, monkeypatch):
    monkeypatch.delenv("UPCDATABASE_API_KEY", raising=False)
    status_response = client.get("/api/admin/intake-providers", headers=admin_headers)
    assert status_response.status_code == 200
    available = {provider["id"]: provider["configured"] for provider in status_response.json()}
    assert available["upcdatabase"] is False

    intake = client.post(
        "/api/admin/intakes",
        json={"barcode": "012345678905"},
        headers=admin_headers,
    ).json()
    response = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        headers=admin_headers,
        json={"method": "upcdatabase"},
    )
    assert response.status_code == 502
    assert "UPCDATABASE_API_KEY" in response.json()["detail"]
    assert client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers).status_code == 200


def test_upcitemdb_normalizer_produces_sourced_fields_and_typed_evidence():
    candidates = _normalize_upcitemdb(
        {
            "code": "OK",
            "items": [
                {
                    "upc": "012345678905",
                    "title": "Synthetic product title",
                    "brand": "Sample Brand",
                    "model": "S-100",
                    "mpn": "S-100-B",
                    "category": "Tools",
                    "offers": [
                        {
                            "title": "Retail listing",
                            "domain": "shop.example",
                            "price": "45.50",
                            "currency": "USD",
                            "link": "https://shop.example/item",
                        },
                    ],
                },
            ],
        },
        "012345678905",
    )
    assert candidates[0]["fields"]["manufacturer_part_number"] == "S-100-B"
    assert candidates[0]["price_evidence"][0]["evidence_type"] == "retail_reference"
    assert candidates[0]["price_evidence"][0]["amount"] == "45.50"
    assert candidates[0]["price_evidence"][0]["product_url"] == "https://shop.example/item"
    with pytest.raises(ProviderError, match="no product"):
        _normalize_upcitemdb({"code": "OK", "items": []}, "012345678905")


def test_upcdatabase_adapter_uses_authorization_header_and_maps_mpn(monkeypatch):
    monkeypatch.setenv("UPCDATABASE_API_KEY", "private-test-token")
    captured: dict[str, Any] = {}

    def fake_request(url, *, method="GET", headers=None, body=None):
        captured.update({"url": url, "headers": headers})
        return {
            "success": True,
            "barcode": "012345678905",
            "title": "Sample catalog item",
            "brand": "Example",
            "mpn": "MFR-5",
            "category": "Home",
        }, {}

    monkeypatch.setattr(providers, "_request_json", fake_request)
    results = run_provider(
        "upcdatabase",
        barcode="012345678905",
        manufacturer_part_number="MFR-5",
        photos=[],
    )
    assert captured["url"].endswith("/product/012345678905")
    assert captured["headers"] == {"Authorization": "private-test-token"}
    assert results[0]["fields"]["manufacturer_part_number"] == "MFR-5"
    assert results[0]["fields"]["name"] == "Sample catalog item"


def test_gemini_adapter_sends_only_requested_photos_and_parses_json(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "private-test-key")
    image_bytes = io.BytesIO()
    Image.new("RGB", (12, 8), color="green").save(image_bytes, format="PNG")
    captured: dict[str, Any] = {}

    def fake_request(url, *, method="GET", headers=None, body=None):
        captured.update({"url": url, "headers": headers, "body": body})
        return {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps(
                                    {
                                        "name": "Unverified garden tool",
                                        "brand": "Sample Brand",
                                        "model": "",
                                        "manufacturer_part_number": "",
                                        "barcode": "",
                                        "category": "Tools",
                                        "description": "",
                                        "match_notes": "Check label before accepting.",
                                    }
                                )
                            },
                        ],
                    },
                },
            ],
        }, {}

    monkeypatch.setattr(providers, "_request_json", fake_request)
    results = run_provider(
        "vision_gemini",
        barcode="",
        manufacturer_part_number="",
        photos=[("product", image_bytes.getvalue(), "image/png")],
    )
    assert captured["url"].endswith("/models/gemini-2.5-flash:generateContent")
    assert captured["headers"] == {"X-Goog-Api-Key": "private-test-key"}
    body = captured["body"]
    parts = body["contents"][0]["parts"]
    assert len(parts) == 2
    assert "inlineData" in parts[0]
    assert results[0]["fields"]["name"] == "Unverified garden tool"
    assert results[0]["match_notes"] == "Check label before accepting."


def test_groqcloud_adapter_sends_selected_photos_and_parses_json(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "private-test-key")
    monkeypatch.setenv("GROQ_VISION_MODEL", "test/vision-model")
    import groq

    image_bytes = io.BytesIO()
    Image.new("RGB", (12, 8), color="blue").save(image_bytes, format="PNG")
    captured: dict[str, Any] = {}

    class FakeGroq:
        def __init__(self, **kwargs):
            captured["client_options"] = kwargs
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return None

        def create(self, **kwargs):
            captured["request"] = kwargs
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(
                            content=json.dumps(
                                {
                                    "name": "Unverified GroqCloud product",
                                    "brand": "",
                                    "model": "",
                                    "manufacturer_part_number": "",
                                    "barcode": "",
                                    "category": "Tools",
                                    "description": "",
                                    "match_notes": "Verify the label.",
                                }
                            )
                        )
                    )
                ]
            )

    monkeypatch.setattr(groq, "Groq", FakeGroq)
    results = run_provider(
        "vision_groqcloud",
        barcode="",
        manufacturer_part_number="",
        photos=[("product", image_bytes.getvalue(), "image/png")],
    )

    assert captured["client_options"] == {
        "api_key": "private-test-key",
        "timeout": providers._API_TIMEOUT_SECONDS,
        "max_retries": 0,
    }
    body = captured["request"]
    assert body["model"] == "test/vision-model"
    assert body["response_format"] == {"type": "json_object"}
    content = body["messages"][0]["content"]
    assert content[0]["type"] == "text"
    assert content[1]["type"] == "image_url"
    assert content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,")
    assert results[0]["source_name"] == "GroqCloud vision"
    assert results[0]["source_type"] == "vision_groqcloud"
    assert results[0]["fields"]["name"] == "Unverified GroqCloud product"
    assert results[0]["match_notes"] == "Verify the label."


def test_groqcloud_rejects_more_than_three_photos(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "private-test-key")
    photos = [("product", b"invalid-is-not-prepared", "image/png")] * 4

    with pytest.raises(ProviderError, match="no more than 3 photos"):
        run_provider(
            "vision_groqcloud",
            barcode="",
            manufacturer_part_number="",
            photos=photos,
        )


def test_provider_http_error_logs_structured_details_without_secrets(monkeypatch, caplog):
    secret = "gsk_test_sensitive_value"
    monkeypatch.setenv("GROQ_API_KEY", secret)
    error_payload = {
        "error": {
            "message": f"The model qwen/test-model is blocked at the project level. {secret}",
            "type": "permissions_error",
            "code": "model_permission_blocked_project",
        }
    }
    error = providers.urllib.error.HTTPError(
        "https://api.groq.com/openai/v1/chat/completions",
        403,
        "Forbidden",
        {},
        io.BytesIO(json.dumps(error_payload).encode("utf-8")),
    )

    def raise_http_error(*args, **kwargs):
        raise error

    monkeypatch.setattr(providers.urllib.request, "urlopen", raise_http_error)

    with caplog.at_level("WARNING", logger="app.providers"):
        with pytest.raises(ProviderError, match="Provider access is forbidden"):
            providers._request_json("https://api.groq.com/openai/v1/chat/completions")

    assert "model_permission_blocked_project" in caplog.text
    assert "qwen/test-model" in caplog.text
    assert secret not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_groqcloud_sdk_error_logs_provider_details_without_secrets(monkeypatch, caplog):
    import groq
    import httpx

    secret = "gsk_test_sdk_sensitive_value"
    monkeypatch.setenv("GROQ_API_KEY", secret)
    error_payload = {
        "error": {
            "message": f"The model qwen/test-model is blocked at the project level. {secret}",
            "type": "permissions_error",
            "code": "model_permission_blocked_project",
        }
    }
    request = httpx.Request("POST", "https://api.groq.com/openai/v1/chat/completions")
    response = httpx.Response(403, request=request, headers=httpx.Headers(), json=error_payload)
    sdk_error = groq.APIStatusError("403 Forbidden", response=response, body=error_payload)

    class FailingGroq:
        def __init__(self, **kwargs):
            self.chat = SimpleNamespace(completions=SimpleNamespace(create=self.create))

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return None

        def create(self, **kwargs):
            raise sdk_error

    monkeypatch.setattr(groq, "Groq", FailingGroq)
    image_bytes = io.BytesIO()
    Image.new("RGB", (8, 8), color="red").save(image_bytes, format="PNG")

    with caplog.at_level("WARNING", logger="app.providers"):
        with pytest.raises(ProviderError, match="Provider access is forbidden"):
            run_provider(
                "vision_groqcloud",
                barcode="",
                manufacturer_part_number="",
                photos=[("product", image_bytes.getvalue(), "image/png")],
            )

    assert "model_permission_blocked_project" in caplog.text
    assert "qwen/test-model" in caplog.text
    assert secret not in caplog.text
    assert "[REDACTED]" in caplog.text


def test_provider_error_log_detail_keeps_non_json_cloudflare_reason():
    detail = providers._provider_error_log_detail(
        "<html><body>Cloudflare Error 1010: Browser signature rejected</body></html>"
    )

    assert "Cloudflare Error 1010" in detail
    assert "Browser signature rejected" in detail


def test_upcitemdb_adapter_uses_trial_and_preserves_provider_attribution(monkeypatch):
    monkeypatch.delenv("UPCITEMDB_USER_KEY", raising=False)
    captured: dict[str, object] = {}

    def fake_request(url, *, method="GET", headers=None, body=None):
        captured.update({"url": url, "headers": headers})
        return {
            "code": "OK",
            "items": [{"title": "Sample product", "upc": "012345678905", "brand": "Example"}],
        }, {}

    monkeypatch.setattr(providers, "_request_json", fake_request)
    result = run_provider(
        "upcitemdb",
        barcode="012345678905",
        manufacturer_part_number="MPN-1",
        photos=[],
    )
    assert "/prod/trial/lookup?upc=012345678905" in captured["url"]
    assert captured["headers"] == {}
    assert result[0]["source_name"] == "UPCitemdb"
    assert result[0]["fields"]["name"] == "Sample product"


def test_ebay_active_adapter_uses_oauth_and_marks_evidence_as_active(monkeypatch):
    monkeypatch.setenv("EBAY_CLIENT_ID", "test-client")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "test-secret")
    monkeypatch.setattr(providers, "_ebay_token", None)
    observed: dict[str, object] = {}

    class FakeResponse:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc_value, traceback):
            return False

        def read(self, limit):
            return json.dumps({"access_token": "mock-access-token", "expires_in": 3600}).encode()

    def fake_urlopen(request, timeout):
        observed["token_url"] = request.full_url
        observed["token_headers"] = request.headers
        observed["token_body"] = request.data
        return FakeResponse()

    def fake_request(url, *, method="GET", headers=None, body=None):
        observed.update({"search_url": url, "search_headers": headers})
        return {
            "itemSummaries": [
                {
                    "title": "Active listing sample",
                    "itemWebUrl": "https://www.ebay.com/itm/123",
                    "price": {"value": "25.95", "currency": "USD"},
                },
            ],
        }, {}

    monkeypatch.setattr(providers.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(providers, "_request_json", fake_request)
    results = run_provider(
        "ebay_active",
        barcode="012345678905",
        manufacturer_part_number="MFR-1",
        photos=[],
    )
    assert observed["token_url"].endswith("/identity/v1/oauth2/token")
    assert "gtin=012345678905" in observed["search_url"]
    assert observed["search_headers"]["Authorization"] == "Bearer mock-access-token"
    assert results[0]["price_evidence"][0]["evidence_type"] == "active_listing"
    assert results[0]["price_evidence"][0]["amount"] == "25.95"


def test_live_vision_run_uses_only_selected_photo_and_retains_intake(
    client, admin_headers, monkeypatch
):
    intake = client.post(
        "/api/admin/intakes",
        json={"manufacturer_part_number": "MFR-456"},
        headers=admin_headers,
    ).json()
    photo_ids = []
    for color in ("red", "blue"):
        image_bytes = io.BytesIO()
        Image.new("RGB", (4, 4), color=color).save(image_bytes, format="PNG")
        response = client.post(
            f"/api/admin/intakes/{intake['id']}/photos",
            headers=admin_headers,
            data={"kind": "product"},
            files={"file": (f"{color}.png", image_bytes.getvalue(), "image/png")},
        )
        assert response.status_code == 201
        photo_ids.append(response.json()["id"])

    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    observed: dict[str, object] = {}

    def fake_provider(method, *, barcode, manufacturer_part_number, photos):
        observed["method"] = method
        observed["mpn"] = manufacturer_part_number
        observed["photos"] = photos
        return [{
            "source_name": "Mocked Gemini",
            "source_type": method,
            "fields": {"name": "Unverified suggestion"},
            "price_evidence": [],
            "match_notes": "Mock response",
        }]

    monkeypatch.setattr("app.main.run_provider", fake_provider)
    response = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        headers=admin_headers,
        json={"method": "vision_gemini", "photo_ids": [photo_ids[1]]},
    )
    assert response.status_code == 200, response.text
    assert observed["method"] == "vision_gemini"
    assert observed["mpn"] == "MFR-456"
    selected_photos = observed["photos"]
    assert len(selected_photos) == 1
    assert selected_photos[0][1] == client.get(
        f"/api/admin/intakes/{intake['id']}/photos/{photo_ids[1]}",
        headers=admin_headers,
    ).content
    assert response.json()["candidates"][0]["is_fixture"] is False
    assert response.json()["candidates"][0]["match_notes"] == "Mock response"
    assert client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers).status_code == 200


def test_provider_error_does_not_delete_staged_intake(client, admin_headers, monkeypatch):
    intake = client.post(
        "/api/admin/intakes",
        json={"barcode": "012345678905"},
        headers=admin_headers,
    ).json()
    monkeypatch.setenv("EBAY_CLIENT_ID", "test-id")
    monkeypatch.setenv("EBAY_CLIENT_SECRET", "test-secret")

    def failing_provider(*args, **kwargs):
        raise ProviderError("Provider rate limit reached. Try again later.")

    monkeypatch.setattr("app.main.run_provider", failing_provider)
    response = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        headers=admin_headers,
        json={"method": "ebay_active"},
    )
    assert response.status_code == 502
    assert "rate limit" in response.json()["detail"]
    still_open = client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers)
    assert still_open.status_code == 200
    assert still_open.json()["candidates"] == []


def test_intake_creates_only_an_unpublished_draft_with_selected_evidence(client, admin_headers, monkeypatch):
    intake = client.post(
        "/api/admin/intakes",
        json={"barcode": "012345678905"},
        headers=admin_headers,
    ).json()
    def fake_run_provider(method, *, barcode, manufacturer_part_number, photos):
        assert method == "upcitemdb"
        return [
            {
                "source_name": "Google Gemini",
                "source_type": "vision_gemini",
                "fields": {"name": "Candidate product", "brand": "Provider brand"},
                "price_evidence": [],
            },
            {
                "source_name": "UPCitemdb",
                "source_type": "upcitemdb",
                "fields": {
                    "model": "Candidate model",
                    "barcode": barcode,
                    "manufacturer_part_number": manufacturer_part_number,
                },
                "price_evidence": [{
                    "id": str(uuid.uuid4()),
                    "evidence_type": "retail_reference",
                    "title": "Provider catalog reference",
                    "source_name": "UPCitemdb",
                    "product_url": "https://example.com/product",
                    "amount": "89.99",
                    "currency": "USD",
                }],
            },
        ]

    monkeypatch.setattr("app.main.run_provider", fake_run_provider)
    lookup_response = client.post(
        f"/api/admin/intakes/{intake['id']}/lookup",
        headers=admin_headers,
        json={"method": "upcitemdb"},
    )
    assert lookup_response.status_code == 200, lookup_response.text
    lookup = lookup_response.json()
    candidates = {candidate["source_type"]: candidate for candidate in lookup["candidates"]}
    vision = candidates["vision_gemini"]
    catalog = candidates["upcitemdb"]
    retail_evidence = next(
        evidence for evidence in catalog["price_evidence"]
        if evidence["evidence_type"] == "retail_reference"
    )
    image_bytes = io.BytesIO()
    Image.new("RGB", (4, 4), color="blue").save(image_bytes, format="PNG")
    client.post(
        f"/api/admin/intakes/{intake['id']}/photos",
        headers=admin_headers,
        data={"kind": "product"},
        files={"file": ("product.png", image_bytes.getvalue(), "image/png")},
    )

    response = client.post(
        f"/api/admin/intakes/{intake['id']}/create-draft",
        headers=admin_headers,
        json={
            "item": {
                "name": "Owner-confirmed pendant",
                "brand": "My corrected brand",
                "model": "MY-MODEL",
                "barcode": "012345678905",
                "category": "Lighting",
                "description": "Owner-reviewed item description",
                "condition": "open_box",
                "quantity": 1,
                "asking_price": 25.50,
                "private_notes": "Keep package in the garage",
                "storage_location": "Garage / shelf C",
                "is_published": True,
            },
            "selected_field_sources": {"name": vision["id"], "model": catalog["id"]},
            "selected_evidence_ids": [retail_evidence["id"]],
        },
    )
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["name"] == "Owner-confirmed pendant"
    assert created["brand"] == "My corrected brand"
    assert created["asking_price"] == 25.5
    assert created["is_published"] is False
    assert len(created["photos"]) == 1
    assert len(created["price_evidence"]) == 1
    assert created["price_evidence"][0]["evidence_type"] == "retail_reference"
    assert created["price_evidence"][0]["amount"] == 89.99
    assert client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers).status_code == 404
    assert client.get(f"/api/admin/photos/{created['photos'][0]['id']}", headers=admin_headers).content == image_bytes.getvalue()
    assert created["id"] not in {item["id"] for item in client.get("/api/public/items").json()}

    client.patch(
        f"/api/admin/items/{created['id']}",
        json={"is_published": True},
        headers=admin_headers,
    )
    public_item = client.get("/api/public/items").json()[0]
    assert public_item["id"] == created["id"]
    assert "price_evidence" not in public_item
    assert "private_notes" not in public_item
    assert "storage_location" not in public_item


def test_intake_rejects_results_from_another_intake(client, admin_headers, monkeypatch):
    first = client.post("/api/admin/intakes", json={"barcode": "123"}, headers=admin_headers).json()
    second = client.post("/api/admin/intakes", json={"barcode": "456"}, headers=admin_headers).json()
    monkeypatch.setattr(
        "app.main.run_provider",
        lambda *args, **kwargs: [{
            "source_name": "UPCitemdb",
            "source_type": "upcitemdb",
            "fields": {"name": "Provider suggestion"},
            "price_evidence": [],
        }],
    )
    lookup = client.post(
        f"/api/admin/intakes/{first['id']}/lookup",
        headers=admin_headers,
        json={"method": "upcitemdb"},
    )
    assert lookup.status_code == 200, lookup.text
    candidate = lookup.json()["candidates"][0]
    response = client.post(
        f"/api/admin/intakes/{second['id']}/create-draft",
        headers=admin_headers,
        json={
            "item": {
                "name": "Incorrect candidate",
                "category": "Lighting",
                "condition": "open_box",
                "asking_price": 1,
            },
            "selected_field_sources": {"name": candidate["id"]},
        },
    )
    assert response.status_code == 422


def test_expired_intake_photos_are_removed_at_startup(client, admin_headers):
    intake = client.post(
        "/api/admin/intakes",
        json={"barcode": "123"},
        headers=admin_headers,
    ).json()
    image_bytes = io.BytesIO()
    Image.new("RGB", (4, 4), color="green").save(image_bytes, format="PNG")
    client.post(
        f"/api/admin/intakes/{intake['id']}/photos",
        headers=admin_headers,
        data={"kind": "package"},
        files={"file": ("package.png", image_bytes.getvalue(), "image/png")},
    )
    with database.connect_db() as connection:
        photo = connection.execute(
            "SELECT filename FROM assisted_intake_photos WHERE intake_id = ?",
            (intake["id"],),
        ).fetchone()
        connection.execute(
            "UPDATE assisted_intakes SET expires_at = 0 WHERE id = ?",
            (intake["id"],),
        )
    staged_path = database.INTAKE_UPLOAD_DIR / photo["filename"]
    assert staged_path.exists()

    database.initialize_database()

    assert client.get(f"/api/admin/intakes/{intake['id']}", headers=admin_headers).status_code == 404
    assert not staged_path.exists()


def test_public_catalog_returns_only_published_available_inventory(client, admin_headers):
    public_item = create_item(client, admin_headers)
    create_item(client, admin_headers, name="Draft lamp", is_published=False)
    create_item(client, admin_headers, name="Sold drill", category="Tools", availability="sold", sold_quantity=1, quantity=1)
    create_item(client, admin_headers, name="Hidden fan", category="Home", availability="hidden")

    response = client.get("/api/public/items")

    assert response.status_code == 200
    assert [item["name"] for item in response.json()] == [public_item["name"]]
    listing = response.json()[0]
    assert listing["available_quantity"] == 3
    assert "private_notes" not in listing
    assert "storage_location" not in listing
    assert "barcode" not in listing
    assert "brand" in listing


def test_visual_discovery_includes_only_public_items_from_each_seller(client, admin_headers, monkeypatch):
    seller_password = "seller password for testing 2026"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "seller": hash_password(seller_password),
    }))
    seller_headers = {"Authorization": "Basic " + base64.b64encode(f"seller:{seller_password}".encode()).decode()}
    assert client.post("/api/admin/categories", headers=seller_headers, json={"name": "Lighting"}).status_code == 201
    own = create_item(client, admin_headers, name="Owner light")
    seller = create_item(client, seller_headers, name="Seller light", private_notes="Secret seller note")
    create_item(client, seller_headers, name="Seller draft", is_published=False)
    create_item(client, seller_headers, name="Seller sold", availability="sold", sold_quantity=1, quantity=1)
    with database.connect_db() as connection:
        connection.execute(
            "INSERT INTO user_accounts(username, password_hash, created_at) VALUES (?, ?, ?)",
            ("registered", hash_password("registered test password"), 1),
        )
        connection.execute(
            "INSERT INTO item_price_evidence(id, item_id, evidence_type, title, source_name, amount_cents, retrieved_at) "
            "VALUES (?, ?, 'retail_reference', ?, ?, ?, ?)",
            (str(uuid.uuid4()), seller["id"], "Private evidence title", "Private source", 10000, "2026-01-01"),
        )
    registered_headers = {
        "Authorization": "Basic " + base64.b64encode(b"registered:registered test password").decode()
    }
    assert client.post("/api/admin/categories", headers=registered_headers, json={"name": "Tools"}).status_code == 201
    create_item(client, registered_headers, name="Registered drill", category="Tools")
    image = io.BytesIO()
    Image.new("RGB", (5, 5), "blue").save(image, format="PNG")
    photo_ids = []
    for kind, public in (("product", "true"), ("package", "false")):
        photo = client.post(
            f"/api/admin/items/{seller['id']}/photos", headers=seller_headers,
            data={"kind": kind, "is_public": public}, files={"file": ("photo.png", image.getvalue(), "image/png")},
        )
        assert photo.status_code == 201
        photo_ids.append(photo.json()["id"])

    page = client.get("/").text
    assert 'id="tab-discover"' in page and "Seller light" in page and "Owner light" in page and "Registered drill" in page
    assert f"/catalog/seller#item-{seller['id']}" in page
    assert f"/catalog/owner#item-{own['id']}" in page
    own_card = page.split('<article class="item-card"', 1)[1].split("</article>", 1)[0]
    assert f'href="/catalog/owner#item-{own["id"]}"' in own_card
    assert "Seller draft" not in page and "Seller sold" not in page
    assert "Secret seller note" not in page and "Garage / shelf B" not in page
    assert "Private evidence title" not in page and "Private source" not in page
    assert f"/media/{photo_ids[0]}?owner=seller" in page and photo_ids[1] not in page
    assert "Savings comparisons aren't available" in page
    seller_page = client.get("/catalog/seller").text
    assert "Seller light" in seller_page and "Owner light" not in seller_page
    assert [item["name"] for item in client.get("/api/public/items").json()] == ["Owner light"]


def test_visual_discovery_handles_empty_and_free_inventory(client, admin_headers):
    empty_page = client.get("/")
    assert empty_page.status_code == 200
    assert "0 finds" in empty_page.text
    create_item(client, admin_headers, name="Free light", asking_price=0)
    page = client.get("/")
    assert page.status_code == 200
    assert "Free light" in page.text and "$0.00" in page.text


def test_catalog_traffic_is_private_scoped_and_expires(client, admin_headers, monkeypatch):
    from app import analytics

    seller_password = "seller password for testing 2026"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "seller": hash_password(seller_password),
    }))
    seller_headers = {"Authorization": "Basic " + base64.b64encode(f"seller:{seller_password}".encode()).decode()}
    assert client.post("/api/admin/categories", headers=seller_headers, json={"name": "Lighting"}).status_code == 201
    own = create_item(client, admin_headers, name="Owner lamp")
    seller = create_item(client, seller_headers, name="Seller lamp")
    draft = create_item(client, seller_headers, name="Secret draft", is_published=False)
    with TestClient(app, client=("203.0.113.7", 1234)) as visitor:
        headers = {"origin": "http://testserver", "x-forwarded-for": "198.51.100.55"}
        page = {"owner": "owner", "event_type": "page_view", "referrer": "https://ads.example/path?secret=hidden", "campaign_source": "flyer"}
        assert visitor.post("/api/public/traffic", json=page, headers=headers).status_code == 204
        assert visitor.post("/api/public/traffic", json=page, headers={"origin": "https://evil.example"}).status_code == 403
        assert visitor.post("/api/public/traffic", json={"owner": "owner", "event_type": "item_view", "item_id": seller["id"]}).status_code == 404
        assert visitor.post("/api/public/traffic", json={"owner": "seller", "event_type": "item_view", "item_id": draft["id"]}).status_code == 404
        assert visitor.post("/api/public/traffic", json={"owner": "seller", "event_type": "item_view", "item_id": seller["id"]}).status_code == 204
        assert visitor.post("/api/public/traffic", json={"owner": "owner", "event_type": "item_view", "item_id": own["id"]}).status_code == 204
        for term, count in (("drill", 0), ("drill", 2), ("lamp", 1)):
            assert visitor.post("/api/public/traffic", json={
                "owner": "owner", "event_type": "search", "search_term": term,
                "filters": {"view": "list", "category": "Tools"}, "result_count": count,
            }).status_code == 204
        assert visitor.post("/api/public/traffic", json={
            "owner": "owner", "event_type": "search", "search_term": "x" * 201,
        }).status_code == 422

    assert client.get("/api/admin/traffic").status_code == 401
    response = client.get("/api/admin/traffic", headers=admin_headers)
    assert response.headers["cache-control"] == "no-store"
    report = response.json()
    assert report["counts"]["page_view"] == 1 and report["counts"]["item_view"] == 1
    assert report["searches"] == [
        {"search_term": "drill", "count": 2, "no_results": 1},
        {"search_term": "lamp", "count": 1, "no_results": 0},
    ]
    assert report["items"][0]["name"] == "Owner lamp"
    assert report["recent"][0]["client_ip"] == "203.0.113.7"
    assert report["recent"][0]["source_host"] == "ads.example"
    assert "secret=hidden" not in response.text and "198.51.100.55" not in response.text
    assert report["filters"][0]["filters"]["category"] == "Tools"
    assert report["daily"][0]["page_views"] == 1 and report["daily"][0]["searches"] == 3
    seller_report = client.get("/api/admin/traffic", headers=seller_headers).json()
    assert seller_report["items"][0]["name"] == "Seller lamp"
    assert seller_report["searches"] == [] and seller_report["recent"] == []
    assert client.get("/api/admin/traffic", headers={**admin_headers, "X-Inventory-Owner": "seller"}).status_code == 404
    assert "203.0.113.7" not in client.get("/").text

    with database.connect_db() as connection:
        connection.execute("UPDATE catalog_traffic SET occurred_at = ?", (int(analytics.time.time()) - analytics.RETENTION_SECONDS - 1,))
        connection.execute(
            "INSERT INTO catalog_traffic(owner_username, occurred_at, event_type) VALUES (?, ?, ?)",
            ("owner", int(analytics.time.time()) - analytics.RETENTION_SECONDS + 60, "page_view"),
        )
    analytics.purge_traffic()
    assert client.get("/api/admin/traffic", headers=admin_headers).json()["counts"] == {"page_view": 1}
    with database.connect_db() as connection:
        assert connection.execute("SELECT COUNT(*) FROM catalog_traffic").fetchone()[0] == 1


def test_workspace_backup_excludes_catalog_traffic(client, admin_headers):
    assert client.post("/api/public/traffic", json={"owner": "owner", "event_type": "page_view"}).status_code == 204
    backup = client.get("/api/admin/backups/download", headers=admin_headers)
    assert backup.status_code == 200
    with zipfile.ZipFile(io.BytesIO(backup.content)) as archive:
        snapshot = sqlite3.connect(":memory:")
        try:
            snapshot.deserialize(archive.read("inventory.sqlite3"))
            assert snapshot.execute("SELECT COUNT(*) FROM catalog_traffic").fetchone()[0] == 0
        finally:
            snapshot.close()


def test_catalog_traffic_limits_repeated_events_per_ip(client):
    from app import analytics

    with database.connect_db() as connection:
        connection.executemany(
            "INSERT INTO catalog_traffic(owner_username, occurred_at, event_type, client_ip) VALUES (?, ?, ?, ?)",
            [("owner", int(analytics.time.time()), "page_view", "203.0.113.8")] * 240,
        )
    with TestClient(app, client=("203.0.113.8", 1234)) as visitor:
        response = visitor.post("/api/public/traffic", json={"owner": "owner", "event_type": "page_view"})
        assert response.status_code == 429
    with TestClient(app, client=("203.0.113.9", 1234)) as visitor:
        response = visitor.post("/api/public/traffic", json={"owner": "owner", "event_type": "page_view"})
        assert response.status_code == 204


def test_catalog_cards_show_only_selected_public_photos_and_escape_content(client, admin_headers):
    item = create_item(client, admin_headers, name="<Lamp>", description="<special>")
    image = io.BytesIO()
    Image.new("RGB", (5, 5), "red").save(image, format="PNG")
    photos = []
    for kind, public in (("product", "true"), ("product", "true"), ("package", "false")):
        response = client.post(
            f"/api/admin/items/{item['id']}/photos", headers=admin_headers,
            data={"kind": kind, "is_public": public}, files={"file": ("photo.png", image.getvalue(), "image/png")},
        )
        assert response.status_code == 201
        photos.append(response.json()["id"])
    page = client.get("/").text
    assert "&lt;Lamp&gt;" in page and "&lt;special&gt;" in page
    assert all(f"/media/{photo}" in page for photo in photos[:2])
    assert photos[2] not in page
    assert "Garage / shelf B" not in page


def test_public_catalog_shows_only_safe_retailer_links_for_published_items(client, admin_headers):
    item = create_item(client, admin_headers)
    draft = create_item(client, admin_headers, name="Private item", is_published=False)
    links = [
        {"store": "lowes", "identifier": "private identifier", "product_number": "private number",
         "product_url": "https://www.lowes.com/pd/lamp/123?color=blue&size=large"},
        {"store": "Home Depot", "product_url": "https://www.homedepot.com/p/lamp/456"},
        {"store": "amazon", "product_url": "https://www.amazon.com/dp/private"},
    ]
    assert client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"product_links": links}).status_code == 200
    assert client.patch(f"/api/admin/items/{draft['id']}", headers=admin_headers, json={"product_links": [
        {"store": "lowes", "product_url": "https://www.lowes.com/pd/private/789"}
    ]}).status_code == 200
    with database.connect_db() as connection:
        connection.execute(
            "INSERT INTO item_product_links(id, item_id, store, identifier, product_url, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (str(uuid.uuid4()), item["id"], "lowes", "", "https://lowes.com.evil.example/p/123", "2026-01-01"),
        )
    listing = client.get("/api/public/items").json()[0]
    assert {(link["store"], link["url"]) for link in listing["retailer_links"]} == {
        ("Lowe's", links[0]["product_url"]), ("Home Depot", links[1]["product_url"]),
    }
    assert "private identifier" not in str(listing) and "private number" not in str(listing)
    page = client.get("/").text
    assert "www.lowes.com/pd/lamp/123?color=blue&amp;size=large" in page
    assert "www.homedepot.com/p/lamp/456" in page
    assert "lowes.com/pd/private/789" not in page and "lowes.com.evil.example" not in page
    assert 'rel="noopener noreferrer"' in page


def test_catalog_contact_works_without_events_and_is_scoped(client, admin_headers, monkeypatch):
    seller_password = "seller password for testing 2026"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "seller": hash_password(seller_password),
    }))
    seller_headers = {"Authorization": "Basic " + base64.b64encode(f"seller:{seller_password}".encode()).decode()}
    create_item(client, admin_headers, name="Owner lamp")
    assert client.post("/api/admin/categories", headers=seller_headers, json={"name": "Lighting"}).status_code == 201
    create_item(client, seller_headers, name="Seller lamp")
    assert client.put("/api/admin/catalog-contact", json={"contact_email": "buyer@example.test"}).status_code == 401
    assert client.put("/api/admin/catalog-contact", headers=admin_headers, json={
        "contact_phone": "+1 (555) 123-4567", "contact_email": "owner@example.test",
    }).status_code == 200
    assert client.put("/api/admin/catalog-contact", headers=seller_headers, json={
        "contact_email": "seller@example.test",
    }).status_code == 200
    owner_page = client.get("/").text
    seller_page = client.get("/catalog/seller").text
    assert "sms:+15551234567?body=" in owner_page and "mailto:owner@example.test?" in owner_page
    assert "seller@example.test" not in owner_page
    assert "mailto:seller@example.test?" in seller_page and "owner@example.test" not in seller_page
    assert client.put("/api/admin/catalog-contact", headers=admin_headers, json={"contact_email": "bad@example.test?x=1"}).status_code == 422
    assert client.put("/api/admin/catalog-contact", headers=admin_headers, json={"contact_phone": "555?body=bad"}).status_code == 422
    assert client.get("/api/admin/catalog-contact", headers=admin_headers).json()["contact_email"] == "owner@example.test"
    now = datetime.now(timezone.utc)
    assert client.post("/api/admin/events", headers=admin_headers, json={
        "title": "Upcoming sale", "starts_at": (now + timedelta(days=1)).isoformat(),
        "ends_at": (now + timedelta(days=2)).isoformat(), "address": "Private until sale",
        "contact_email": "event@example.test",
    }).status_code == 201
    assert client.put("/api/admin/catalog-contact", headers=admin_headers, json={}).status_code == 200
    page = client.get("/").text
    card = page.split('<article class="item-card"', 1)[1].split("</article>", 1)[0]
    assert "mailto:" not in card and "Contact details not provided" in card
    assert "mailto:event@example.test" in page and "Private until sale" not in page
    response = client.get("/api/admin/backups/download", headers=admin_headers)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        snapshot = sqlite3.connect(":memory:")
        try:
            snapshot.deserialize(archive.read("inventory.sqlite3"))
            assert snapshot.execute("SELECT owner_username FROM catalog_contacts").fetchall() == [("owner",)]
        finally:
            snapshot.close()


def test_identifier_photo_decodes_qr_and_reports_ocr_failure(client, admin_headers, monkeypatch):
    item = create_item(client, admin_headers)
    label = client.post("/api/admin/labels/print", headers=admin_headers, json={"item_ids": [item["id"]]}).json()[0]
    response = client.post(
        "/api/admin/identifiers/decode", headers=admin_headers,
        files={"file": ("label.png", base64.b64decode(label["image"]), "image/png")},
    )
    assert response.json()["identifiers"] == [item["item_number"]]
    blank = io.BytesIO()
    Image.new("RGB", (50, 50), "white").save(blank, format="PNG")

    def failed_ocr(*args, **kwargs):
        raise ProviderError("OCR is not configured")

    monkeypatch.setattr("app.main.run_provider", failed_ocr)
    response = client.post(
        "/api/admin/identifiers/decode", headers=admin_headers,
        files={"file": ("blank.png", blank.getvalue(), "image/png")},
    )
    assert response.status_code == 422 and "OCR is not configured" in response.json()["detail"]
    assert client.post(
        "/api/admin/identifiers/decode", files={"file": ("blank.png", blank.getvalue(), "image/png")}
    ).status_code == 401


def test_scratch_and_dent_and_remaining_label_quantity(client, admin_headers):
    item = create_item(
        client, admin_headers, condition="scratch_and_dent", quantity=5, reserved_quantity=2, sold_quantity=1,
    )
    assert item["condition_label"] == "Scratch and dent"
    listing = client.get("/api/public/items").json()[0]
    assert listing["condition"] == "scratch_and_dent"
    assert listing["condition_label"] == "Scratch and dent"
    assert "Scratch and dent" in client.get("/").text
    labels = client.post("/api/admin/labels/print", headers=admin_headers, json={"item_ids": [item["id"]]})
    assert labels.status_code == 200
    assert labels.json()[0]["remaining_quantity"] == 4
    assert client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers, json={"condition": "open_box"},
    ).json()["condition_label"] == "Open box"
    assert client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers, json={"condition": "scratch_and_dent"},
    ).json()["condition_label"] == "Scratch and dent"
    assert client.patch(
        f"/api/admin/items/{item['id']}", headers=admin_headers, json={"condition": "invalid"},
    ).status_code == 422


def test_label_queue_requires_confirmation_and_preserves_newer_edits(client, admin_headers, monkeypatch):
    item = create_item(client, admin_headers)
    other = create_item(client, admin_headers, name="Other")
    assert item["label_pending"] and other["label_pending"]
    assert "label_pending" not in client.get("/api/public/items").json()[0]

    labels = client.post(
        "/api/admin/labels/print", headers=admin_headers, json={"item_ids": [item["id"], other["id"]]}
    ).json()
    versions = [{"id": label["id"], "updated_at": label["updated_at"]} for label in labels]
    assert all(row["label_pending"] for row in client.get("/api/admin/items", headers=admin_headers).json())
    assert client.patch(
        f"/api/admin/items/{other['id']}", headers=admin_headers, json={"asking_price": 17}
    ).status_code == 200
    result = client.post("/api/admin/labels/confirm", headers=admin_headers, json={"items": versions})
    assert result.json() == {"confirmed": [item["id"]], "changed": [other["id"]]}
    pending = {row["id"]: row["label_pending"] for row in client.get("/api/admin/items", headers=admin_headers).json()}
    assert pending == {item["id"]: False, other["id"]: True}

    assert client.post("/api/admin/labels/confirm", json={"items": versions}).status_code == 401
    assert client.post("/api/admin/labels/confirm", headers=admin_headers, json={"items": versions * 2}).status_code == 422
    assert client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"name": "Changed"}).status_code == 200
    assert all(row["label_pending"] for row in client.get("/api/admin/items", headers=admin_headers).json())

    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "seller": hash_password("seller password for testing 2026"),
    }))
    seller_headers = {"Authorization": "Basic " + base64.b64encode(b"seller:seller password for testing 2026").decode()}
    assert client.post("/api/admin/labels/confirm", headers=seller_headers, json={"items": versions}).status_code == 404


def test_photo_changes_requeue_printed_item(client, admin_headers):
    item = create_item(client, admin_headers)

    def confirm_current():
        label = client.post(
            "/api/admin/labels/print", headers=admin_headers, json={"item_ids": [item["id"]]}
        ).json()[0]
        result = client.post("/api/admin/labels/confirm", headers=admin_headers, json={
            "items": [{"id": item["id"], "updated_at": label["updated_at"]}]
        })
        assert result.json()["confirmed"] == [item["id"]]

    def is_pending():
        return client.get("/api/admin/items", headers=admin_headers).json()[0]["label_pending"]

    confirm_current()
    image = io.BytesIO()
    Image.new("RGB", (5, 5), "blue").save(image, format="PNG")
    response = client.post(
        f"/api/admin/items/{item['id']}/photos", headers=admin_headers,
        data={"kind": "product"}, files={"file": ("photo.png", image.getvalue(), "image/png")},
    )
    assert response.status_code == 201 and is_pending()
    photo_id = response.json()["id"]
    confirm_current()
    assert client.patch(f"/api/admin/photos/{photo_id}?is_public=true", headers=admin_headers).status_code == 200
    assert is_pending()
    confirm_current()
    assert client.delete(f"/api/admin/photos/{photo_id}", headers=admin_headers).status_code == 204
    assert is_pending()


def test_inventory_labels_print_decode_and_keep_identity(client, admin_headers):
    item = create_item(client, admin_headers)
    other = create_item(client, admin_headers, name="Second item")
    assert item["item_number"] != other["item_number"]
    assert item["item_number"] != item["barcode"]
    assert "item_number" not in client.get("/api/public/items").json()[0]

    labels = client.post(
        "/api/admin/labels/print",
        headers=admin_headers,
        json={"item_ids": [item["id"], other["id"]]},
    )
    assert labels.status_code == 200
    label = labels.json()[0]
    assert label["item_number"] == item["item_number"]
    assert label["price"] == item["asking_price"]
    assert label["remaining_quantity"] == 3
    image = base64.b64decode(label["image"])
    decoded = client.post(
        "/api/admin/labels/decode",
        headers=admin_headers,
        files={"file": ("label.png", image, "image/png")},
    )
    assert decoded.status_code == 200
    assert decoded.json()["id"] == item["id"]
    manual = client.post(
        "/api/admin/labels/lookup",
        headers=admin_headers,
        json={"item_number": item["item_number"].lower()},
    )
    assert manual.json()["id"] == item["id"]
    assert client.post("/api/admin/labels/print", json={"item_ids": [item["id"]]}).status_code == 401
    assert client.post(
        "/api/admin/labels/decode", headers=admin_headers,
        files={"file": ("bad.png", b"not an image", "image/png")},
    ).status_code == 415
    blank = io.BytesIO()
    Image.new("RGB", (200, 200), "white").save(blank, format="PNG")
    assert client.post(
        "/api/admin/labels/decode", headers=admin_headers,
        files={"file": ("blank.png", blank.getvalue(), "image/png")},
    ).status_code == 422
    assert client.post(
        "/api/admin/labels/lookup", headers=admin_headers, json={"item_number": item["barcode"]}
    ).status_code == 404

    with database.connect_db() as connection:
        connection.execute("DELETE FROM item_labels WHERE item_id = ?", (other["id"],))
    database.initialize_database()
    listings = client.get("/api/admin/items", headers=admin_headers).json()
    by_id = {entry["id"]: entry for entry in listings}
    assert by_id[item["id"]]["item_number"] == item["item_number"]
    assert by_id[other["id"]]["item_number"] != other["item_number"]
    database.initialize_database()
    assert client.get("/api/admin/items", headers=admin_headers).json() == listings


def test_scan_sale_updates_available_and_reserved_stock_and_rejects_stale_requests(client, admin_headers):
    item = create_item(client, admin_headers, quantity=5, reserved_quantity=2)
    url = f"/api/admin/items/{item['id']}/scan-sale"
    first = {"quantity": 2, "stock": "available", "expected_updated_at": item["updated_at"]}
    assert client.post(url, json=first).status_code == 401
    response = client.post(url, headers=admin_headers, json=first)
    assert response.status_code == 200
    result = response.json()
    assert (result["available_quantity"], result["reserved_quantity"], result["sold_quantity"]) == (1, 2, 2)
    assert client.post(url, headers=admin_headers, json=first).status_code == 409
    assert client.post(url, headers=admin_headers, json={
        "quantity": 3, "stock": "reserved", "expected_updated_at": result["updated_at"],
    }).status_code == 409
    result = client.post(url, headers=admin_headers, json={
        "quantity": 2, "stock": "reserved", "expected_updated_at": result["updated_at"],
    }).json()
    assert (result["available_quantity"], result["reserved_quantity"], result["sold_quantity"]) == (1, 0, 4)
    assert len(client.get("/api/public/items").json()) == 1
    response = client.post(url, headers=admin_headers, json={
        "quantity": 1, "stock": "available", "expected_updated_at": result["updated_at"],
    })
    assert response.json()["availability"] == "sold"
    assert client.get("/api/public/items").json() == []


def test_concurrent_scan_sales_cannot_apply_the_same_review_twice(client, admin_headers):
    item = create_item(client, admin_headers, quantity=3)
    url = f"/api/admin/items/{item['id']}/scan-sale"
    sale = {"quantity": 1, "stock": "available", "expected_updated_at": item["updated_at"]}
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: client.post(url, headers=admin_headers, json=sale), range(2)))
    assert sorted(response.status_code for response in results) == [200, 409]
    saved = client.get("/api/admin/items", headers=admin_headers).json()[0]
    assert saved["sold_quantity"] == 1


def test_inventory_label_access_and_backup_are_workspace_scoped(client, admin_headers, monkeypatch):
    item = create_item(client, admin_headers)
    seller_password = "seller password for testing 2026"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "seller": hash_password(seller_password),
    }))
    seller_headers = {"Authorization": "Basic " + base64.b64encode(f"seller:{seller_password}".encode()).decode()}
    assert client.post("/api/admin/categories", headers=seller_headers, json={"name": "Lighting"}).status_code == 201
    seller_item = create_item(client, seller_headers)
    assert client.post("/api/admin/labels/lookup", headers=seller_headers, json={
        "item_number": item["item_number"],
    }).status_code == 404
    assert client.post("/api/admin/labels/print", headers=seller_headers, json={
        "item_ids": [item["id"]],
    }).status_code == 404
    assert client.post(f"/api/admin/items/{item['id']}/scan-sale", headers=seller_headers, json={
        "quantity": 1, "stock": "available", "expected_updated_at": item["updated_at"],
    }).status_code == 404
    response = client.get("/api/admin/backups/download", headers=admin_headers)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        snapshot = sqlite3.connect(":memory:")
        try:
            snapshot.deserialize(archive.read("inventory.sqlite3"))
            assert snapshot.execute(
                "SELECT item_number FROM item_labels WHERE item_id = ?", (item["id"],)
            ).fetchone()[0] == item["item_number"]
            assert snapshot.execute(
                "SELECT COUNT(*) FROM item_labels WHERE item_id = ?", (seller_item["id"],)
            ).fetchone()[0] == 0
        finally:
            snapshot.close()


def test_reserved_units_are_counted_and_filterable(client, admin_headers):
    item = create_item(client, admin_headers, quantity=5, reserved_quantity=2)

    public_listing = client.get("/api/public/items").json()[0]
    assert public_listing["id"] == item["id"]
    assert public_listing["availability"] == "reserved"
    assert public_listing["available_quantity"] == 3

    updated = client.patch(
        f"/api/admin/items/{item['id']}",
        json={"reserved_quantity": 4},
        headers=admin_headers,
    )
    assert updated.status_code == 200
    assert updated.json()["available_quantity"] == 1


def test_invalid_total_reserved_and_sold_counts_are_rejected(client, admin_headers):
    response = client.post(
        "/api/admin/items",
        json={
            "name": "Over-reserved item",
            "category": "Lighting",
            "condition": "open_box",
            "quantity": 2,
            "reserved_quantity": 2,
            "sold_quantity": 1,
            "asking_price": 10,
        },
        headers=admin_headers,
    )
    assert response.status_code == 422


def test_public_categories_only_include_categories_with_visible_stock(client, admin_headers):
    create_item(client, admin_headers)
    create_item(client, admin_headers, name="Draft tool", category="Tools", is_published=False)
    assert client.get("/api/public/categories").json() == ["Lighting"]


def test_search_and_category_filters(client, admin_headers):
    create_item(client, admin_headers)
    create_item(client, admin_headers, name="Cordless drill", category="Tools", quantity=2, reserved_quantity=1)
    assert [row["name"] for row in client.get("/api/public/items", params={"q": "pendant"}).json()] == [
        "LED pendant light"
    ]
    assert [row["name"] for row in client.get("/api/public/items", params={"category": "Tools"}).json()] == [
        "Cordless drill"
    ]
    assert "Availability" in client.get("/").text


def test_subcategories_and_finishes_are_scoped_editable_and_searchable(client, admin_headers, monkeypatch):
    seller_password = "seller password for testing 2026"
    monkeypatch.setenv("INVENTORY_USERS", json.dumps({
        "owner": hash_password("correct horse battery staple 2026"),
        "seller": hash_password(seller_password),
    }))
    seller_headers = {"Authorization": "Basic " + base64.b64encode(f"seller:{seller_password}".encode()).decode()}
    assert client.post("/api/admin/categories", headers=seller_headers, json={"name": "Lighting"}).status_code == 201
    data = {"category": "Lighting", "name": "Pendant lights"}
    assert client.post("/api/admin/subcategories", json=data).status_code == 401
    assert client.post("/api/admin/subcategories", headers=admin_headers, json=data).status_code == 201
    assert client.post("/api/admin/subcategories", headers=admin_headers, json=data).status_code == 409
    assert client.get("/api/admin/subcategories", headers=seller_headers).json() == []
    assert client.post("/api/admin/subcategories", headers=seller_headers, json=data).status_code == 201
    item = create_item(client, admin_headers, subcategory="Pendant lights", finish="Brushed nickel")
    assert item["subcategory"] == "Pendant lights" and item["finish"] == "Brushed nickel"
    assert client.get("/api/public/items", params={"q": "nickel"}).json()[0]["id"] == item["id"]
    assert client.get("/api/public/items", params={"q": "pendant lights"}).json()[0]["id"] == item["id"]
    assert len(client.get("/api/public/items", params={"category": "Lighting", "subcategory": "pendant lights", "finish": "brushed nickel"}).json()) == 1
    assert client.get("/api/public/items", params={"finish": "Black"}).json() == []
    invalid = client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={"category": "Tools"})
    assert invalid.status_code == 422
    assert client.patch(f"/api/admin/items/{item['id']}", headers=admin_headers, json={
        "category": "Tools", "subcategory": "", "finish": "Antique gold",
    }).json()["finish"] == "Antique gold"
    assert client.get("/api/public/items", params={"q": "nickel"}).json() == []
    assert client.get("/api/public/items", params={"finish": "Antique gold"}).json()[0]["id"] == item["id"]
    create_item(client, admin_headers, name="Unpublished", is_published=False, finish="Secret finish")
    page = client.get("/").text
    assert "Antique gold" in page and "Secret finish" not in page
    assert client.post("/api/admin/subcategories", headers=seller_headers, json={"category": "Tools", "name": "Drills"}).status_code == 422
    response = client.get("/api/admin/backups/download", headers=admin_headers)
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        snapshot = sqlite3.connect(":memory:")
        try:
            snapshot.deserialize(archive.read("inventory.sqlite3"))
            assert snapshot.execute(
                "SELECT categories.owner_username, subcategories.name FROM subcategories "
                "JOIN categories ON categories.id = subcategories.category_id"
            ).fetchall() == [("owner", "Pendant lights")]
        finally:
            snapshot.close()


def test_sale_address_is_returned_only_during_event_window(client, admin_headers, monkeypatch):
    create_item(client, admin_headers)
    now = datetime.now(timezone.utc)
    payload = {
        "title": "Saturday garage sale",
        "starts_at": (now - timedelta(minutes=1)).isoformat(),
        "ends_at": (now + timedelta(minutes=30)).isoformat(),
        "address": "123 Main Street",
        "contact_phone": "+15551234567",
        "contact_email": "seller@example.test",
    }
    response = client.post("/api/admin/events", json=payload, headers=admin_headers)
    assert response.status_code == 201, response.text
    active = client.get("/api/public/events").json()[0]
    assert active["address"] == "123 Main Street"
    assert active["contact_email"] == "seller@example.test"
    public_page = client.get("/")
    assert "123 Main Street" in public_page.text
    assert "sms:" in public_page.text
    assert "mailto:" in public_page.text
    card = public_page.text.split('<article class="item-card"', 1)[1].split("</article>", 1)[0]
    assert "mailto:seller@example.test" in card

    from app import main

    future = datetime.fromisoformat(response.json()["ends_at"]) + timedelta(days=1)
    monkeypatch.setattr(main, "utc_now", lambda: future)
    assert client.get("/api/public/events").json() == []
    assert "123 Main Street" not in client.get("/").text


def test_photo_routes_enforce_public_and_private_access(client, admin_headers):
    item = create_item(client, admin_headers)
    photo_id = str(uuid.uuid4())
    filename = f"{photo_id}.png"
    (database.UPLOAD_DIR / filename).write_bytes(b"png")
    with database.connect_db() as connection:
        connection.execute(
            """
            INSERT INTO item_photos(id, item_id, kind, filename, media_type, is_public, created_at)
            VALUES (?, ?, 'product', ?, 'image/png', 1, ?)
            """,
            (photo_id, item["id"], filename, datetime.now(timezone.utc).isoformat()),
        )
    assert client.get(f"/media/{photo_id}").status_code == 200
    assert client.get(f"/api/admin/photos/{photo_id}").status_code == 401
    assert client.get(f"/api/admin/photos/{photo_id}", headers=admin_headers).status_code == 200
    assert client.get(f"/media/{photo_id}").headers["x-content-type-options"] == "nosniff"

    client.patch(
        f"/api/admin/items/{item['id']}",
        json={"is_published": False},
        headers=admin_headers,
    )
    assert client.get(f"/media/{photo_id}").status_code == 404

def test_bokeh_catalog_page_and_protected_management_page(client, admin_headers):
    create_item(client, admin_headers)
    public_page = client.get("/")
    assert public_page.status_code == 200
    assert "LED pendant light" in public_page.text
    assert "Search items" in public_page.text
    management_page = client.get("/manage", headers=admin_headers)
    assert management_page.status_code == 200
    assert "Stockroom" in management_page.text
    assert 'data-view="overview"' in management_page.text
    assert 'data-view="inventory"' in management_page.text
    assert 'data-view="intake"' in management_page.text
    assert 'id="intake-review-content"' in management_page.text
    assert 'id="intake-product-files"' in management_page.text
    assert 'id="intake-package-files"' in management_page.text
    assert 'id="intake-barcode-files"' in management_page.text
    assert 'id="intake-manufacturer-part-number"' in management_page.text
    assert 'id="manufacturer_part_number"' in management_page.text
    assert "Choose one method to run" in management_page.text
    assert 'api("/api/admin/intake-providers")' in management_page.text
    assert "Live providers" in management_page.text
    assert "Select for next local or vision run" in management_page.text
    assert "completed/sold-item history" in management_page.text
    assert "Check retailer product pages" in management_page.text
    assert "Save confirmed match" in management_page.text
    assert 'id="intake-lowes-product-number"' in management_page.text
    assert 'id="intake-home-depot-product-number"' in management_page.text
    assert 'id="photo-form"' in management_page.text
    assert 'id="event-form"' in management_page.text
    assert 'data-view="backups"' in management_page.text
    assert 'href="/api/admin/backups/download"' in management_page.text
    assert 'id="save-server-backup"' in management_page.text
    assert "@media (max-width: 700px)" in management_page.text


def test_product_photo_upload_validates_kind_visibility_and_content(client, admin_headers):
    item = create_item(client, admin_headers)
    image_bytes = io.BytesIO()
    Image.new("RGB", (4, 4), color="red").save(image_bytes, format="PNG")
    response = client.post(
        f"/api/admin/items/{item['id']}/photos",
        headers=admin_headers,
        data={"kind": "product", "is_public": "true"},
        files={"file": ("light.png", image_bytes.getvalue(), "image/png")},
    )
    assert response.status_code == 201, response.text
    photo = response.json()
    assert photo["is_public"] is True
    assert client.get(photo["url"]).status_code == 200
    assert client.get(f"/api/admin/items", headers=admin_headers).json()[0]["photos"][0]["id"] == photo["id"]
    unpublished_photo = client.patch(
        f"/api/admin/photos/{photo['id']}?is_public=false",
        headers=admin_headers,
    )
    assert unpublished_photo.status_code == 200
    assert client.get(photo["url"]).status_code == 404

    forbidden = client.post(
        f"/api/admin/items/{item['id']}/photos",
        headers=admin_headers,
        data={"kind": "barcode", "is_public": "true"},
        files={"file": ("barcode.png", image_bytes.getvalue(), "image/png")},
    )
    assert forbidden.status_code == 422


def test_production_admin_requires_https(client, admin_headers, monkeypatch):
    monkeypatch.setenv("APP_ENV", "production")
    response = client.get("/api/admin/items", headers=admin_headers)
    assert response.status_code == 403
