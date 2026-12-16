from __future__ import annotations

import base64
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

DEFAULT_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
DATA_DIR = Path(os.environ.get("INVENTORY_DATA_DIR", DEFAULT_DATA_DIR)).resolve()
DB_PATH = Path(os.environ.get("INVENTORY_DB_PATH", DATA_DIR / "inventory.sqlite3")).resolve()
UPLOAD_DIR = Path(os.environ.get("INVENTORY_UPLOAD_DIR", DATA_DIR / "uploads")).resolve()
INTAKE_UPLOAD_DIR = Path(os.environ.get("INVENTORY_INTAKE_DIR", DATA_DIR / "intake")).resolve()
DEFAULT_OWNER = os.environ.get("INVENTORY_DEFAULT_OWNER", "owner").strip()

SCHEMA = """
CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_username TEXT NOT NULL,
    name TEXT NOT NULL COLLATE NOCASE,
    UNIQUE(owner_username, name)
);

CREATE TABLE IF NOT EXISTS subcategories (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    name TEXT NOT NULL COLLATE NOCASE,
    UNIQUE(category_id, name)
);

CREATE TABLE IF NOT EXISTS items (
    id TEXT PRIMARY KEY,
    owner_username TEXT NOT NULL,
    name TEXT NOT NULL,
    brand TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    manufacturer_part_number TEXT NOT NULL DEFAULT '',
    barcode TEXT NOT NULL DEFAULT '',
    category_id INTEGER REFERENCES categories(id) ON DELETE RESTRICT,
    subcategory TEXT NOT NULL DEFAULT '',
    finish TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    condition TEXT NOT NULL CHECK (condition IN ('new_sealed', 'open_box', 'used_good', 'used_fair', 'for_parts_untested', 'scratch_and_dent')),
    quantity INTEGER NOT NULL CHECK (quantity >= 1),
    reserved_quantity INTEGER NOT NULL DEFAULT 0 CHECK (reserved_quantity >= 0),
    sold_quantity INTEGER NOT NULL DEFAULT 0 CHECK (sold_quantity >= 0),
    availability TEXT NOT NULL CHECK (availability IN ('available', 'reserved', 'sold', 'hidden')),
    asking_price_cents INTEGER NOT NULL CHECK (asking_price_cents >= 0),
    private_notes TEXT NOT NULL DEFAULT '',
    storage_location TEXT NOT NULL DEFAULT '',
    is_published INTEGER NOT NULL DEFAULT 0 CHECK (is_published IN (0, 1)),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    label_printed_version TEXT,
    CHECK (reserved_quantity + sold_quantity <= quantity)
);

CREATE TABLE IF NOT EXISTS item_photos (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('product', 'package', 'barcode')),
    filename TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    is_public INTEGER NOT NULL DEFAULT 0 CHECK (is_public IN (0, 1)),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_labels (
    item_id TEXT PRIMARY KEY REFERENCES items(id) ON DELETE CASCADE,
    item_number TEXT NOT NULL UNIQUE
);

CREATE TABLE IF NOT EXISTS sale_events (
    id TEXT PRIMARY KEY,
    owner_username TEXT NOT NULL,
    title TEXT NOT NULL,
    starts_at TEXT NOT NULL,
    ends_at TEXT NOT NULL,
    address TEXT NOT NULL,
    contact_phone TEXT NOT NULL DEFAULT '',
    contact_email TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    CHECK (ends_at > starts_at)
);

CREATE TABLE IF NOT EXISTS catalog_contacts (
    owner_username TEXT PRIMARY KEY,
    contact_phone TEXT NOT NULL DEFAULT '',
    contact_email TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS esl_devices (
    id TEXT PRIMARY KEY,
    owner_username TEXT NOT NULL,
    name TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    item_id TEXT REFERENCES items(id) ON DELETE SET NULL,
    desired_version INTEGER NOT NULL DEFAULT 1,
    delivered_version INTEGER NOT NULL DEFAULT 0,
    displayed_version INTEGER NOT NULL DEFAULT 0,
    last_seen_at INTEGER,
    last_error TEXT NOT NULL DEFAULT '',
    display_mode TEXT NOT NULL DEFAULT 'text',
    image_data BLOB,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_esl_owner ON esl_devices(owner_username);
CREATE INDEX IF NOT EXISTS idx_esl_item ON esl_devices(item_id);

CREATE TABLE IF NOT EXISTS admin_sessions (
    session_id_hash TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS security_events (
    occurred_at INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    count INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (occurred_at, event_type)
);
CREATE INDEX IF NOT EXISTS idx_security_events_time ON security_events(occurred_at);

CREATE TABLE IF NOT EXISTS catalog_traffic (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_username TEXT NOT NULL,
    occurred_at INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    client_ip TEXT,
    item_id TEXT,
    search_term TEXT NOT NULL DEFAULT '',
    filters_json TEXT NOT NULL DEFAULT '{}',
    result_count INTEGER,
    source_host TEXT NOT NULL DEFAULT '',
    campaign_source TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_catalog_traffic_owner_time ON catalog_traffic(owner_username, occurred_at);
CREATE INDEX IF NOT EXISTS idx_catalog_traffic_time ON catalog_traffic(occurred_at);
CREATE INDEX IF NOT EXISTS idx_catalog_traffic_ip_time ON catalog_traffic(client_ip, occurred_at);

CREATE TABLE IF NOT EXISTS user_accounts (
    username TEXT PRIMARY KEY COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS account_invitations (
    token_hash TEXT PRIMARY KEY,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS assisted_intakes (
    id TEXT PRIMARY KEY,
    owner_username TEXT NOT NULL,
    barcode TEXT NOT NULL DEFAULT '',
    manufacturer_part_number TEXT NOT NULL DEFAULT '',
    lowes_product_number TEXT NOT NULL DEFAULT '',
    home_depot_product_number TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    expires_at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS assisted_intake_photos (
    id TEXT PRIMARY KEY,
    intake_id TEXT NOT NULL REFERENCES assisted_intakes(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('product', 'package', 'barcode')),
    filename TEXT NOT NULL UNIQUE,
    media_type TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS intake_candidates (
    id TEXT PRIMARY KEY,
    intake_id TEXT NOT NULL REFERENCES assisted_intakes(id) ON DELETE CASCADE,
    source_name TEXT NOT NULL,
    source_type TEXT NOT NULL,
    fields_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    retrieved_at TEXT NOT NULL,
    is_fixture INTEGER NOT NULL DEFAULT 0 CHECK (is_fixture IN (0, 1))
);

CREATE TABLE IF NOT EXISTS item_price_evidence (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    evidence_type TEXT NOT NULL CHECK (evidence_type IN ('retail_reference', 'active_listing', 'completed_sale')),
    title TEXT NOT NULL,
    source_name TEXT NOT NULL,
    product_url TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL CHECK (amount_cents >= 0),
    currency TEXT NOT NULL DEFAULT 'USD',
    retrieved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_identification_sources (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    field_name TEXT NOT NULL,
    source_name TEXT NOT NULL,
    source_type TEXT NOT NULL,
    source_value TEXT NOT NULL,
    retrieved_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS item_product_links (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    store TEXT NOT NULL,
    identifier TEXT NOT NULL,
    product_url TEXT NOT NULL,
    product_number TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);
"""


@contextmanager
def connect_db() -> Iterator[sqlite3.Connection]:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database() -> None:
    if not DEFAULT_OWNER:
        raise RuntimeError("INVENTORY_DEFAULT_OWNER must be a configured username")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    INTAKE_UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    with connect_db() as connection:
        connection.executescript(SCHEMA)
        for table_name in ("categories", "items", "sale_events", "assisted_intakes"):
            existing_columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table_name})")
            }
            if "owner_username" not in existing_columns:
                connection.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN owner_username TEXT NOT NULL DEFAULT ''"
                )
            connection.execute(
                f"UPDATE {table_name} SET owner_username = ? WHERE owner_username = ''",
                (DEFAULT_OWNER,),
            )
        _rebuild_categories_with_workspace_uniqueness(connection)
        for table_name in ("items", "assisted_intakes"):
            existing_columns = {
                row["name"] for row in connection.execute(f"PRAGMA table_info({table_name})")
            }
            if "manufacturer_part_number" not in existing_columns:
                connection.execute(
                    f"ALTER TABLE {table_name} ADD COLUMN manufacturer_part_number TEXT NOT NULL DEFAULT ''"
                )
        item_columns = {row["name"] for row in connection.execute("PRAGMA table_info(items)")}
        for column in ("subcategory", "finish"):
            if column not in item_columns:
                connection.execute(f"ALTER TABLE items ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
        if "label_printed_version" not in item_columns:
            connection.execute("ALTER TABLE items ADD COLUMN label_printed_version TEXT")
        _upgrade_item_conditions(connection)
        intake_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(assisted_intakes)")
        }
        for column in ("lowes_product_number", "home_depot_product_number"):
            if column not in intake_columns:
                connection.execute(
                    f"ALTER TABLE assisted_intakes ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
                )
        esl_columns = {row["name"] for row in connection.execute("PRAGMA table_info(esl_devices)")}
        if "display_mode" not in esl_columns:
            connection.execute("ALTER TABLE esl_devices ADD COLUMN display_mode TEXT NOT NULL DEFAULT 'text'")
        if "image_data" not in esl_columns:
            connection.execute("ALTER TABLE esl_devices ADD COLUMN image_data BLOB")
        _upgrade_item_product_links(connection)
        missing_labels = connection.execute(
            "SELECT id FROM items WHERE NOT EXISTS (SELECT 1 FROM item_labels WHERE item_id = items.id)"
        ).fetchall()
        for row in missing_labels:
            create_item_label(connection, row["id"])
        raw_users = os.environ.get("INVENTORY_USERS", "")
        try:
            configured_users = json.loads(raw_users) if raw_users else {}
        except json.JSONDecodeError as exc:
            raise RuntimeError("INVENTORY_USERS must be valid JSON before the database can initialize") from exc
        if not isinstance(configured_users, dict) or any(
            not isinstance(username, str) for username in configured_users
        ):
            raise RuntimeError("INVENTORY_USERS must be a JSON object keyed by usernames")
        configured_usernames = list(configured_users)
        if configured_usernames and DEFAULT_OWNER not in configured_users:
            raise RuntimeError("INVENTORY_DEFAULT_OWNER must name an account in INVENTORY_USERS")
        owners = list(dict.fromkeys([DEFAULT_OWNER, *configured_usernames]))
        connection.executemany(
            "INSERT OR IGNORE INTO categories(owner_username, name) VALUES (?, ?)",
            [(owner, name) for owner in owners for name in ("Lighting", "Tools", "Home")],
        )
        item_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(items)")
        }
        if "updated_at" in item_columns:
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_items_owner_updated ON items(owner_username, updated_at)"
            )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_intakes_owner_expiry ON assisted_intakes(owner_username, expires_at)"
        )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS idx_events_owner_start ON sale_events(owner_username, starts_at)"
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS esl_item_update
            AFTER UPDATE OF name, condition, asking_price_cents, availability ON items
            WHEN OLD.name != NEW.name OR OLD.condition != NEW.condition
              OR OLD.asking_price_cents != NEW.asking_price_cents OR OLD.availability != NEW.availability
            BEGIN
                UPDATE esl_devices SET desired_version = desired_version + 1
                WHERE item_id = NEW.id AND owner_username = NEW.owner_username;
            END
            """
        )
        connection.execute(
            """
            CREATE TRIGGER IF NOT EXISTS esl_item_delete
            BEFORE DELETE ON items
            BEGIN
                UPDATE esl_devices SET item_id = NULL, desired_version = desired_version + 1
                WHERE item_id = OLD.id AND owner_username = OLD.owner_username;
            END
            """
        )
    purge_expired_intakes()


def create_item_label(connection: sqlite3.Connection, item_id: str) -> str:
    item_number = "IFS1-" + base64.b32encode(uuid.uuid4().bytes).decode("ascii").rstrip("=")
    connection.execute(
        "INSERT INTO item_labels(item_id, item_number) VALUES (?, ?)", (item_id, item_number)
    )
    return item_number


def _upgrade_item_conditions(connection: sqlite3.Connection) -> None:
    schema = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
    ).fetchone()["sql"]
    old_values = "'new_sealed', 'open_box', 'used_good', 'used_fair', 'for_parts_untested'"
    if "'scratch_and_dent'" in schema or "'for_parts_untested'" not in schema:
        return
    old_check = f"condition IN ({old_values})"
    if old_check not in schema:
        raise RuntimeError("Cannot upgrade the unrecognized item condition constraint")
    replacement = schema.replace(old_check, f"condition IN ({old_values}, 'scratch_and_dent')", 1)
    replacement, count = re.subn(
        r"^CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?:items|\"items\"|`items`|\[items\])",
        "CREATE TABLE items_condition_upgrade", replacement, count=1, flags=re.IGNORECASE,
    )
    if count != 1:
        raise RuntimeError("Cannot upgrade the unrecognized items table definition")
    connection.commit()
    connection.execute("PRAGMA foreign_keys = OFF")
    try:
        connection.execute("BEGIN IMMEDIATE")
        current_schema = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'items'"
        ).fetchone()["sql"]
        if "'scratch_and_dent'" in current_schema:
            connection.commit()
            return
        if current_schema != schema:
            raise RuntimeError("The items table changed during the condition migration")
        objects = connection.execute(
            "SELECT sql FROM sqlite_master WHERE tbl_name = 'items' AND type IN ('index', 'trigger') AND sql IS NOT NULL"
        ).fetchall()
        connection.execute(replacement)
        connection.execute("INSERT INTO items_condition_upgrade SELECT * FROM items")
        connection.execute("DROP TABLE items")
        connection.execute("ALTER TABLE items_condition_upgrade RENAME TO items")
        for obj in objects:
            connection.execute(obj["sql"])
        if connection.execute("PRAGMA foreign_key_check").fetchone() is not None:
            raise sqlite3.IntegrityError("Item condition migration would leave invalid foreign keys")
        connection.commit()
    finally:
        if connection.in_transaction:
            connection.rollback()
        connection.execute("PRAGMA foreign_keys = ON")


def _upgrade_item_product_links(connection: sqlite3.Connection) -> None:
    columns = {row["name"] for row in connection.execute("PRAGMA table_info(item_product_links)")}
    if "product_number" in columns:
        return
    connection.execute(
        """
        CREATE TABLE item_product_links_replacement (
            id TEXT PRIMARY KEY,
            item_id TEXT NOT NULL REFERENCES items(id) ON DELETE CASCADE,
            store TEXT NOT NULL,
            identifier TEXT NOT NULL,
            product_url TEXT NOT NULL,
            product_number TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL
        )
        """
    )
    connection.execute(
        """
        INSERT INTO item_product_links_replacement(id, item_id, store, identifier, product_url, created_at)
        SELECT id, item_id, store, identifier, product_url, created_at FROM item_product_links
        """
    )
    connection.execute("DROP TABLE item_product_links")
    connection.execute("ALTER TABLE item_product_links_replacement RENAME TO item_product_links")


def _rebuild_categories_with_workspace_uniqueness(connection: sqlite3.Connection) -> None:
    for index in connection.execute("PRAGMA index_list(categories)").fetchall():
        if not index["unique"]:
            continue
        columns = [
            row["name"] for row in connection.execute(f"PRAGMA index_info({index['name']})").fetchall()
        ]
        if columns != ["name"]:
            continue

        connection.commit()
        connection.execute("PRAGMA foreign_keys = OFF")
        connection.execute(
            """
            CREATE TABLE categories_replacement (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_username TEXT NOT NULL,
                name TEXT NOT NULL COLLATE NOCASE,
                UNIQUE(owner_username, name)
            )
            """
        )
        connection.execute(
            """
            INSERT INTO categories_replacement(id, owner_username, name)
            SELECT id, owner_username, name FROM categories
            """
        )
        connection.execute("DROP TABLE categories")
        connection.execute("ALTER TABLE categories_replacement RENAME TO categories")
        connection.commit()
        connection.execute("PRAGMA foreign_keys = ON")
        break


def purge_expired_intakes(now_epoch: int | None = None) -> None:
    current_time = int(time.time()) if now_epoch is None else now_epoch
    with connect_db() as connection:
        expired_photos = connection.execute(
            """
            SELECT assisted_intake_photos.filename
            FROM assisted_intake_photos
            JOIN assisted_intakes ON assisted_intakes.id = assisted_intake_photos.intake_id
            WHERE assisted_intakes.expires_at <= ?
            """,
            (current_time,),
        ).fetchall()
        connection.execute("DELETE FROM assisted_intakes WHERE expires_at <= ?", (current_time,))
    for row in expired_photos:
        (INTAKE_UPLOAD_DIR / row["filename"]).unlink(missing_ok=True)
