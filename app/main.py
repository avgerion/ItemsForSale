from __future__ import annotations

import asyncio
import base64
import html
import hmac
import io
import json
import logging
import os
import re
import sqlite3
import secrets
import shutil
import subprocess
import tempfile
import time
import uuid
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from bokeh.embed import components
from bokeh.models import (
    BooleanFilter,
    Button,
    CDSView,
    ColumnDataSource,
    CustomJS,
    DataTable,
    HTMLTemplateFormatter,
    Select,
    TableColumn,
    TextInput,
)
from bokeh.resources import CDN
from fastapi import Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from PIL import Image, ImageOps
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.background import BackgroundTask
import zxingcpp

from .backups import configured_backup_directory, create_inventory_backup, save_server_backup
from .accounts import router as accounts_router
from .analytics import TrafficEvent, purge_traffic, record_traffic, traffic_report
from .catalog_explore import discovery_view
from .database import DEFAULT_OWNER, INTAKE_UPLOAD_DIR, UPLOAD_DIR, connect_db, create_item_label, initialize_database, purge_expired_intakes
from .esl import router as esl_router
from .images import read_valid_image
from .monitoring import router as monitoring_router
from .orange_sticker import scan_orange_sticker
from .providers import ProviderError, provider_statuses, run_provider
from .security import (
    SESSION_COOKIE,
    SESSION_TTL_SECONDS,
    AdminLoginRequired,
    configured_users,
    accessible_owners,
    create_session_token,
    hash_password,
    is_same_origin_request,
    require_admin,
    record_failed_signin,
    revoke_session,
    verify_password,
)

logger = logging.getLogger(__name__)
SYSTEM_UPDATE_HELPER = Path("/usr/local/lib/items-for-sale/update_server.py")
SYSTEM_UPDATE_STATUS = Path("/run/items-for-sale-update-status.json")
SYSTEM_UPDATE_SUDO = Path("/usr/bin/sudo")
SYSTEM_UPDATE_SERVICE = "items-for-sale-update.service"
SYSTEM_UPDATE_SUPPORTED = os.name == "posix"

Condition = Literal["new_sealed", "open_box", "used_good", "used_fair", "for_parts_untested", "scratch_and_dent"]
Availability = Literal["available", "reserved", "sold", "hidden"]
PhotoKind = Literal["product", "package", "barcode"]
CONDITION_LABELS = {
    "new_sealed": "New/sealed",
    "open_box": "Open box",
    "used_good": "Used/good",
    "used_fair": "Used/fair",
    "for_parts_untested": "For parts/untested",
    "scratch_and_dent": "Scratch and dent",
}
AVAILABILITY_LABELS = {
    "available": "Available",
    "reserved": "Reserved",
    "sold": "Sold",
    "hidden": "Hidden",
}


def validate_external_url(url: str) -> None:
    if not url:
        return
    try:
        parsed = urlsplit(url)
        host = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("Enter a valid product URL") from exc
    if (
        parsed.scheme not in {"http", "https"} or not host
        or parsed.username or parsed.password
        or "\\" in url
        or any(char.isspace() or ord(char) < 32 for char in url)
    ):
        raise ValueError("Product links must be valid HTTP or HTTPS URLs without credentials")


class ItemStoreReference(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    id: str | None = Field(default=None, min_length=1, max_length=80)
    store: str = Field(min_length=1, max_length=120)
    product_number: str = Field(default="", max_length=120)
    identifier: str = Field(default="", max_length=120)
    product_url: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def validate_reference(self) -> "ItemStoreReference":
        if not (self.product_number or self.identifier or self.product_url):
            raise ValueError("Provide a product number, search identifier, or product URL")
        if not self.product_url:
            return self
        validate_external_url(self.product_url)
        parsed = urlsplit(self.product_url)
        host = (parsed.hostname or "").lower()
        domains = {"home_depot": "homedepot.com", "lowes": "lowes.com", "ebay": "ebay.com"}
        domain = domains.get(self.store)
        if domain and not (host == domain or host.endswith("." + domain)):
            raise ValueError("Product links must use the selected retailer's website")
        normalized_path = parsed.path.rstrip("/")
        search_paths = {"home_depot": {"/s"}, "lowes": {"/search"}, "ebay": {"/sch/i.html"}}
        if normalized_path in search_paths.get(self.store, set()) or (
            self.store == "home_depot" and normalized_path.startswith("/s/")
        ):
            raise ValueError("Save a product page URL, not a retailer search page")
        return self


class CatalogContact(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    contact_phone: str = Field(default="", max_length=40)
    contact_email: str = Field(default="", max_length=254)

    @model_validator(mode="after")
    def validate_contact(self) -> "CatalogContact":
        if self.contact_phone and not re.fullmatch(r"\+?[0-9][0-9 ()\-.]{5,38}", self.contact_phone):
            raise ValueError("Enter a text number using digits and optional +, spaces, parentheses, hyphens, or periods")
        if self.contact_email and not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}", self.contact_email):
            raise ValueError("Enter a valid email address")
        return self


class EvidenceUrlUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=80)
    product_url: str = Field(max_length=2000)

    @model_validator(mode="after")
    def validate_url(self) -> "EvidenceUrlUpdate":
        validate_external_url(self.product_url)
        return self


class ItemCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=200)
    brand: str = Field(default="", max_length=120)
    model: str = Field(default="", max_length=120)
    manufacturer_part_number: str = Field(default="", max_length=120)
    barcode: str = Field(default="", max_length=80)
    category: str = Field(min_length=1, max_length=80)
    subcategory: str = Field(default="", max_length=80)
    finish: str = Field(default="", max_length=120)
    description: str = Field(default="", max_length=3000)
    condition: Condition
    quantity: int = Field(default=1, ge=1, le=100_000)
    reserved_quantity: int = Field(default=0, ge=0)
    sold_quantity: int = Field(default=0, ge=0)
    availability: Availability = "available"
    asking_price: Decimal = Field(ge=0, max_digits=10, decimal_places=2)
    private_notes: str = Field(default="", max_length=5000)
    storage_location: str = Field(default="", max_length=500)
    is_published: bool = False

    @model_validator(mode="after")
    def validate_quantities(self) -> "ItemCreate":
        if self.reserved_quantity + self.sold_quantity > self.quantity:
            raise ValueError("reserved and sold quantities cannot exceed total quantity")
        if self.availability == "sold" and self.sold_quantity != self.quantity:
            raise ValueError("a sold listing must have all units marked sold")
        return self


class ItemUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str | None = Field(default=None, min_length=1, max_length=200)
    brand: str | None = Field(default=None, max_length=120)
    model: str | None = Field(default=None, max_length=120)
    manufacturer_part_number: str | None = Field(default=None, max_length=120)
    barcode: str | None = Field(default=None, max_length=80)
    category: str | None = Field(default=None, min_length=1, max_length=80)
    subcategory: str | None = Field(default=None, max_length=80)
    finish: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=3000)
    condition: Condition | None = None
    quantity: int | None = Field(default=None, ge=1, le=100_000)
    reserved_quantity: int | None = Field(default=None, ge=0)
    sold_quantity: int | None = Field(default=None, ge=0)
    availability: Availability | None = None
    asking_price: Decimal | None = Field(default=None, ge=0, max_digits=10, decimal_places=2)
    private_notes: str | None = Field(default=None, max_length=5000)
    storage_location: str | None = Field(default=None, max_length=500)
    is_published: bool | None = None
    product_links: list[ItemStoreReference] | None = Field(default=None, max_length=200)
    evidence_urls: list[EvidenceUrlUpdate] | None = None


class LabelSelection(BaseModel):
    item_ids: list[str] = Field(min_length=1, max_length=100)


class PrintedLabel(BaseModel):
    id: str
    updated_at: str = Field(min_length=1, max_length=80)


class PrintedLabels(BaseModel):
    items: list[PrintedLabel] = Field(min_length=1, max_length=100)


class LabelLookup(BaseModel):
    item_number: str = Field(min_length=1, max_length=80)


class ScannedSale(BaseModel):
    quantity: int = Field(ge=1, le=100_000)
    stock: Literal["available", "reserved"]
    expected_updated_at: str = Field(min_length=1, max_length=80)


class IntakeCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    barcode: str = Field(default="", max_length=80)
    manufacturer_part_number: str = Field(default="", max_length=120)
    lowes_product_number: str = Field(default="", max_length=80)
    home_depot_product_number: str = Field(default="", max_length=80)


class IntakeUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    barcode: str | None = Field(default=None, max_length=80)
    manufacturer_part_number: str | None = Field(default=None, max_length=120)
    lowes_product_number: str | None = Field(default=None, max_length=80)
    home_depot_product_number: str | None = Field(default=None, max_length=80)


class IntakeLookup(BaseModel):
    method: Literal[
        "vision_gemini",
        "vision_openai",
        "vision_groqcloud",
        "barcode_local",
        "upcitemdb",
        "upcdatabase",
        "ebay_active",
    ]
    photo_ids: list[str] = Field(default_factory=list, max_length=8)


class IntakeProductLink(ItemStoreReference):
    identifier: str = Field(min_length=1, max_length=120)
    product_url: str = Field(min_length=1, max_length=2000)

    @model_validator(mode="after")
    def validate_intake_store(self) -> "IntakeProductLink":
        if self.store not in {"home_depot", "lowes", "ebay"}:
            raise ValueError("Unsupported intake retailer")
        return self


class IntakeFinalize(BaseModel):
    item: ItemCreate
    selected_field_sources: dict[str, str] = Field(default_factory=dict)
    selected_evidence_ids: list[str] = Field(default_factory=list)
    selected_product_links: list[IntakeProductLink] = Field(default_factory=list, max_length=60)


class CategoryCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)


class SubcategoryCreate(CategoryCreate):
    category: str = Field(min_length=1, max_length=80)


class SaleEventCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    title: str = Field(min_length=1, max_length=160)
    starts_at: datetime
    ends_at: datetime
    address: str = Field(min_length=1, max_length=500)
    contact_phone: str = Field(default="", max_length=40)
    contact_email: str = Field(default="", max_length=254)

    @model_validator(mode="after")
    def validate_dates(self) -> "SaleEventCreate":
        if normalize_datetime(self.ends_at) <= normalize_datetime(self.starts_at):
            raise ValueError("sale event end must be later than its start")
        return self


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def normalize_datetime(value: datetime) -> datetime:
    if value.tzinfo is None:
        value = value.astimezone()
    return value.astimezone(timezone.utc)


def timestamp(value: datetime | None = None) -> str:
    return normalize_datetime(value or utc_now()).isoformat()


def price_to_cents(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def money_from_cents(value: int) -> float:
    return value / 100


def workspace_owner(username: str, request: Request) -> str:
    return authorized_workspace(username, request.headers.get("x-inventory-owner", username))


def authorized_workspace(username: str, owner: str) -> str:
    if owner not in accessible_owners(username):
        raise HTTPException(status_code=404, detail="Workspace not found")
    return owner


def category_id(connection: sqlite3.Connection, name: str, owner_username: str) -> int:
    row = connection.execute(
        "SELECT id FROM categories WHERE name = ? COLLATE NOCASE AND owner_username = ?",
        (name.strip(), owner_username),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=422, detail="Choose a category from the managed category list")
    return int(row["id"])


def validate_subcategory(connection: sqlite3.Connection, category: int, name: str) -> str:
    if not name:
        return ""
    row = connection.execute(
        "SELECT name FROM subcategories WHERE category_id = ? AND name = ? COLLATE NOCASE",
        (category, name),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=422, detail="Choose a subcategory belonging to the selected category")
    return row["name"]


def normalize_availability(
    current: str,
    quantity: int,
    reserved_quantity: int,
    sold_quantity: int,
) -> str:
    if current == "hidden":
        return "hidden"
    if sold_quantity == quantity:
        return "sold"
    if current == "sold":
        return "available"
    if reserved_quantity > 0:
        return "reserved"
    return "available"


def item_record(row: sqlite3.Row, *, include_private: bool) -> dict:
    record = {
        "id": row["id"],
        "name": row["name"],
        "brand": row["brand"],
        "model": row["model"],
        "category": row["category"],
        "subcategory": row["subcategory"],
        "finish": row["finish"],
        "description": row["description"],
        "condition": row["condition"],
        "condition_label": CONDITION_LABELS[row["condition"]],
        "quantity": row["quantity"],
        "reserved_quantity": row["reserved_quantity"],
        "sold_quantity": row["sold_quantity"],
        "available_quantity": row["quantity"] - row["reserved_quantity"] - row["sold_quantity"],
        "availability": row["availability"],
        "availability_label": AVAILABILITY_LABELS[row["availability"]],
        "asking_price": money_from_cents(row["asking_price_cents"]),
        "is_published": bool(row["is_published"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }
    if include_private:
        record.update(
            {
                "item_number": row["item_number"],
                "barcode": row["barcode"],
                "manufacturer_part_number": row["manufacturer_part_number"],
                "private_notes": row["private_notes"],
                "storage_location": row["storage_location"],
                "label_pending": row["label_printed_version"] != row["updated_at"],
            }
        )
    return record


def item_product_links(connection: sqlite3.Connection, item_id: str) -> list[dict]:
    rows = connection.execute(
        """
        SELECT id, store, identifier, product_url, product_number, created_at
        FROM item_product_links WHERE item_id = ? ORDER BY created_at, id
        """,
        (item_id,),
    ).fetchall()
    return [
        {
            "id": row["id"],
            "store": row["store"],
            "identifier": row["identifier"],
            "product_url": row["product_url"],
            "product_number": row["product_number"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def intake_record(connection: sqlite3.Connection, intake_id: str, owner_username: str) -> dict:
    intake = connection.execute(
        """
        SELECT id, barcode, manufacturer_part_number, lowes_product_number,
               home_depot_product_number, created_at, expires_at
        FROM assisted_intakes WHERE id = ? AND owner_username = ? AND expires_at > ?
        """,
        (intake_id, owner_username, int(time.time())),
    ).fetchone()
    if intake is None:
        raise HTTPException(status_code=404, detail="Intake not found or expired")
    photos = connection.execute(
        """
        SELECT id, kind, media_type, created_at
        FROM assisted_intake_photos WHERE intake_id = ? ORDER BY created_at
        """,
        (intake_id,),
    ).fetchall()
    candidates = connection.execute(
        """
        SELECT id, source_name, source_type, fields_json, evidence_json, retrieved_at, is_fixture
        FROM intake_candidates WHERE intake_id = ? ORDER BY source_name, id
        """,
        (intake_id,),
    ).fetchall()
    candidate_records = []
    for candidate in candidates:
        fields = json.loads(candidate["fields_json"])
        match_notes = fields.pop("_match_notes", "")
        candidate_records.append(
            {
                "id": candidate["id"],
                "source_name": candidate["source_name"],
                "source_type": candidate["source_type"],
                "fields": fields,
                "match_notes": match_notes,
                "price_evidence": json.loads(candidate["evidence_json"]),
                "retrieved_at": candidate["retrieved_at"],
                "is_fixture": bool(candidate["is_fixture"]),
            }
        )
    return {
        "id": intake["id"],
        "barcode": intake["barcode"],
        "manufacturer_part_number": intake["manufacturer_part_number"],
        "lowes_product_number": intake["lowes_product_number"],
        "home_depot_product_number": intake["home_depot_product_number"],
        "created_at": intake["created_at"],
        "expires_at": intake["expires_at"],
        "photos": [
            {
                "id": photo["id"],
                "kind": photo["kind"],
                "media_type": photo["media_type"],
                "created_at": photo["created_at"],
                "url": f"/api/admin/intakes/{intake_id}/photos/{photo['id']}?owner={quote(owner_username, safe='')}",
            }
            for photo in photos
        ],
        "candidates": candidate_records,
    }


def fetch_item(connection: sqlite3.Connection, item_id: str, owner_username: str) -> sqlite3.Row:
    row = connection.execute(
        """
        SELECT items.*, categories.name AS category, item_labels.item_number
        FROM items
        JOIN categories ON categories.id = items.category_id
        JOIN item_labels ON item_labels.item_id = items.id
        WHERE items.id = ? AND items.owner_username = ?
        """,
        (item_id, owner_username),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Item not found")
    return row


def insert_inventory_item(
    connection: sqlite3.Connection,
    item: ItemCreate,
    owner_username: str,
    *,
    is_published: bool | None = None,
) -> tuple[str, dict]:
    now = timestamp()
    item_id = str(uuid.uuid4())
    cat_id = category_id(connection, item.category, owner_username)
    subcategory = validate_subcategory(connection, cat_id, item.subcategory)
    availability = normalize_availability(
        item.availability, item.quantity, item.reserved_quantity, item.sold_quantity
    )
    connection.execute(
        """
        INSERT INTO items (
            id, owner_username, name, brand, model, manufacturer_part_number, barcode, category_id, subcategory, finish, description, condition,
            quantity, reserved_quantity, sold_quantity, availability, asking_price_cents,
            private_notes, storage_location, is_published, created_at, updated_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            item_id,
            owner_username,
            item.name,
            item.brand,
            item.model,
            item.manufacturer_part_number,
            item.barcode,
            cat_id,
            subcategory,
            item.finish,
            item.description,
            item.condition,
            item.quantity,
            item.reserved_quantity,
            item.sold_quantity,
            availability,
            price_to_cents(item.asking_price),
            item.private_notes,
            item.storage_location,
            int(item.is_published if is_published is None else is_published),
            now,
            now,
        ),
    )
    create_item_label(connection, item_id)
    return item_id, item_record(fetch_item(connection, item_id, owner_username), include_private=True)


def public_items(owner_username: str, search: str = "", category: str = "", subcategory: str = "", finish: str = "") -> list[dict]:
    clauses = [
        "items.is_published = 1",
        "items.availability IN ('available', 'reserved')",
        "(items.quantity - items.reserved_quantity - items.sold_quantity) > 0",
    ]
    clauses.append("items.owner_username = ?")
    parameters: list[str] = [owner_username]
    if search.strip():
        clauses.append(
            "(items.name LIKE ? COLLATE NOCASE OR items.brand LIKE ? COLLATE NOCASE "
            "OR items.model LIKE ? COLLATE NOCASE OR items.description LIKE ? COLLATE NOCASE "
            "OR items.subcategory LIKE ? COLLATE NOCASE OR items.finish LIKE ? COLLATE NOCASE)"
        )
        value = f"%{search.strip()}%"
        parameters.extend([value, value, value, value, value, value])
    if category.strip():
        clauses.append("categories.name = ? COLLATE NOCASE")
        parameters.append(category.strip())
    if subcategory.strip():
        clauses.append("items.subcategory = ? COLLATE NOCASE")
        parameters.append(subcategory.strip())
    if finish.strip():
        clauses.append("items.finish = ? COLLATE NOCASE")
        parameters.append(finish.strip())

    with connect_db() as connection:
        rows = connection.execute(
            f"""
            SELECT items.*, categories.name AS category
            FROM items
            JOIN categories ON categories.id = items.category_id
            WHERE {' AND '.join(clauses)}
            ORDER BY items.name COLLATE NOCASE
            """,
            parameters,
        ).fetchall()
        result = []
        for row in rows:
            listing = item_record(row, include_private=False)
            photos = connection.execute(
                """
                SELECT id FROM item_photos
                WHERE item_id = ? AND kind = 'product' AND is_public = 1
                ORDER BY created_at, id
                """,
                (row["id"],),
            ).fetchall()
            listing["photo_urls"] = [
                f"/media/{photo['id']}?owner={quote(owner_username, safe='')}" for photo in photos
            ]
            listing["retailer_links"] = []
            for link in item_product_links(connection, row["id"]):
                url = link["product_url"]
                if not url:
                    continue
                try:
                    parsed = urlsplit(url)
                    host = (parsed.hostname or "").lower()
                    if (host == "lowes.com" or host.endswith(".lowes.com")) and parsed.path.lower().startswith("/pd/"):
                        store, label = "lowes", "Lowe's"
                    elif (host == "homedepot.com" or host.endswith(".homedepot.com")) and parsed.path.lower().startswith("/p/"):
                        store, label = "home_depot", "Home Depot"
                    else:
                        continue
                    ItemStoreReference(store=store, product_url=url)
                except ValueError:
                    logger.warning("Skipping invalid public retailer reference for item %s", row["id"])
                    continue
                public_link = {"store": label, "url": url}
                if public_link not in listing["retailer_links"]:
                    listing["retailer_links"].append(public_link)
            result.append(listing)
    return result


def public_events(owner_username: str) -> list[dict]:
    now = utc_now()
    now_text = timestamp(now)
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT * FROM sale_events WHERE owner_username = ? AND ends_at >= ? ORDER BY starts_at",
            (owner_username, now_text),
        ).fetchall()
    events = []
    for row in rows:
        active = row["starts_at"] <= now_text <= row["ends_at"]
        events.append(
            {
                "id": row["id"],
                "title": row["title"],
                "starts_at": row["starts_at"],
                "ends_at": row["ends_at"],
                "address": row["address"] if active else None,
                "is_active": active,
                "contact_phone": row["contact_phone"],
                "contact_email": row["contact_email"],
            }
        )
    return events


def public_catalog_url(owner_username: str) -> str:
    base_url = os.environ.get("PUBLIC_CATALOG_URL", "").rstrip("/")
    if not base_url:
        return ""
    return f"{base_url}/catalog/{quote(owner_username, safe='')}"


def catalog_contact(owner_username: str) -> dict | None:
    with connect_db() as connection:
        row = connection.execute(
            "SELECT contact_phone, contact_email FROM catalog_contacts WHERE owner_username = ?",
            (owner_username,),
        ).fetchone()
    return dict(row) if row else None


@asynccontextmanager
async def lifespan(_: FastAPI):
    initialize_database()
    purge_traffic()

    async def expire_traffic() -> None:
        while True:
            await asyncio.sleep(3600)
            try:
                await asyncio.to_thread(purge_traffic)
            except sqlite3.Error:
                logger.exception("Could not remove expired catalog traffic")

    cleanup = asyncio.create_task(expire_traffic())
    try:
        yield
    finally:
        cleanup.cancel()
        with suppress(asyncio.CancelledError):
            await cleanup


app = FastAPI(
    title="Items for Sale",
    description="Private inventory management and a public garage-sale catalog.",
    version="0.1.0",
    lifespan=lifespan,
)
app.include_router(esl_router)
app.include_router(accounts_router)
app.include_router(monitoring_router)


@app.exception_handler(AdminLoginRequired)
async def redirect_to_login(_: Request, __: AdminLoginRequired) -> RedirectResponse:
    return RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)


def login_form_response(*, error: str = "", response_status: int = status.HTTP_200_OK) -> HTMLResponse:
    token = secrets.token_urlsafe(24)
    template = (Path(__file__).resolve().parent / "templates" / "login.html").read_text(encoding="utf-8")
    rendered = template.replace("__CSRF_TOKEN__", html.escape(token, quote=True))
    rendered = rendered.replace("__ERROR__", f'<p class="error" role="alert">{html.escape(error)}</p>' if error else "")
    response = HTMLResponse(rendered, status_code=response_status, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        "items_login_csrf",
        token,
        max_age=600,
        path="/login",
        secure=os.environ.get("APP_ENV", "development").lower() == "production",
        httponly=True,
        samesite="strict",
    )
    return response


@app.get("/login", response_class=HTMLResponse)
def login_page() -> HTMLResponse:
    return login_form_response()


@app.post("/login", response_class=HTMLResponse)
def login(
    request: Request,
    username: Annotated[str, Form(min_length=1, max_length=120)],
    password: Annotated[str, Form(min_length=1, max_length=1024)],
    csrf_token: Annotated[str, Form(min_length=1, max_length=120)],
) -> Response:
    csrf_cookie = request.cookies.get("items_login_csrf", "")
    if not csrf_cookie or not hmac.compare_digest(csrf_cookie, csrf_token):
        return login_form_response(error="Your sign-in form expired. Please try again.", response_status=403)

    users = configured_users()
    if not users:
        return login_form_response(
            error="Administration is disabled until an administrator account is configured.",
            response_status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    encoded_password = users.get(username, "")
    if not encoded_password or not verify_password(password, encoded_password):
        dummy_hash = hash_password("invalid-user-placeholder", salt=b"items-for-sale")
        verify_password(password, dummy_hash)
        record_failed_signin()
        return login_form_response(error="Username or password is incorrect.", response_status=401)

    token = create_session_token(username)
    response = RedirectResponse(url="/manage", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie("items_login_csrf", path="/login", samesite="strict")
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=SESSION_TTL_SECONDS,
        path="/",
        secure=os.environ.get("APP_ENV", "development").lower() == "production",
        httponly=True,
        samesite="strict",
    )
    return response


@app.post("/logout")
def logout(request: Request, _: Annotated[str, Depends(require_admin)]) -> Response:
    revoke_session(request.cookies.get(SESSION_COOKIE))
    response = RedirectResponse(url="/login", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(
        SESSION_COOKIE,
        path="/",
        secure=os.environ.get("APP_ENV", "development").lower() == "production",
        httponly=True,
        samesite="strict",
    )
    return response


@app.get("/health")
def health() -> dict[str, str]:
    with connect_db() as connection:
        connection.execute("SELECT 1")
    return {"status": "ok"}


@app.get("/api/admin/workspaces")
def list_workspaces(username: Annotated[str, Depends(require_admin)]) -> list[dict[str, str]]:
    return [{"username": owner} for owner in accessible_owners(username)]


def validate_public_owner(owner_username: str) -> str:
    if owner_username != DEFAULT_OWNER and owner_username not in configured_users():
        raise HTTPException(status_code=404, detail="Catalog not found")
    return owner_username


@app.post("/api/public/traffic", status_code=204)
def collect_catalog_traffic(event: TrafficEvent, request: Request) -> Response:
    if request.headers.get("sec-fetch-site") == "cross-site" or (
        request.headers.get("origin") and not is_same_origin_request(request)
    ):
        raise HTTPException(status_code=403, detail="A same-origin request is required")
    validate_public_owner(event.owner)
    record_traffic(event, request)
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@app.get("/api/admin/traffic")
def catalog_traffic_report(request: Request, response: Response, username: Annotated[str, Depends(require_admin)]) -> dict:
    owner = workspace_owner(username, request)
    response.headers["Cache-Control"] = "no-store"
    return traffic_report(owner)


@app.get("/api/public/items")
def list_public_items(
    owner: Annotated[str, Query(min_length=1, max_length=120)] = DEFAULT_OWNER,
    q: Annotated[str, Query(max_length=200)] = "",
    category: Annotated[str, Query(max_length=80)] = "",
    subcategory: Annotated[str, Query(max_length=80)] = "",
    finish: Annotated[str, Query(max_length=120)] = "",
) -> list[dict]:
    return public_items(validate_public_owner(owner), q, category, subcategory, finish)


@app.get("/api/public/categories")
def list_public_categories(owner: Annotated[str, Query(min_length=1, max_length=120)] = DEFAULT_OWNER) -> list[str]:
    owner = validate_public_owner(owner)
    with connect_db() as connection:
        rows = connection.execute(
            """
            SELECT DISTINCT categories.name
            FROM categories JOIN items ON items.category_id = categories.id
            WHERE items.owner_username = ?
              AND categories.owner_username = ?
              AND items.is_published = 1
              AND items.availability IN ('available', 'reserved')
              AND (items.quantity - items.reserved_quantity - items.sold_quantity) > 0
            ORDER BY categories.name COLLATE NOCASE
            """,
            (owner, owner),
        ).fetchall()
    return [row["name"] for row in rows]


@app.get("/api/public/events")
def list_public_events(owner: Annotated[str, Query(min_length=1, max_length=120)] = DEFAULT_OWNER) -> list[dict]:
    return public_events(validate_public_owner(owner))


@app.get("/media/{photo_id}")
def public_photo(photo_id: str, owner: Annotated[str, Query(min_length=1, max_length=120)] = DEFAULT_OWNER) -> Response:
    owner = validate_public_owner(owner)
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT item_photos.filename, item_photos.media_type
            FROM item_photos JOIN items ON items.id = item_photos.item_id
            WHERE item_photos.id = ?
              AND item_photos.kind = 'product'
              AND item_photos.is_public = 1
              AND items.owner_username = ?
              AND items.is_published = 1
              AND items.availability IN ('available', 'reserved')
              AND (items.quantity - items.reserved_quantity - items.sold_quantity) > 0
            """,
            (photo_id, owner),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    path = UPLOAD_DIR / row["filename"]
    try:
        content = path.read_bytes()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Photo file not found") from exc
    return Response(content, media_type=row["media_type"], headers={"X-Content-Type-Options": "nosniff"})


@app.get("/api/admin/photos/{photo_id}")
def private_photo(
    photo_id: str,
    username: Annotated[str, Depends(require_admin)],
    owner_username: Annotated[str | None, Query(alias="owner", min_length=1, max_length=120)] = None,
) -> Response:
    owner = authorized_workspace(username, owner_username or username)
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT item_photos.filename, item_photos.media_type
            FROM item_photos JOIN items ON items.id = item_photos.item_id
            WHERE item_photos.id = ? AND items.owner_username = ?
            """,
            (photo_id, owner),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    try:
        content = (UPLOAD_DIR / row["filename"]).read_bytes()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Photo file not found") from exc
    return Response(content, media_type=row["media_type"], headers={"X-Content-Type-Options": "nosniff"})


@app.get("/", response_class=HTMLResponse)
def default_catalog_page() -> str:
    return render_catalog_page(DEFAULT_OWNER, discover_all=True)


@app.get("/catalog/{owner_username:path}", response_class=HTMLResponse)
def catalog_page(owner_username: str) -> str:
    return render_catalog_page(owner_username, discover_all=False)


def render_catalog_page(owner_username: str, *, discover_all: bool) -> str:
    owner_username = validate_public_owner(owner_username)
    listings = public_items(owner_username)
    discovery_listings = [
        {**item, "owner": owner}
        for owner in (sorted(set(configured_users()) | {DEFAULT_OWNER}, key=str.casefold) if discover_all else [owner_username])
        for item in (listings if owner == owner_username else public_items(owner))
    ]
    discovery_script, discovery_content = discovery_view(discovery_listings)
    events = public_events(owner_username)
    categories = ["All categories", *sorted({item["category"] for item in listings}, key=str.casefold)]
    names = [item["name"] for item in listings]
    photo = [
        f'<img src="{html.escape(item["photo_urls"][0], quote=True)}" alt="" width="72" height="54" style="object-fit:cover;border-radius:6px">'
        if item["photo_urls"]
        else ""
        for item in listings
    ]
    contacts = []
    table_contacts = []
    label_links = []
    item_links = []
    first_contact = catalog_contact(owner_username)
    if first_contact is None:
        first_contact = next(
            (event for event in events if event["contact_phone"] or event["contact_email"]),
            None,
        )
    for item in listings:
        item_url = f"/catalog/{quote(owner_username, safe='')}#item-{quote(item['id'], safe='')}"
        item_links.append(f'<a href="{html.escape(item_url, quote=True)}">{html.escape(item["name"])}</a>')
        label_url = f"/manage?owner={quote(owner_username, safe='')}&print_item={quote(item['id'], safe='')}"
        label_links.append(
            f'<a href="{html.escape(label_url, quote=True)}" '
            'onclick="sessionStorage.setItem(\'items-for-sale-label-target\', this.search)">Print label</a>'
        )
        links = []
        table_links = []
        catalog_url = public_catalog_url(owner_username)
        message = f"Hi, I'm interested in {item['name']}."
        if catalog_url:
            message += f" Browse: {catalog_url}"
        if first_contact and first_contact["contact_phone"]:
            encoded_message = quote(message)
            phone = quote(re.sub(r"[ ().-]", "", first_contact["contact_phone"]), safe="+")
            links.append(f'<a class="contact-link" href="sms:{phone}?body={encoded_message}">Text seller</a>')
            table_links.append(f'<a data-traffic-contact="{html.escape(item["id"], quote=True)}" href="sms:{phone}?body={encoded_message}">Text</a>')
        if first_contact and first_contact["contact_email"]:
            subject = quote(f"Question about {item['name']}")
            body = quote(message)
            email = quote(first_contact["contact_email"], safe="@.+-_")
            links.append(f'<a class="contact-link contact-secondary" href="mailto:{email}?subject={subject}&amp;body={body}">Email seller</a>')
            table_links.append(f'<a data-traffic-contact="{html.escape(item["id"], quote=True)}" href="mailto:{email}?subject={subject}&amp;body={body}">Email</a>')
        contacts.append("".join(links))
        table_contacts.append(" · ".join(table_links) or "—")

    source = ColumnDataSource(
        data={
            "photo": photo,
            "name": names,
            "item_link": item_links,
            "brand": [item["brand"] for item in listings],
            "model": [item["model"] for item in listings],
            "category": [item["category"] for item in listings],
            "subcategory": [item["subcategory"] for item in listings],
            "finish": [item["finish"] for item in listings],
            "description": [item["description"] for item in listings],
            "condition": [item["condition_label"] for item in listings],
            "price": [f"${item['asking_price']:.2f}" for item in listings],
            "quantity": [str(item["available_quantity"]) for item in listings],
            "status": [item["availability_label"] for item in listings],
            "contact": table_contacts,
            "item_id": [item["id"] for item in listings],
            "label_link": label_links,
        }
    )
    filter_model = BooleanFilter(booleans=[True] * len(listings))
    view = CDSView(filter=filter_model)
    search = TextInput(title="Search items", placeholder="Try a brand, item, or model", sizing_mode="stretch_width")
    category_filter = Select(title="Category", value="All categories", options=categories, sizing_mode="stretch_width")
    subcategory_filter = Select(
        title="Subcategory", value="", options=[("", "All subcategories"), *[
            (json.dumps([category, name], ensure_ascii=False), f"{category} · {name}")
            for category, name in sorted({(item["category"], item["subcategory"]) for item in listings if item["subcategory"]})
        ]], sizing_mode="stretch_width",
    )
    finish_filter = Select(
        title="Finish", value="", options=[("", "All finishes"), *[
            (name, name) for name in sorted({item["finish"] for item in listings if item["finish"]}, key=str.casefold)
        ]], sizing_mode="stretch_width",
    )
    condition_filter = Select(
        title="Condition", value="All conditions",
        options=["All conditions", *sorted({item["condition_label"] for item in listings})],
        sizing_mode="stretch_width",
    )
    availability_filter = Select(
        title="Availability",
        value="All statuses",
        options=["All statuses", "Available", "Reserved"],
        sizing_mode="stretch_width",
    )
    callback = CustomJS(
        args={
            "source": source,
            "view": view,
            "search": search,
            "category": category_filter,
            "subcategory": subcategory_filter,
            "finish": finish_filter,
            "condition": condition_filter,
            "availability": availability_filter,
        },
        code="""
            const query = search.value_input.trim().toLowerCase();
            const selectedCategory = category.value;
            const selectedSubcategory = subcategory.value ? JSON.parse(subcategory.value) : null;
            const selectedFinish = finish.value;
            const selectedCondition = condition.value;
            const selectedAvailability = availability.value;
            const rows = source.data;
            const filter = view.filter;
            filter.booleans = rows.name.map((name, index) => {
                const categoryMatches = selectedCategory === "All categories" || rows.category[index] === selectedCategory;
                const subcategoryMatches = !selectedSubcategory || (rows.category[index] === selectedSubcategory[0] && rows.subcategory[index] === selectedSubcategory[1]);
                const finishMatches = !selectedFinish || rows.finish[index] === selectedFinish;
                const conditionMatches = selectedCondition === "All conditions" || rows.condition[index] === selectedCondition;
                const availabilityMatches = selectedAvailability === "All statuses" || rows.status[index] === selectedAvailability;
                const text = [name, rows.brand[index], rows.model[index], rows.category[index], rows.subcategory[index], rows.finish[index], rows.condition[index], rows.description[index]].join(" ").toLowerCase();
                const matches = categoryMatches && subcategoryMatches && finishMatches && conditionMatches && availabilityMatches && (!query || text.includes(query));
                const card = document.getElementById(`catalog-item-${index}`);
                if (card) card.hidden = !matches;
                return matches;
            });
            filter.change.emit();
            const count = filter.booleans.filter(Boolean).length;
            document.getElementById("results-count").textContent = `${count} ${count === 1 ? "item" : "items"}`;
            document.getElementById("no-results").hidden = count !== 0 || rows.name.length === 0;
            window.dispatchEvent(new CustomEvent("catalog-filter-change", {detail: {
                search_term: search.value_input.trim().slice(0, 200),
                result_count: count,
                filters: {
                    view: "list", category: selectedCategory === "All categories" ? "" : selectedCategory,
                    subcategory: selectedSubcategory ? selectedSubcategory[1] : "",
                    finish: selectedFinish, condition: selectedCondition === "All conditions" ? "" : selectedCondition,
                    availability: selectedAvailability === "All statuses" ? "" : selectedAvailability
                }
            }}));
        """,
    )
    search.js_on_change("value_input", callback)
    category_filter.js_on_change("value", callback)
    subcategory_filter.js_on_change("value", callback)
    finish_filter.js_on_change("value", callback)
    condition_filter.js_on_change("value", callback)
    availability_filter.js_on_change("value", callback)
    table = DataTable(
        source=source,
        view=view,
        columns=[
            TableColumn(field="photo", title="", width=90, formatter=HTMLTemplateFormatter(template="<%= value %>")),
            TableColumn(field="item_link", title="Item", width=240, formatter=HTMLTemplateFormatter(template="<%= value %>")),
            TableColumn(field="category", title="Category", width=120),
            TableColumn(field="condition", title="Condition", width=150),
            TableColumn(field="price", title="Price", width=100),
            TableColumn(field="quantity", title="Available", width=90),
            TableColumn(field="status", title="Status", width=110),
            TableColumn(field="contact", title="Contact", width=110, formatter=HTMLTemplateFormatter(template="<%= value %>")),
            TableColumn(field="label_link", title="Owner", width=100, formatter=HTMLTemplateFormatter(template="<%= value %>")),
        ],
        sizing_mode="stretch_width",
        height=460,
        index_position=None,
        autosize_mode="fit_viewport",
    )
    print_selected = Button(label="Print selected labels (owner sign-in)", button_type="default")
    print_selected.js_on_click(CustomJS(args={"source": source, "owner": owner_username}, code="""
        const selected = source.selected.indices;
        if (!selected.length) { window.alert("Select one or more items first."); return; }
        const params = new URLSearchParams();
        params.set("owner", owner);
        selected.forEach((index) => params.append("print_item", source.data.item_id[index]));
        sessionStorage.setItem("items-for-sale-label-target", params.toString());
        window.location.assign("/manage");
    """))
    script, divs = components([search, category_filter, subcategory_filter, finish_filter, condition_filter, availability_filter, table, print_selected])
    filters = "".join(f'<div class="filter-field">{component}</div>' for component in divs[:6])
    table_and_print = "".join(divs[6:])

    item_cards = []
    for index, item in enumerate(listings):
        pictures = "".join(
            f'<img src="{html.escape(url, quote=True)}" alt="{html.escape(item["name"], quote=True)} - photo {number}" loading="lazy">'
            for number, url in enumerate(item["photo_urls"], 1)
        ) or '<div class="photo-placeholder"><span aria-hidden="true">◇</span><p>No photo yet</p></div>'
        details = " · ".join(filter(None, (item["brand"], item["model"])))
        gallery_controls = (
            '<div class="gallery-controls"><button type="button" data-gallery="-1" aria-label="Previous photo">←</button>'
            f'<span>{len(item["photo_urls"])} photos</span><button type="button" data-gallery="1" aria-label="Next photo">→</button></div>'
            if len(item["photo_urls"]) > 1 else ""
        )
        retailers = "".join(
            f'<a href="{html.escape(link["url"], quote=True)}" target="_blank" rel="noopener noreferrer">'
            f'{html.escape(link["store"])} <span aria-hidden="true">↗</span></a>'
            for link in item["retailer_links"]
        )
        retail_section = (
            f'<div class="retail-links"><span>Product details at</span>{retailers}</div>'
            if retailers else ""
        )
        meta = f'<p class="item-meta">{html.escape(details)}</p>' if details else ""
        classification = " · ".join(filter(None, (item["category"], item["subcategory"])))
        finish_detail = f'<p class="availability">Finish: {html.escape(item["finish"])}</p>' if item["finish"] else ""
        item_cards.append(
            f'<article class="item-card" id="catalog-item-{index}" data-traffic-item="{html.escape(item["id"], quote=True)}" data-traffic-owner="{html.escape(owner_username, quote=True)}"><span id="item-{html.escape(item["id"], quote=True)}"></span>'
            f'<div class="photo-area"><div class="item-photos" tabindex="0" aria-label="Photos for {html.escape(item["name"], quote=True)}">{pictures}</div>{gallery_controls}</div>'
            f'<div class="card-content"><div class="card-topline"><span class="category-label">{html.escape(classification)}</span>'
            f'<span class="stock-label">{item["available_quantity"]} available</span></div>'
            f'<h3><a href="/catalog/{quote(owner_username, safe="")}#item-{quote(item["id"], safe="")}">{html.escape(item["name"])}</a></h3>'
            f'{meta}'
            f'<div class="price-row"><strong>${item["asking_price"]:.2f}</strong><span>{html.escape(item["condition_label"])}</span></div>'
            f'<p class="item-description">{html.escape(item["description"])}</p>'
            f'<p class="availability">Status: {html.escape(item["availability_label"])}</p>{finish_detail}{retail_section}'
            f'<div class="contact-actions">{contacts[index] or "<span>Contact details not provided</span>"}</div></div></article>'
        )
    item_section = "".join(item_cards) or '<p class="empty-state">No items are currently available. Please check back soon.</p>'

    event_cards = []
    for event in events:
        start = html.escape(event["starts_at"][:16].replace("T", " "))
        end = html.escape(event["ends_at"][:16].replace("T", " "))
        address = f"<p><strong>Address:</strong> {html.escape(event['address'])}</p>" if event["address"] else ""
        event_contacts = []
        catalog_url = public_catalog_url(owner_username)
        event_message = f"Hi, I'm interested in the garage sale: {event['title']}."
        if catalog_url:
            event_message += f" Browse the catalog: {catalog_url}"
        if event["contact_phone"]:
            event_contacts.append(
                f'<a href="sms:{quote(event["contact_phone"], safe="+")}?body={quote(event_message)}">Text about this sale</a>'
            )
        if event["contact_email"]:
            event_contacts.append(
                f'<a href="mailto:{quote(event["contact_email"], safe="@.+-_")}?subject={quote(event["title"])}&amp;body={quote(event_message)}">Email about this sale</a>'
            )
        contact_html = f"<p>{' · '.join(event_contacts)}</p>" if event_contacts else ""
        event_cards.append(
            f'<article class="event"><span class="event-label">{"Happening now" if event["is_active"] else "Upcoming"}</span><h3>{html.escape(event["title"])}</h3><p>{start} – {end} UTC</p>{address}{contact_html}</article>'
        )
    event_section = "".join(event_cards) or '<p class="event-empty">No upcoming sale dates yet. Browse the items below anytime.</p>'
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="theme-color" content="#183c34">
  <title>Items for Sale</title>
  {CDN.render()}
  <style>
    :root {{ color-scheme: light; font-family: ui-sans-serif, system-ui, -apple-system, "Segoe UI", sans-serif; color: #21362f; background: #f7f6f1; }}
    * {{ box-sizing: border-box; }}
    body {{ margin: 0; min-width: 0; }}
    a {{ color: inherit; }}
    button {{ font: inherit; cursor: pointer; }}
    :focus-visible {{ outline: 3px solid #d99043; outline-offset: 3px; }}
    .wrap {{ width: min(1200px, calc(100% - 40px)); margin: auto; }}
    .site-header {{ background: #183c34; color: #fff; }}
    .topbar {{ display: flex; align-items: center; justify-content: space-between; gap: 1rem; padding: 1.25rem 0; border-bottom: 1px solid #ffffff24; }}
    .brand {{ display: inline-flex; gap: .65rem; align-items: center; font-weight: 750; letter-spacing: -.03em; text-decoration: none; }}
    .brand-mark {{ display: grid; place-items: center; width: 36px; height: 36px; border-radius: 12px; color: #183c34; background: #ddbb7d; font-size: 1.25rem; }}
    .nav-links {{ display: flex; gap: 1.2rem; font-size: .85rem; font-weight: 600; }}
    .nav-links a {{ color: #e0ebe5; text-decoration: none; }}
    .hero {{ padding: clamp(2.4rem, 6vw, 5rem) 0; display: flex; justify-content: space-between; align-items: end; gap: 2rem; }}
    .eyebrow {{ color: #dfc79c; font-size: .72rem; font-weight: 750; letter-spacing: .14em; text-transform: uppercase; }}
    h1 {{ font-family: Georgia, serif; font-weight: 400; font-size: clamp(2.8rem, 7vw, 5.3rem); line-height: 1; letter-spacing: -.045em; margin: .6rem 0 1rem; max-width: 14ch; }}
    .hero p {{ color: #d3e2d9; max-width: 49ch; line-height: 1.65; margin: 0; }}
    .hero-count {{ flex: 0 0 auto; border-left: 1px solid #ffffff45; padding-left: 1.3rem; color: #d3e2d9; font-size: .85rem; }}
    .hero-count strong {{ display: block; color: white; font-family: Georgia, serif; font-size: 2rem; font-weight: 400; }}
    main {{ padding-bottom: 5rem; }}
    .section-heading {{ display: flex; align-items: end; justify-content: space-between; gap: 1rem; margin: 2.8rem 0 1.2rem; }}
    .section-heading h2 {{ font: 400 clamp(1.8rem, 4vw, 2.5rem)/1.1 Georgia, serif; letter-spacing: -.035em; margin: .3rem 0 0; }}
    .section-heading .eyebrow {{ color: #6d806e; }}
    .section-heading p {{ color: #65756d; margin: .4rem 0 0; font-size: .9rem; }}
    .events {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 260px), 1fr)); gap: .8rem; }}
    .event, .event-empty {{ margin: 0; padding: 1.15rem 1.35rem; background: #e9eee7; border-radius: 12px; line-height: 1.5; }}
    .event h3 {{ margin: .35rem 0; font-size: 1rem; }}
    .event p {{ font-size: .85rem; color: #4a6053; margin: .35rem 0; }}
    .event-label {{ color: #59715e; text-transform: uppercase; letter-spacing: .09em; font-size: .65rem; font-weight: 800; }}
    .event-empty {{ color: #617468; font-size: .9rem; }}
    .filter-bar {{ display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 1rem; padding: 1.2rem; background: white; border: 1px solid #e8e9e1; border-radius: 14px; margin-bottom: 1rem; }}
    .filter-field {{ min-width: 0; }}
    .results {{ color: #65756d; font-size: .85rem; margin: 1.3rem 0 .8rem; }}
    .item-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 320px), 1fr)); gap: 1.2rem; align-items: stretch; }}
    .item-card {{ min-width: 0; overflow: hidden; background: #fff; border: 1px solid #e8e9e1; border-radius: 16px; box-shadow: 0 8px 26px #263e300a; overflow-wrap: anywhere; }}
    [hidden] {{ display: none !important; }}
    .photo-area {{ position: relative; background: #edeee9; }}
    .item-photos {{ display: flex; overflow-x: auto; scroll-snap-type: x mandatory; scrollbar-width: thin; aspect-ratio: 4 / 3; }}
    .item-photos img {{ width: 100%; height: 100%; object-fit: contain; flex: 0 0 100%; scroll-snap-align: start; }}
    .photo-placeholder {{ flex: 0 0 100%; display: grid; place-content: center; text-align: center; color: #819087; }}
    .photo-placeholder span {{ font-size: 2.5rem; }}
    .photo-placeholder p {{ font-size: .85rem; margin: 0; }}
    .gallery-controls {{ position: absolute; bottom: .7rem; right: .7rem; display: flex; align-items: center; gap: .4rem; padding: .25rem; background: #fffffff0; border-radius: 99px; font-size: .7rem; font-weight: 650; }}
    .gallery-controls button {{ width: 36px; height: 36px; border: 0; border-radius: 50%; color: #1a4234; background: #edf2eb; font-size: 1.1rem; }}
    .card-content {{ padding: 1.2rem; }}
    .card-topline {{ display: flex; align-items: center; justify-content: space-between; gap: .5rem; font-size: .72rem; font-weight: 700; }}
    .category-label {{ text-transform: uppercase; letter-spacing: .08em; color: #748679; }}
    .stock-label {{ color: #356f49; background: #edf5eb; border-radius: 99px; padding: .35rem .65rem; white-space: nowrap; }}
    .item-card h3 {{ font: 400 1.4rem/1.2 Georgia, serif; margin: .8rem 0 .3rem; letter-spacing: -.02em; }}
    .item-meta, .availability {{ color: #78877d; font-size: .8rem; margin: .4rem 0; }}
    .price-row {{ display: flex; align-items: center; gap: .8rem; margin: 1rem 0 .6rem; }}
    .price-row strong {{ font-size: 1.45rem; letter-spacing: -.04em; }}
    .price-row span {{ color: #785d3e; background: #f6f0e5; border-radius: 99px; padding: .35rem .65rem; font-size: .72rem; font-weight: 650; }}
    .item-description {{ color: #55655b; line-height: 1.55; font-size: .88rem; white-space: pre-line; }}
    .retail-links {{ border-top: 1px solid #edf0e9; margin-top: 1rem; padding-top: .9rem; display: flex; flex-wrap: wrap; align-items: center; gap: .55rem; font-size: .8rem; }}
    .retail-links span:first-child {{ color: #7a8a7f; }}
    .retail-links a {{ color: #275b45; font-weight: 700; text-underline-offset: 3px; }}
    .contact-actions {{ display: flex; gap: .5rem; flex-wrap: wrap; margin-top: 1rem; }}
    .contact-link {{ display: inline-flex; align-items: center; justify-content: center; min-height: 44px; padding: .6rem 1rem; border-radius: 9px; background: #255741; color: white; font-size: .8rem; font-weight: 700; text-decoration: none; }}
    .contact-secondary {{ background: #edf2eb; color: #28523e; }}
    .contact-actions > span {{ color: #7b8a80; font-size: .8rem; }}
    .empty-state {{ grid-column: 1 / -1; color: #66776c; background: white; padding: 2rem; text-align: center; border-radius: 14px; }}
    .owner-tools {{ margin-top: 3rem; padding: 1rem; background: #fff; border: 1px solid #e8e9e1; border-radius: 12px; }}
    .owner-tools summary {{ min-height: 44px; cursor: pointer; font-weight: 700; color: #53665a; }}
    .table-scroll {{ max-width: 100%; overflow-x: auto; }}
    .catalog-tabs {{ display: flex; gap: .5rem; border-bottom: 1px solid #dfe7dd; margin-top: 2rem; }}
    .catalog-tabs button {{ min-height: 48px; padding: .8rem 1.2rem; border: 0; border-bottom: 3px solid transparent; background: transparent; color: #64796b; font-weight: 750; }}
    .catalog-tabs button[aria-selected="true"] {{ color: #1d513b; border-bottom-color: #b77736; }}
    .discovery-intro {{ display: flex; align-items: end; justify-content: space-between; gap: 1rem; padding: 2.5rem 0 1.5rem; }}
    .discovery-intro .eyebrow, .chart-panel .eyebrow {{ color: #8d6a41; }}
    .discovery-intro h2 {{ font: 400 clamp(2rem, 5vw, 3.4rem)/1 Georgia, serif; letter-spacing: -.04em; margin: .55rem 0; }}
    .discovery-intro p {{ color: #65756d; max-width: 60ch; line-height: 1.6; margin-bottom: 0; }}
    .discovery-stat {{ flex: 0 0 auto; display: grid; color: #627568; font-size: .8rem; }}
    .discovery-stat strong {{ font: 400 2.5rem Georgia, serif; color: #22563e; }}
    .discover-filters {{ grid-template-columns: repeat(4, minmax(0, 1fr)); }}
    .discover-filters .filter-field:last-child {{ grid-column: 1 / -1; }}
    .chart-panel {{ padding: clamp(1rem, 3vw, 2rem); background: white; border: 1px solid #e8e9e1; border-radius: 16px; overflow: hidden; }}
    .chart-heading {{ display: flex; justify-content: space-between; align-items: end; gap: 1rem; }}
    .chart-heading h3, .discover-results h3 {{ font: 400 1.6rem Georgia, serif; margin: .4rem 0; }}
    .chart-heading p, .savings-note {{ color: #728278; font-size: .8rem; line-height: 1.5; }}
    .savings-note {{ border-top: 1px solid #edf0e9; padding-top: .8rem; margin-bottom: 0; }}
    .discover-results {{ display: flex; justify-content: space-between; align-items: baseline; margin: 2rem 0 1rem; }}
    .discover-results p {{ color: #687b6e; font-size: .85rem; }}
    .discover-grid {{ display: grid; grid-template-columns: repeat(auto-fill, minmax(min(100%, 240px), 1fr)); gap: 1rem; }}
    .discover-card {{ min-width: 0; overflow: hidden; background: white; border: 2px solid transparent; border-radius: 14px; box-shadow: 0 8px 26px #263e300d; overflow-wrap: anywhere; }}
    .discover-card.is-selected {{ border-color: #bc813c; box-shadow: 0 0 0 4px #dca76535; }}
    .discover-image {{ display: block; background: #e9eee7; aspect-ratio: 4 / 3; }}
    .discover-image img {{ width: 100%; height: 100%; object-fit: contain; }}
    .discover-placeholder {{ display: grid; height: 100%; place-items: center; color: #9bab9d; font-size: 3rem; }}
    .discover-content {{ padding: 1rem; }}
    .discover-content h3 {{ font: 400 1.25rem/1.2 Georgia, serif; margin: .6rem 0; }}
    .discover-content h3 a {{ text-decoration: none; }}
    .discover-content p, .discover-bottom span {{ color: #78877d; font-size: .8rem; }}
    .discover-bottom {{ display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: .5rem; margin: 1rem 0; }}
    .discover-bottom strong {{ font-size: 1.25rem; color: #22563e; }}
    .discover-link {{ display: inline-flex; min-height: 44px; align-items: center; color: #285d43; font-size: .8rem; font-weight: 700; }}
    footer {{ border-top: 1px solid #e3e7df; padding: 1.5rem 0; color: #78867d; font-size: .8rem; }}
    @media (max-width: 750px) {{
      .filter-bar {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .filter-field:first-child {{ grid-column: 1 / -1; }}
      .hero {{ align-items: start; }} .hero-count {{ display: none; }}
      .discover-filters {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .discovery-stat {{ display: none; }} .chart-heading {{ display: block; }}
    }}
    @media (max-width: 450px) {{ .wrap {{ width: calc(100% - 28px); }} .nav-links {{ gap: .7rem; font-size: .75rem; }} .filter-bar {{ gap: .7rem; }} }}
  </style>
</head>
<body>
  <header class="site-header"><div class="wrap">
    <div class="topbar"><a class="brand" href="#"><span class="brand-mark" aria-hidden="true">◇</span> Items for Sale</a>
      <nav class="nav-links" aria-label="Catalog navigation"><a href="#browse">Browse items</a><a href="#sale-dates">Sale dates</a><a href="/manage">Owner sign in</a></nav></div>
    <div class="hero"><div><span class="eyebrow">Good finds, close to home</span><h1>Something good is waiting.</h1>
      <p>Browse local finds, explore the details, and get in touch about the items you love.</p></div>
      <div class="hero-count"><strong>{len(listings)}</strong> items to discover</div></div>
  </div></header>
  <main class="wrap">
    <div class="catalog-tabs" role="tablist" aria-label="Catalog views">
      <button type="button" role="tab" id="tab-list" aria-selected="true" aria-controls="panel-list" tabindex="0">Item list</button>
      <button type="button" role="tab" id="tab-discover" aria-selected="false" aria-controls="panel-discover" tabindex="-1">Discover visually</button>
    </div>
    <div id="panel-list" role="tabpanel" aria-labelledby="tab-list">
    <section id="browse"><div class="section-heading"><div><span class="eyebrow">The collection</span><h2>Find your next favorite</h2><p>Each listing shows its condition and asking price.</p></div></div>
      <div class="filter-bar">{filters}</div>
      <p class="results" id="results-count" aria-live="polite">{len(listings)} {"item" if len(listings) == 1 else "items"}</p>
      <p class="empty-state" id="no-results" hidden>No items match those filters. Try a different search or category.</p>
      <div class="item-grid">{item_section}</div>
      <details class="owner-tools" id="owner-tools"><summary>Table view &amp; owner label tools</summary><div class="table-scroll">{table_and_print}</div></details>
    </section>
    <section id="sale-dates"><div class="section-heading"><div><span class="eyebrow">Come say hello</span><h2>Garage-sale dates</h2><p>Addresses are shown during active sales.</p></div></div><div class="events">{event_section}</div></section>
    </div>
    <section id="panel-discover" role="tabpanel" aria-labelledby="tab-discover" hidden>{discovery_content}</section>
  </main>
  <footer><div class="wrap">Local finds, thoughtfully listed. Availability and prices may change.
    This site records visits, item views, searches, filters, contact clicks, IP addresses, referring sites, and ad-source labels for 90 days. Location is not collected.</div></footer>
  {script}
  {discovery_script}
  <script id="catalog-traffic" data-owner="{html.escape(owner_username, quote=True)}">
    const trafficOwner = document.getElementById("catalog-traffic").dataset.owner;
    function recordTraffic(event) {{
      fetch("/api/public/traffic", {{
        method: "POST", headers: {{"Content-Type": "application/json"}},
        credentials: "omit", keepalive: true, body: JSON.stringify(event)
      }}).then((response) => {{
        if (!response.ok) console.warn("Catalog traffic could not be recorded:", response.status);
      }}).catch((error) => console.warn("Catalog traffic could not be recorded:", error));
    }}
    const campaignSource = new URLSearchParams(location.search).get("utm_source") || "";
    recordTraffic({{owner: trafficOwner, event_type: "page_view", referrer: document.referrer.slice(0, 2048), campaign_source: campaignSource.slice(0, 120)}});
    let trafficFilterTimer;
    window.addEventListener("catalog-filter-change", (event) => {{
      clearTimeout(trafficFilterTimer);
      const details = event.detail;
      trafficFilterTimer = setTimeout(() => recordTraffic({{
        owner: trafficOwner, event_type: details.search_term ? "search" : "filter",
        search_term: details.search_term, filters: details.filters, result_count: details.result_count
      }}), 1000);
    }});
    if ("IntersectionObserver" in window) {{
      const seenItems = new Set();
      const itemObserver = new IntersectionObserver((entries) => {{
        for (const entry of entries) {{
          if (!entry.isIntersecting || document.visibilityState !== "visible") continue;
          const card = entry.target;
          const key = `${{card.dataset.trafficOwner}}:${{card.dataset.trafficItem}}`;
          if (!seenItems.has(key)) {{
            seenItems.add(key);
            recordTraffic({{owner: card.dataset.trafficOwner, event_type: "item_view", item_id: card.dataset.trafficItem}});
          }}
          itemObserver.unobserve(card);
        }}
      }}, {{threshold: 0.1}});
      document.querySelectorAll("[data-traffic-item]").forEach((card) => itemObserver.observe(card));
      document.addEventListener("visibilitychange", () => {{
        if (document.visibilityState === "visible")
          document.querySelectorAll("[data-traffic-item]").forEach((card) => itemObserver.observe(card));
      }});
    }} else console.warn("Item views cannot be recorded in this browser.");
    const tabs = Array.from(document.querySelectorAll('[role="tab"]'));
    function activateTab(tab) {{
      if (tab.getAttribute("aria-selected") !== "true")
        recordTraffic({{owner: trafficOwner, event_type: "tab_view", filters: {{view: tab.id === "tab-list" ? "list" : "discovery"}}}});
      tabs.forEach((current) => {{
        const active = current === tab;
        current.setAttribute("aria-selected", String(active));
        current.tabIndex = active ? 0 : -1;
        document.getElementById(current.getAttribute("aria-controls")).hidden = !active;
      }});
      requestAnimationFrame(() => window.dispatchEvent(new Event("resize")));
    }}
    tabs.forEach((tab, index) => {{
      tab.addEventListener("click", () => activateTab(tab));
      tab.addEventListener("keydown", (event) => {{
        if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(event.key)) return;
        event.preventDefault();
        const next = event.key === "Home" ? 0 : event.key === "End" ? tabs.length - 1 :
          (index + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length;
        tabs[next].focus();
        activateTab(tabs[next]);
      }});
    }});
    document.querySelectorAll('.nav-links a[href^="#"]').forEach((link) => {{
      link.addEventListener("click", () => activateTab(tabs[0]));
    }});
    document.addEventListener("click", (event) => {{
      const contact = event.target.closest(".item-card .contact-link, [data-traffic-contact]");
      if (contact) {{
        const card = contact.closest("[data-traffic-item]");
        recordTraffic({{owner: card ? card.dataset.trafficOwner : trafficOwner, event_type: "contact_click",
          item_id: card ? card.dataset.trafficItem : contact.dataset.trafficContact}});
      }}
      const itemLink = event.target.closest("#panel-discover a[href]");
      if (itemLink && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.altKey &&
          new URL(itemLink.href).pathname === window.location.pathname) {{
        event.preventDefault();
        window.location.href = itemLink.href;
        window.location.reload();
        return;
      }}
      const button = event.target.closest("[data-gallery]");
      if (!button) return;
      const gallery = button.closest(".photo-area").querySelector(".item-photos");
      gallery.scrollBy({{left: Number(button.dataset.gallery) * gallery.clientWidth, behavior: "smooth"}});
    }});
    document.getElementById("owner-tools").addEventListener("toggle", () => window.dispatchEvent(new Event("resize")));
  </script>
</body>
</html>"""


@app.get("/manage", response_class=HTMLResponse)
def management_page(_: Annotated[str, Depends(require_admin)]) -> HTMLResponse:
    template = Path(__file__).resolve().parent / "templates" / "admin.html"
    return HTMLResponse(template.read_text(encoding="utf-8"))


@app.get("/api/admin/intakes")
def list_intakes(request: Request, username: Annotated[str, Depends(require_admin)]) -> list[dict]:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT id FROM assisted_intakes WHERE owner_username = ? AND expires_at > ? ORDER BY created_at DESC",
            (owner, int(time.time())),
        ).fetchall()
        return [intake_record(connection, row["id"], owner) for row in rows]


@app.get("/api/admin/intake-providers")
def list_intake_providers(_: Annotated[str, Depends(require_admin)]) -> list[dict[str, str | bool]]:
    return provider_statuses()


@app.get("/api/admin/backups/status")
def backup_status(_: Annotated[str, Depends(require_admin)]) -> dict[str, str | bool]:
    try:
        backup_dir = configured_backup_directory()
    except ValueError:
        return {
            "configured": True,
            "available": False,
            "detail": "The configured backup directory must be outside the database and photo directories.",
        }
    if backup_dir is None:
        return {
            "configured": False,
            "available": False,
            "detail": "Set INVENTORY_BACKUP_DIR to enable backups to a USB drive attached to this server.",
        }
    if not backup_dir.is_dir():
        return {
            "configured": True,
            "available": False,
            "detail": "The configured server backup directory is not mounted or available.",
        }
    if not os.access(backup_dir, os.W_OK):
        return {
            "configured": True,
            "available": False,
            "detail": "The configured server backup directory is not writable by the app.",
        }
    return {
        "configured": True,
        "available": True,
        "detail": "Server backup directory is mounted and writable.",
    }


def system_update_enabled() -> bool:
    return (
        SYSTEM_UPDATE_SUPPORTED
        and SYSTEM_UPDATE_HELPER.is_file()
        and SYSTEM_UPDATE_SUDO.is_file()
    )


def system_update_status(username: str) -> dict[str, str | bool]:
    allowed = username == DEFAULT_OWNER
    if not allowed:
        return {
            "enabled": False,
            "allowed": False,
            "state": "unavailable",
            "message": "Only the primary owner can update the server.",
        }
    if not system_update_enabled():
        return {
            "enabled": False,
            "allowed": True,
            "state": "unavailable",
            "message": "Server updates are available only on the configured Raspberry Pi.",
        }
    try:
        status_data = json.loads(SYSTEM_UPDATE_STATUS.read_text(encoding="utf-8"))
    except FileNotFoundError:
        status_data = {"state": "idle", "message": "Ready to check GitHub for an update."}
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not read the server update status.",
        ) from exc
    if not isinstance(status_data, dict):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The server update status is invalid.",
        )
    state = status_data.get("state")
    if (
        not isinstance(state, str)
        or state not in {"idle", "updating", "updated", "no_updates", "failed"}
        or not isinstance(status_data.get("message", ""), str)
        or not isinstance(status_data.get("updated_at", ""), str)
        or not isinstance(status_data.get("commit", ""), str)
    ):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The server update status is invalid.",
        )
    return {
        "enabled": True,
        "allowed": True,
        "state": state,
        "message": status_data.get("message", ""),
        "updated_at": status_data.get("updated_at", ""),
        "commit": status_data.get("commit", ""),
    }


@app.get("/api/admin/system/update")
def get_system_update_status(
    username: Annotated[str, Depends(require_admin)],
) -> dict[str, str | bool]:
    return system_update_status(username)


@app.post("/api/admin/system/update", status_code=status.HTTP_202_ACCEPTED)
def start_system_update(
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict[str, str]:
    if not is_same_origin_request(request):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="A same-origin request is required.")
    if username != DEFAULT_OWNER:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only the primary owner can update the server.")
    if not system_update_enabled():
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Server updates are not configured on this machine.",
        )
    try:
        result = subprocess.run(
            [
                str(SYSTEM_UPDATE_SUDO),
                "-n",
                "/usr/bin/systemctl",
                "start",
                "--no-block",
                SYSTEM_UPDATE_SERVICE,
            ],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.exception("Could not start the system updater")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not start the server updater. Check the systemd and sudoers setup.",
        ) from exc
    if result.returncode != 0:
        logger.error("Could not start the system updater: exit code %s", result.returncode)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not start the server updater. Check the systemd and sudoers setup.",
        )
    return {"state": "updating", "message": "The server is checking GitHub and will restart if it finds an update."}


def _remove_temporary_backup(path: str) -> None:
    Path(path).unlink(missing_ok=True)


@app.get("/api/admin/backups/download")
def download_backup(
    username: Annotated[str, Depends(require_admin)],
    owner_username: Annotated[str | None, Query(alias="owner", min_length=1, max_length=120)] = None,
) -> FileResponse:
    owner_username = owner_username or username
    if owner_username not in accessible_owners(username):
        raise HTTPException(status_code=404, detail="Workspace not found")
    file_descriptor, filename = tempfile.mkstemp(prefix="items-for-sale-backup-", suffix=".zip")
    os.close(file_descriptor)
    try:
        create_inventory_backup(Path(filename), owner_username=owner_username)
    except (OSError, sqlite3.Error) as exc:
        _remove_temporary_backup(filename)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not create backup: {exc}",
        ) from exc
    download_name = f"items-for-sale-{owner_username}-backup-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.zip"
    return FileResponse(
        filename,
        media_type="application/zip",
        filename=download_name,
        background=BackgroundTask(_remove_temporary_backup, filename),
    )


@app.post("/api/admin/backups/server")
def create_server_backup(
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict[str, str]:
    owner = workspace_owner(username, request)
    try:
        backup_dir = configured_backup_directory()
        if backup_dir is None:
            raise ValueError("Set INVENTORY_BACKUP_DIR before saving a backup to the server.")
        destination = save_server_backup(backup_dir, owner_username=owner)
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Could not save server backup: {exc}",
        ) from exc
    return {"filename": destination.name}


@app.post("/api/admin/intakes", status_code=status.HTTP_201_CREATED)
def create_intake(
    intake: IntakeCreate,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    intake_id = str(uuid.uuid4())
    created = utc_now()
    expires = int(time.time()) + 48 * 60 * 60
    with connect_db() as connection:
        connection.execute(
            """
            INSERT INTO assisted_intakes(
                id, owner_username, barcode, manufacturer_part_number,
                lowes_product_number, home_depot_product_number, created_at, expires_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                intake_id,
                owner,
                intake.barcode,
                intake.manufacturer_part_number,
                intake.lowes_product_number,
                intake.home_depot_product_number,
                timestamp(created),
                expires,
            ),
        )
        return intake_record(connection, intake_id, owner)


@app.get("/api/admin/intakes/{intake_id}")
def get_intake(
    intake_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        return intake_record(connection, intake_id, owner)


@app.patch("/api/admin/intakes/{intake_id}")
def update_intake(
    intake_id: str,
    update: IntakeUpdate,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    changes = update.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Provide an identifier to update")
    with connect_db() as connection:
        existing = intake_record(connection, intake_id, owner)
        barcode = changes.get("barcode", existing["barcode"])
        manufacturer_part_number = changes.get(
            "manufacturer_part_number", existing["manufacturer_part_number"]
        )
        lowes_product_number = changes.get("lowes_product_number", existing["lowes_product_number"])
        home_depot_product_number = changes.get(
            "home_depot_product_number", existing["home_depot_product_number"]
        )
        if None in (barcode, manufacturer_part_number, lowes_product_number, home_depot_product_number):
            raise HTTPException(status_code=422, detail="Intake identifiers cannot be null")
        connection.execute(
            """
            UPDATE assisted_intakes
            SET barcode = ?, manufacturer_part_number = ?, lowes_product_number = ?, home_depot_product_number = ?
            WHERE id = ? AND owner_username = ?
            """,
            (
                barcode,
                manufacturer_part_number,
                lowes_product_number,
                home_depot_product_number,
                intake_id,
                owner,
            ),
        )
        return intake_record(connection, intake_id, owner)


@app.delete("/api/admin/intakes/{intake_id}", status_code=status.HTTP_204_NO_CONTENT)
def discard_intake(
    intake_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> Response:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        photos = connection.execute(
            """
            SELECT assisted_intake_photos.filename FROM assisted_intake_photos
            JOIN assisted_intakes ON assisted_intakes.id = assisted_intake_photos.intake_id
            WHERE intake_id = ? AND assisted_intakes.owner_username = ?
            """,
            (intake_id, owner),
        ).fetchall()
        result = connection.execute(
            "DELETE FROM assisted_intakes WHERE id = ? AND owner_username = ?", (intake_id, owner)
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Intake not found")
    for photo in photos:
        (INTAKE_UPLOAD_DIR / photo["filename"]).unlink(missing_ok=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/admin/intakes/{intake_id}/photos", status_code=status.HTTP_201_CREATED)
async def upload_intake_photo(
    intake_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
    file: Annotated[UploadFile, File()],
    kind: Annotated[PhotoKind, Form()],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    payload = await read_valid_image(file)
    if file.content_type is None:
        raise HTTPException(status_code=415, detail="Upload a JPEG, PNG, or WebP image")
    INTAKE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    photo_id = str(uuid.uuid4())
    extension = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[file.content_type]
    filename = f"{photo_id}{extension}"
    destination = INTAKE_UPLOAD_DIR / filename
    with connect_db() as connection:
        intake_record(connection, intake_id, owner)
        destination.write_bytes(payload)
        try:
            connection.execute(
                """
                INSERT INTO assisted_intake_photos(id, intake_id, kind, filename, media_type, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (photo_id, intake_id, kind, filename, file.content_type, timestamp()),
            )
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    return {
        "id": photo_id,
        "intake_id": intake_id,
        "kind": kind,
        "media_type": file.content_type,
        "url": f"/api/admin/intakes/{intake_id}/photos/{photo_id}",
    }


@app.get("/api/admin/intakes/{intake_id}/photos/{photo_id}")
def get_intake_photo(
    intake_id: str,
    photo_id: str,
    username: Annotated[str, Depends(require_admin)],
    owner_username: Annotated[str | None, Query(alias="owner", min_length=1, max_length=120)] = None,
) -> Response:
    purge_expired_intakes()
    owner = authorized_workspace(username, owner_username or username)
    with connect_db() as connection:
        photo = connection.execute(
            """
            SELECT assisted_intake_photos.filename, assisted_intake_photos.media_type
            FROM assisted_intake_photos
            JOIN assisted_intakes ON assisted_intakes.id = assisted_intake_photos.intake_id
            WHERE assisted_intake_photos.id = ? AND assisted_intake_photos.intake_id = ?
              AND assisted_intakes.owner_username = ?
            """,
            (photo_id, intake_id, owner),
        ).fetchone()
        if photo is None:
            raise HTTPException(status_code=404, detail="Intake photo not found")
    try:
        content = (INTAKE_UPLOAD_DIR / photo["filename"]).read_bytes()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Intake photo file not found") from exc
    return Response(content, media_type=photo["media_type"], headers={"X-Content-Type-Options": "nosniff"})


@app.post("/api/admin/intakes/{intake_id}/photos/{photo_id}/orange-sticker")
def scan_intake_orange_sticker(
    intake_id: str,
    photo_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        intake_record(connection, intake_id, owner)
        photo = connection.execute(
            "SELECT filename FROM assisted_intake_photos WHERE intake_id = ? AND id = ?",
            (intake_id, photo_id),
        ).fetchone()
        if photo is None:
            raise HTTPException(status_code=404, detail="Intake photo not found")
    try:
        data = (INTAKE_UPLOAD_DIR / photo["filename"]).read_bytes()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Intake photo file not found") from exc
    try:
        return scan_orange_sticker(data)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/admin/intakes/{intake_id}/lookup")
def lookup_intake(
    intake_id: str,
    lookup: IntakeLookup,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, request)
    retrieved_at = timestamp()
    with connect_db() as connection:
        intake = intake_record(connection, intake_id, owner)
        has_identifier = bool(intake["barcode"] or intake["manufacturer_part_number"])
        if lookup.photo_ids and lookup.method not in {
            "vision_gemini",
            "vision_openai",
            "vision_groqcloud",
            "barcode_local",
        }:
            raise HTTPException(status_code=422, detail="This provider method does not accept photos.")
        if lookup.method in {"vision_gemini", "vision_openai", "vision_groqcloud"} and not lookup.photo_ids:
            raise HTTPException(status_code=422, detail="Select at least one photo before a vision run")
        if lookup.method == "vision_groqcloud" and len(lookup.photo_ids) > 3:
            raise HTTPException(status_code=422, detail="Select no more than 3 photos for a GroqCloud vision run")
        if lookup.method in {"upcitemdb", "upcdatabase", "ebay_active"} and not has_identifier:
            raise HTTPException(
                status_code=422,
                detail="Enter a barcode or manufacturer part number before this lookup",
            )

        selected_photos: list[tuple[str, bytes, str]] = []
        if lookup.photo_ids:
            if len(set(lookup.photo_ids)) != len(lookup.photo_ids):
                raise HTTPException(status_code=422, detail="A photo can only be selected once per provider run")
            placeholders = ",".join("?" for _ in lookup.photo_ids)
            photo_rows = connection.execute(
                f"""
                SELECT id, kind, filename, media_type
                FROM assisted_intake_photos
                WHERE intake_id = ? AND id IN ({placeholders})
                """,
                [intake_id, *lookup.photo_ids],
            ).fetchall()
            if len(photo_rows) != len(lookup.photo_ids):
                raise HTTPException(status_code=422, detail="A selected photo does not belong to this intake")
            for photo in photo_rows:
                try:
                    photo_bytes = (INTAKE_UPLOAD_DIR / photo["filename"]).read_bytes()
                except FileNotFoundError as exc:
                    raise HTTPException(status_code=404, detail="A selected intake photo file is missing") from exc
                selected_photos.append((photo["kind"], photo_bytes, photo["media_type"]))

        try:
            generated_candidates = run_provider(
                lookup.method,
                barcode=intake["barcode"],
                manufacturer_part_number=intake["manufacturer_part_number"],
                photos=selected_photos,
            )
        except ProviderError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        for candidate in generated_candidates:
            candidate["id"] = str(uuid.uuid4())
            connection.execute(
                """
                INSERT INTO intake_candidates(
                    id, intake_id, source_name, source_type, fields_json, evidence_json, retrieved_at, is_fixture
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    candidate["id"],
                    intake_id,
                    candidate["source_name"],
                    candidate["source_type"],
                    json.dumps(
                        {
                            **candidate["fields"],
                            **({"_match_notes": candidate["match_notes"]} if candidate.get("match_notes") else {}),
                        }
                    ),
                    json.dumps(candidate["price_evidence"]),
                    retrieved_at,
                    0,
                ),
            )
        return intake_record(connection, intake_id, owner)


@app.post("/api/admin/intakes/{intake_id}/create-draft", status_code=status.HTTP_201_CREATED)
def create_draft_from_intake(
    intake_id: str,
    request: IntakeFinalize,
    http_request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    purge_expired_intakes()
    owner = workspace_owner(username, http_request)
    allowed_fields = {
        "name",
        "brand",
        "model",
        "manufacturer_part_number",
        "barcode",
        "category",
        "description",
    }
    if not set(request.selected_field_sources).issubset(allowed_fields):
        raise HTTPException(status_code=422, detail="Unsupported field in selected sources")
    if len(set(request.selected_evidence_ids)) != len(request.selected_evidence_ids):
        raise HTTPException(status_code=422, detail="Price evidence may only be selected once")

    copied_files: list[Path] = []
    staged_files: list[Path] = []
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    try:
        with connect_db() as connection:
            intake = intake_record(connection, intake_id, owner)
            candidate_ids = set(request.selected_field_sources.values())
            selected_candidates: dict[str, sqlite3.Row] = {}
            for candidate_id in candidate_ids:
                candidate = connection.execute(
                    """
                    SELECT id, source_name, source_type, fields_json, evidence_json, retrieved_at
                    FROM intake_candidates WHERE id = ? AND intake_id = ?
                    """,
                    (candidate_id, intake_id),
                ).fetchone()
                if candidate is None:
                    raise HTTPException(status_code=422, detail="Selected result does not belong to this intake")
                selected_candidates[candidate_id] = candidate

            for field_name, candidate_id in request.selected_field_sources.items():
                fields = json.loads(selected_candidates[candidate_id]["fields_json"])
                if field_name not in fields:
                    raise HTTPException(status_code=422, detail=f"Selected result does not contain {field_name}")

            evidence_by_id: dict[str, tuple[sqlite3.Row, dict]] = {}
            all_candidates = connection.execute(
                """
                SELECT id, source_name, source_type, fields_json, evidence_json, retrieved_at
                FROM intake_candidates WHERE intake_id = ?
                """,
                (intake_id,),
            ).fetchall()
            for candidate in all_candidates:
                for evidence in json.loads(candidate["evidence_json"]):
                    evidence_by_id[evidence["id"]] = (candidate, evidence)
            for evidence_id in request.selected_evidence_ids:
                if evidence_id not in evidence_by_id:
                    raise HTTPException(status_code=422, detail="Selected price evidence does not belong to this intake")

            item_id, _ = insert_inventory_item(connection, request.item, owner, is_published=False)
            for store in ("lowes", "home_depot"):
                product_number = intake[f"{store}_product_number"]
                if product_number:
                    connection.execute(
                        """
                        INSERT INTO item_product_links(id, item_id, store, identifier, product_url, product_number, created_at)
                        VALUES (?, ?, ?, '', '', ?, ?)
                        """,
                        (str(uuid.uuid4()), item_id, store, product_number, timestamp()),
                    )
            for field_name, candidate_id in request.selected_field_sources.items():
                candidate = selected_candidates[candidate_id]
                source_value = json.loads(candidate["fields_json"])[field_name]
                connection.execute(
                    """
                    INSERT INTO item_identification_sources(
                        id, item_id, field_name, source_name, source_type, source_value, retrieved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        item_id,
                        field_name,
                        candidate["source_name"],
                        candidate["source_type"],
                        str(source_value),
                        candidate["retrieved_at"],
                    ),
                )

            for evidence_id in request.selected_evidence_ids:
                candidate, evidence = evidence_by_id[evidence_id]
                amount = Decimal(evidence["amount"])
                connection.execute(
                    """
                    INSERT INTO item_price_evidence(
                        id, item_id, evidence_type, title, source_name, product_url,
                        amount_cents, currency, retrieved_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        evidence_id,
                        item_id,
                        evidence["evidence_type"],
                        evidence["title"],
                        candidate["source_name"],
                        evidence.get("product_url", ""),
                        price_to_cents(amount),
                        evidence.get("currency", "USD"),
                        candidate["retrieved_at"],
                    ),
                )

            seen_product_links: set[tuple[str, str]] = set()
            for product_link in request.selected_product_links:
                key = (product_link.store, product_link.identifier.casefold())
                if key in seen_product_links:
                    raise HTTPException(status_code=422, detail="A retailer link may only be selected once per identifier")
                seen_product_links.add(key)
                connection.execute(
                    """
                    INSERT INTO item_product_links(id, item_id, store, identifier, product_url, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        item_id,
                        product_link.store,
                        product_link.identifier,
                        product_link.product_url,
                        timestamp(),
                    ),
                )

            staged_photos = connection.execute(
                "SELECT id, kind, filename, media_type FROM assisted_intake_photos WHERE intake_id = ?",
                (intake_id,),
            ).fetchall()
            for photo in staged_photos:
                source = INTAKE_UPLOAD_DIR / photo["filename"]
                if not source.is_file():
                    raise HTTPException(status_code=404, detail="A staged intake photo is missing")
                suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[photo["media_type"]]
                filename = f"{photo['id']}{suffix}"
                destination = UPLOAD_DIR / filename
                shutil.copyfile(source, destination)
                copied_files.append(destination)
                staged_files.append(source)
                connection.execute(
                    """
                    INSERT INTO item_photos(id, item_id, kind, filename, media_type, is_public, created_at)
                    VALUES (?, ?, ?, ?, ?, 0, ?)
                    """,
                    (photo["id"], item_id, photo["kind"], filename, photo["media_type"], timestamp()),
                )
            connection.execute("DELETE FROM assisted_intakes WHERE id = ?", (intake_id,))
    except Exception:
        for path in copied_files:
            path.unlink(missing_ok=True)
        raise

    for path in staged_files:
        path.unlink(missing_ok=True)
    with connect_db() as connection:
        item_result = item_record(fetch_item(connection, item_id, owner), include_private=True)
        item_result["product_links"] = item_product_links(connection, item_id)
        item_result["photos"] = [
            {
                "id": row["id"],
                "kind": row["kind"],
                "is_public": bool(row["is_public"]),
                "media_type": row["media_type"],
                "created_at": row["created_at"],
            }
            for row in connection.execute(
                "SELECT id, kind, is_public, media_type, created_at FROM item_photos WHERE item_id = ?",
                (item_id,),
            ).fetchall()
        ]
        item_result["price_evidence"] = [
            {
                "id": row["id"],
                "evidence_type": row["evidence_type"],
                "title": row["title"],
                "source_name": row["source_name"],
                "product_url": row["product_url"],
                "amount": money_from_cents(row["amount_cents"]),
                "currency": row["currency"],
                "retrieved_at": row["retrieved_at"],
            }
            for row in connection.execute(
                "SELECT * FROM item_price_evidence WHERE item_id = ?",
                (item_id,),
            ).fetchall()
        ]
    return item_result


@app.get("/api/admin/items")
def list_admin_items(
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> list[dict]:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        rows = connection.execute(
            """
            SELECT items.*, categories.name AS category, item_labels.item_number
            FROM items JOIN categories ON categories.id = items.category_id
            JOIN item_labels ON item_labels.item_id = items.id
            WHERE items.owner_username = ? AND categories.owner_username = ?
            ORDER BY items.updated_at DESC
            """,
            (owner, owner),
        ).fetchall()
        result = [item_record(row, include_private=True) for row in rows]
        for record in result:
            record["product_links"] = item_product_links(connection, record["id"])
            photos = connection.execute(
                """
                SELECT id, kind, is_public, media_type, created_at
                FROM item_photos WHERE item_id = ? ORDER BY created_at
                """,
                (record["id"],),
            ).fetchall()
            record["photos"] = [
                {
                    "id": photo["id"],
                    "kind": photo["kind"],
                    "is_public": bool(photo["is_public"]),
                    "media_type": photo["media_type"],
                    "created_at": photo["created_at"],
                }
                for photo in photos
            ]
            evidence = connection.execute(
                "SELECT * FROM item_price_evidence WHERE item_id = ? ORDER BY retrieved_at DESC",
                (record["id"],),
            ).fetchall()
            record["price_evidence"] = [
                {
                    "id": row["id"],
                    "evidence_type": row["evidence_type"],
                    "title": row["title"],
                    "source_name": row["source_name"],
                    "product_url": row["product_url"],
                    "amount": money_from_cents(row["amount_cents"]),
                    "currency": row["currency"],
                    "retrieved_at": row["retrieved_at"],
                }
                for row in evidence
            ]
            identification = connection.execute(
                """
                SELECT field_name, source_name, source_value, retrieved_at
                FROM item_identification_sources WHERE item_id = ?
                ORDER BY field_name
                """,
                (record["id"],),
            ).fetchall()
            record["identification_sources"] = [
                {
                    "field_name": row["field_name"],
                    "source_name": row["source_name"],
                    "source_value": row["source_value"],
                    "retrieved_at": row["retrieved_at"],
                }
                for row in identification
            ]
    return result


def lookup_label(connection: sqlite3.Connection, item_number: str, owner: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT items.id FROM items JOIN item_labels ON item_labels.item_id = items.id "
        "WHERE item_labels.item_number = ? AND items.owner_username = ?",
        (item_number.strip().upper(), owner),
    ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Inventory label not found in this workspace")
    return fetch_item(connection, row["id"], owner)


@app.post("/api/admin/labels/print")
def print_labels(
    selection: LabelSelection, request: Request, username: Annotated[str, Depends(require_admin)]
) -> list[dict]:
    owner = workspace_owner(username, request)
    if len(set(selection.item_ids)) != len(selection.item_ids):
        raise HTTPException(status_code=422, detail="Select each listing only once")
    labels = []
    with connect_db() as connection:
        for item_id in selection.item_ids:
            row = fetch_item(connection, item_id, owner)
            barcode = zxingcpp.write_barcode(
                zxingcpp.BarcodeFormat.QRCode, row["item_number"], 256, 256, quiet_zone=4
            )
            image = Image.fromarray(barcode)
            output = io.BytesIO()
            image.save(output, format="PNG")
            labels.append({
                "id": item_id,
                "item_number": row["item_number"],
                "name": row["name"],
                "price": money_from_cents(row["asking_price_cents"]),
                "remaining_quantity": row["quantity"] - row["sold_quantity"],
                "updated_at": row["updated_at"],
                "image": base64.b64encode(output.getvalue()).decode("ascii"),
            })
    return labels


@app.post("/api/admin/labels/confirm")
def confirm_printed_labels(
    selection: PrintedLabels, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace_owner(username, request)
    if len({item.id for item in selection.items}) != len(selection.items):
        raise HTTPException(status_code=422, detail="Select each listing only once")
    confirmed, changed = [], []
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        for item in selection.items:
            row = fetch_item(connection, item.id, owner)
            if row["updated_at"] != item.updated_at:
                changed.append(item.id)
            else:
                connection.execute(
                    "UPDATE items SET label_printed_version = ? WHERE id = ? AND owner_username = ?",
                    (item.updated_at, item.id, owner),
                )
                confirmed.append(item.id)
    return {"confirmed": confirmed, "changed": changed}


@app.post("/api/admin/labels/lookup")
def find_label(
    lookup: LabelLookup, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        return item_record(lookup_label(connection, lookup.item_number, owner), include_private=True)


@app.post("/api/admin/labels/decode")
async def decode_label(
    request: Request, username: Annotated[str, Depends(require_admin)], file: Annotated[UploadFile, File()]
) -> dict:
    owner = workspace_owner(username, request)
    payload = await read_valid_image(file)
    with Image.open(io.BytesIO(payload)) as image:
        codes = {
            code.text for code in zxingcpp.read_barcodes(ImageOps.exif_transpose(image))
            if code.text.startswith("IFS1-")
        }
    if len(codes) != 1:
        raise HTTPException(status_code=422, detail="The photo must contain exactly one readable inventory label")
    with connect_db() as connection:
        return item_record(lookup_label(connection, codes.pop(), owner), include_private=True)


@app.post("/api/admin/identifiers/decode")
async def decode_identifiers(
    request: Request, username: Annotated[str, Depends(require_admin)], file: Annotated[UploadFile, File()]
) -> dict:
    workspace_owner(username, request)
    payload = await read_valid_image(file)
    with Image.open(io.BytesIO(payload)) as image:
        codes = sorted({code.text.strip() for code in zxingcpp.read_barcodes(ImageOps.exif_transpose(image)) if code.text.strip()})
    if codes:
        return {"identifiers": codes, "notice": "Check the decoded identifiers before selecting a match."}
    try:
        candidates = run_provider("barcode_local", barcode="", manufacturer_part_number="", photos=[("product", payload, file.content_type or "")])
    except ProviderError as exc:
        raise HTTPException(status_code=422, detail=f"No barcode found. Local OCR unavailable: {exc}") from exc
    fields = candidates[0]["fields"]
    identifiers = [value for value in (fields.get("barcode"), fields.get("manufacturer_part_number")) if value]
    return {"identifiers": identifiers, "notice": "OCR is a suggestion; verify the identifier or enter it manually."}


@app.post("/api/admin/items/{item_id}/scan-sale")
def record_scanned_sale(
    item_id: str, sale: ScannedSale, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = fetch_item(connection, item_id, owner)
        if row["updated_at"] != sale.expected_updated_at:
            raise HTTPException(status_code=409, detail="Inventory changed. Scan or look up the item again.")
        available = row["quantity"] - row["reserved_quantity"] - row["sold_quantity"]
        remaining = available if sale.stock == "available" else row["reserved_quantity"]
        if sale.quantity > remaining:
            raise HTTPException(status_code=409, detail=f"Only {remaining} {sale.stock} units remain")
        reserved = row["reserved_quantity"] - (sale.quantity if sale.stock == "reserved" else 0)
        sold = row["sold_quantity"] + sale.quantity
        availability = normalize_availability(row["availability"], row["quantity"], reserved, sold)
        connection.execute(
            "UPDATE items SET reserved_quantity = ?, sold_quantity = ?, availability = ?, updated_at = ? "
            "WHERE id = ? AND owner_username = ?",
            (reserved, sold, availability, timestamp(), item_id, owner),
        )
        return item_record(fetch_item(connection, item_id, owner), include_private=True)


@app.post("/api/admin/items", status_code=status.HTTP_201_CREATED)
def create_item(
    item: ItemCreate,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        _, record = insert_inventory_item(connection, item, owner)
        return record


@app.delete("/api/admin/items/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_item(
    item_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> Response:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        fetch_item(connection, item_id, owner)
        photos = connection.execute(
            "SELECT filename FROM item_photos WHERE item_id = ?", (item_id,)
        ).fetchall()
        connection.execute("DELETE FROM items WHERE id = ? AND owner_username = ?", (item_id, owner))
        for photo in photos:
            (UPLOAD_DIR / photo["filename"]).unlink(missing_ok=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.patch("/api/admin/items/{item_id}")
def update_item(
    item_id: str,
    update: ItemUpdate,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    owner = workspace_owner(username, request)
    changes = update.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Provide at least one field to update")
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        existing = fetch_item(connection, item_id, owner)
        changes.pop("product_links", None)
        changes.pop("evidence_urls", None)
        references = update.product_links
        if "product_links" in update.model_fields_set and references is None:
            raise HTTPException(status_code=422, detail="product_links cannot be null")
        if references is not None:
            existing_ids = {link["id"] for link in item_product_links(connection, item_id)}
            supplied_ids = [reference.id for reference in references if reference.id is not None]
            if len(supplied_ids) != len(set(supplied_ids)) or not set(supplied_ids).issubset(existing_ids):
                raise HTTPException(status_code=422, detail="Invalid or duplicate store reference ID")
            for reference in references:
                if reference.id is None:
                    connection.execute(
                        """
                        INSERT INTO item_product_links(id, item_id, store, identifier, product_url, product_number, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (str(uuid.uuid4()), item_id, reference.store, reference.identifier,
                         reference.product_url, reference.product_number, timestamp()),
                    )
                else:
                    connection.execute(
                        """
                        UPDATE item_product_links SET store = ?, identifier = ?, product_url = ?, product_number = ?
                        WHERE id = ? AND item_id = ?
                        """,
                        (reference.store, reference.identifier, reference.product_url,
                         reference.product_number, reference.id, item_id),
                    )
            for removed_id in existing_ids - set(supplied_ids):
                connection.execute("DELETE FROM item_product_links WHERE id = ? AND item_id = ?", (removed_id, item_id))
        if "evidence_urls" in update.model_fields_set and update.evidence_urls is None:
            raise HTTPException(status_code=422, detail="evidence_urls cannot be null")
        if update.evidence_urls is not None:
            evidence_ids = [entry.id for entry in update.evidence_urls]
            if len(evidence_ids) != len(set(evidence_ids)):
                raise HTTPException(status_code=422, detail="Duplicate price evidence ID")
            for entry in update.evidence_urls:
                cursor = connection.execute(
                    "UPDATE item_price_evidence SET product_url = ? WHERE id = ? AND item_id = ?",
                    (entry.product_url, entry.id, item_id),
                )
                if cursor.rowcount != 1:
                    raise HTTPException(status_code=422, detail="Price evidence does not belong to this item")
        merged = {
            "name": existing["name"],
            "brand": existing["brand"],
            "model": existing["model"],
            "manufacturer_part_number": existing["manufacturer_part_number"],
            "barcode": existing["barcode"],
            "category": existing["category"],
            "subcategory": existing["subcategory"],
            "finish": existing["finish"],
            "description": existing["description"],
            "condition": existing["condition"],
            "quantity": existing["quantity"],
            "reserved_quantity": existing["reserved_quantity"],
            "sold_quantity": existing["sold_quantity"],
            "availability": existing["availability"],
            "asking_price_cents": existing["asking_price_cents"],
            "private_notes": existing["private_notes"],
            "storage_location": existing["storage_location"],
            "is_published": existing["is_published"],
        }
        for key, value in changes.items():
            if value is None:
                raise HTTPException(status_code=422, detail=f"{key} cannot be null")
            if key == "asking_price":
                merged["asking_price_cents"] = price_to_cents(value)
            else:
                merged[key] = value
        if merged["reserved_quantity"] + merged["sold_quantity"] > merged["quantity"]:
            raise HTTPException(status_code=422, detail="reserved and sold quantities cannot exceed total quantity")
        if merged["availability"] == "sold" and merged["sold_quantity"] != merged["quantity"]:
            raise HTTPException(status_code=422, detail="a sold listing must have all units marked sold")
        merged["availability"] = normalize_availability(
            merged["availability"],
            merged["quantity"],
            merged["reserved_quantity"],
            merged["sold_quantity"],
        )
        cat_id = category_id(connection, merged["category"], owner)
        subcategory = validate_subcategory(connection, cat_id, merged["subcategory"])
        connection.execute(
            """
            UPDATE items SET
                name = ?, brand = ?, model = ?, manufacturer_part_number = ?, barcode = ?, category_id = ?, subcategory = ?, finish = ?, description = ?,
                condition = ?, quantity = ?, reserved_quantity = ?, sold_quantity = ?,
                availability = ?, asking_price_cents = ?, private_notes = ?, storage_location = ?,
                is_published = ?, updated_at = ?
            WHERE id = ? AND owner_username = ?
            """,
            (
                merged["name"],
                merged["brand"],
                merged["model"],
                merged["manufacturer_part_number"],
                merged["barcode"],
                cat_id,
                subcategory,
                merged["finish"],
                merged["description"],
                merged["condition"],
                merged["quantity"],
                merged["reserved_quantity"],
                merged["sold_quantity"],
                merged["availability"],
                merged["asking_price_cents"],
                merged["private_notes"],
                merged["storage_location"],
                int(bool(merged["is_published"])),
                timestamp(),
                item_id,
                owner,
            ),
        )
        row = fetch_item(connection, item_id, owner)
        result = item_record(row, include_private=True)
        result["product_links"] = item_product_links(connection, item_id)
    return result


@app.get("/api/admin/categories")
def list_admin_categories(request: Request, username: Annotated[str, Depends(require_admin)]) -> list[str]:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT name FROM categories WHERE owner_username = ? ORDER BY name COLLATE NOCASE",
            (owner,),
        ).fetchall()
    return [row["name"] for row in rows]


@app.post("/api/admin/categories", status_code=status.HTTP_201_CREATED)
def create_category(
    category: CategoryCreate,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict[str, str]:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        try:
            connection.execute(
                "INSERT INTO categories(owner_username, name) VALUES (?, ?)", (owner, category.name)
            )
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Category already exists") from exc
    return {"name": category.name}


@app.get("/api/admin/subcategories")
def list_admin_subcategories(request: Request, username: Annotated[str, Depends(require_admin)]) -> list[dict]:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT categories.name AS category, subcategories.name AS name FROM subcategories "
            "JOIN categories ON categories.id = subcategories.category_id "
            "WHERE categories.owner_username = ? ORDER BY categories.name COLLATE NOCASE, subcategories.name COLLATE NOCASE",
            (owner,),
        ).fetchall()
    return [dict(row) for row in rows]


@app.post("/api/admin/subcategories", status_code=status.HTTP_201_CREATED)
def create_subcategory(
    subcategory: SubcategoryCreate, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        parent_id = category_id(connection, subcategory.category, owner)
        try:
            connection.execute("INSERT INTO subcategories(category_id, name) VALUES (?, ?)", (parent_id, subcategory.name))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(status_code=409, detail="Subcategory already exists in this category") from exc
    return {"category": subcategory.category, "name": subcategory.name}


@app.get("/api/admin/events")
def list_admin_events(request: Request, username: Annotated[str, Depends(require_admin)]) -> list[dict]:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT * FROM sale_events WHERE owner_username = ? ORDER BY starts_at", (owner,)
        ).fetchall()
    return [
        {
            "id": row["id"],
            "title": row["title"],
            "starts_at": row["starts_at"],
            "ends_at": row["ends_at"],
            "address": row["address"],
            "contact_phone": row["contact_phone"],
            "contact_email": row["contact_email"],
        }
        for row in rows
    ]


@app.get("/api/admin/catalog-contact")
def get_catalog_contact(request: Request, username: Annotated[str, Depends(require_admin)]) -> dict:
    owner = workspace_owner(username, request)
    contact = catalog_contact(owner)
    return {"configured": contact is not None, **(contact or {"contact_phone": "", "contact_email": ""})}


@app.put("/api/admin/catalog-contact")
def set_catalog_contact(
    contact: CatalogContact, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        connection.execute(
            "INSERT INTO catalog_contacts(owner_username, contact_phone, contact_email) VALUES (?, ?, ?) "
            "ON CONFLICT(owner_username) DO UPDATE SET contact_phone = excluded.contact_phone, "
            "contact_email = excluded.contact_email",
            (owner, contact.contact_phone, contact.contact_email),
        )
    return {"configured": True, **contact.model_dump()}


@app.post("/api/admin/events", status_code=status.HTTP_201_CREATED)
def create_sale_event(
    event: SaleEventCreate,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    owner = workspace_owner(username, request)
    event_id = str(uuid.uuid4())
    with connect_db() as connection:
        connection.execute(
            """
            INSERT INTO sale_events
            (id, owner_username, title, starts_at, ends_at, address, contact_phone, contact_email, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_id,
                owner,
                event.title,
                timestamp(event.starts_at),
                timestamp(event.ends_at),
                event.address,
                event.contact_phone,
                event.contact_email,
                timestamp(),
            ),
        )
        row = connection.execute(
            "SELECT * FROM sale_events WHERE id = ? AND owner_username = ?", (event_id, owner)
        ).fetchone()
    return {
        "id": row["id"],
        "title": row["title"],
        "starts_at": row["starts_at"],
        "ends_at": row["ends_at"],
        "address": row["address"],
        "contact_phone": row["contact_phone"],
        "contact_email": row["contact_email"],
    }


@app.delete("/api/admin/events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_sale_event(
    event_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> Response:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        result = connection.execute(
            "DELETE FROM sale_events WHERE id = ? AND owner_username = ?", (event_id, owner)
        )
        if result.rowcount == 0:
            raise HTTPException(status_code=404, detail="Sale event not found")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.patch("/api/admin/photos/{photo_id}")
def update_photo_visibility(
    photo_id: str,
    is_public: bool,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        photo = connection.execute(
            """
            SELECT item_photos.kind, item_photos.item_id, item_photos.is_public FROM item_photos
            JOIN items ON items.id = item_photos.item_id
            WHERE item_photos.id = ? AND items.owner_username = ?
            """,
            (photo_id, owner),
        ).fetchone()
        if photo is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        if is_public and photo["kind"] != "product":
            raise HTTPException(status_code=422, detail="Only product photos can be public")
        connection.execute(
            """
            UPDATE item_photos SET is_public = ?
            WHERE id = ? AND item_id IN (SELECT id FROM items WHERE owner_username = ?)
            """,
            (int(is_public), photo_id, owner),
        )
        if bool(photo["is_public"]) != is_public:
            connection.execute(
                "UPDATE items SET updated_at = ? WHERE id = ? AND owner_username = ?",
                (timestamp(), photo["item_id"], owner),
            )
    return {"id": photo_id, "is_public": is_public}


@app.post("/api/admin/items/{item_id}/photos", status_code=status.HTTP_201_CREATED)
async def upload_item_photo(
    item_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
    file: Annotated[UploadFile, File()],
    kind: Annotated[PhotoKind, Form()],
    is_public: Annotated[bool, Form()] = False,
) -> dict:
    owner = workspace_owner(username, request)
    if is_public and kind != "product":
        raise HTTPException(status_code=422, detail="Only product photos can be public")
    payload = await read_valid_image(file)
    if file.content_type is None:
        raise HTTPException(status_code=415, detail="Upload a JPEG, PNG, or WebP image")

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    photo_id = str(uuid.uuid4())
    extension = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[file.content_type]
    filename = f"{photo_id}{extension}"
    destination = UPLOAD_DIR / filename
    with connect_db() as connection:
        fetch_item(connection, item_id, owner)
        destination.write_bytes(payload)
        try:
            connection.execute(
                """
                INSERT INTO item_photos (id, item_id, kind, filename, media_type, is_public, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (photo_id, item_id, kind, filename, file.content_type, int(is_public), timestamp()),
            )
            connection.execute(
                "UPDATE items SET updated_at = ? WHERE id = ? AND owner_username = ?",
                (timestamp(), item_id, owner),
            )
        except Exception:
            destination.unlink(missing_ok=True)
            raise
    return {
        "id": photo_id,
        "item_id": item_id,
        "kind": kind,
        "is_public": is_public,
        "url": f"/media/{photo_id}?owner={quote(owner, safe='')}" if is_public else None,
    }


@app.delete("/api/admin/photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_photo(
    photo_id: str,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> Response:
    owner = workspace_owner(username, request)
    with connect_db() as connection:
        row = connection.execute(
            """
            SELECT item_photos.filename, item_photos.item_id FROM item_photos
            JOIN items ON items.id = item_photos.item_id
            WHERE item_photos.id = ? AND items.owner_username = ?
            """,
            (photo_id, owner),
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Photo not found")
        connection.execute(
            """
            DELETE FROM item_photos WHERE id = ?
              AND item_id IN (SELECT id FROM items WHERE owner_username = ?)
            """,
            (photo_id, owner),
        )
        connection.execute(
            "UPDATE items SET updated_at = ? WHERE id = ? AND owner_username = ?",
            (timestamp(), row["item_id"], owner),
        )
        (UPLOAD_DIR / row["filename"]).unlink(missing_ok=True)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
