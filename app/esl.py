from __future__ import annotations

import asyncio
import hashlib
import io
import os
import secrets
import time
import uuid
from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Header, HTTPException, Request, UploadFile, status
from fastapi.responses import Response
from PIL import Image, ImageDraw, ImageFont, ImageOps
from pydantic import BaseModel, ConfigDict, Field
import zxingcpp

from .database import connect_db
from .images import read_valid_image
from .security import accessible_owners, require_admin

router = APIRouter(prefix="/api/esl", tags=["electronic shelf labels"])
OFFLINE_AFTER_SECONDS = 30
LONG_POLL_SECONDS = 20


class DeviceCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    name: str = Field(min_length=1, max_length=80)


class DeviceAssignment(BaseModel):
    item_id: str | None


class DeviceReport(BaseModel):
    displayed_version: int | None = Field(default=None, ge=1)
    wait_version: int | None = Field(default=None, ge=1)
    error: str = Field(default="", max_length=250)


class DisplayMode(BaseModel):
    mode: Literal["text", "label", "image"]


def workspace(username: str, request: Request) -> str:
    owner = request.headers.get("x-inventory-owner", username)
    if owner not in accessible_owners(username):
        raise HTTPException(status_code=404, detail="Workspace not found")
    return owner


def device_record(row, now: int) -> dict:
    seen = row["last_seen_at"]
    online = seen is not None and 0 <= now - seen <= OFFLINE_AFTER_SECONDS
    if not online:
        state = "offline"
    elif row["last_error"]:
        state = "failed"
    elif row["displayed_version"] != row["desired_version"]:
        state = "pending"
    else:
        state = "updated"
    return {
        "id": row["id"],
        "name": row["name"],
        "item_id": row["item_id"],
        "desired_version": row["desired_version"],
        "displayed_version": row["displayed_version"],
        "last_seen_at": seen,
        "error": row["last_error"],
        "status": state,
        "display_mode": row["display_mode"],
    }


@router.get("/devices")
def list_devices(request: Request, username: Annotated[str, Depends(require_admin)]) -> list[dict]:
    owner = workspace(username, request)
    with connect_db() as connection:
        rows = connection.execute(
            "SELECT * FROM esl_devices WHERE owner_username = ? ORDER BY name, id", (owner,)
        ).fetchall()
    now = int(time.time())
    return [device_record(row, now) for row in rows]


@router.post("/devices", status_code=status.HTTP_201_CREATED)
def create_device(
    device: DeviceCreate, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace(username, request)
    device_id = str(uuid.uuid4())
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    with connect_db() as connection:
        connection.execute(
            "INSERT INTO esl_devices(id, owner_username, name, token_hash, created_at) VALUES (?, ?, ?, ?, ?)",
            (device_id, owner, device.name, token_hash, datetime.now(timezone.utc).isoformat()),
        )
    return {"id": device_id, "name": device.name, "token": token}


@router.put("/devices/{device_id}/mode")
def set_display_mode(
    device_id: str, mode: DisplayMode, request: Request, username: Annotated[str, Depends(require_admin)]
) -> dict:
    owner = workspace(username, request)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM esl_devices WHERE id = ? AND owner_username = ?", (device_id, owner)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Device not found")
        if mode.mode == "image" and row["image_data"] is None:
            raise HTTPException(status_code=422, detail="Upload an image first")
        if mode.mode != row["display_mode"]:
            connection.execute(
                "UPDATE esl_devices SET display_mode = ?, desired_version = desired_version + 1, last_error = '' WHERE id = ?",
                (mode.mode, device_id),
            )
        return device_record(connection.execute("SELECT * FROM esl_devices WHERE id = ?", (device_id,)).fetchone(), int(time.time()))


@router.put("/devices/{device_id}/image")
async def upload_display_image(
    device_id: str, request: Request, username: Annotated[str, Depends(require_admin)],
    file: Annotated[UploadFile, File()],
) -> dict:
    owner = workspace(username, request)
    with connect_db() as connection:
        if connection.execute(
            "SELECT 1 FROM esl_devices WHERE id = ? AND owner_username = ?", (device_id, owner)
        ).fetchone() is None:
            raise HTTPException(status_code=404, detail="Device not found")
    payload = await read_valid_image(file)
    with Image.open(io.BytesIO(payload)) as source:
        image = ImageOps.contain(ImageOps.exif_transpose(source).convert("RGB"), (320, 240))
        canvas = Image.new("RGB", (320, 240), "white")
        canvas.paste(image, ((320 - image.width) // 2, (240 - image.height) // 2))
        output = io.BytesIO()
        canvas.save(output, format="PNG")
    with connect_db() as connection:
        result = connection.execute(
            "UPDATE esl_devices SET image_data = ?, display_mode = 'image', "
            "desired_version = desired_version + 1, last_error = '' WHERE id = ? AND owner_username = ?",
            (output.getvalue(), device_id, owner),
        )
        if not result.rowcount:
            raise HTTPException(status_code=404, detail="Device not found")
        return device_record(connection.execute("SELECT * FROM esl_devices WHERE id = ?", (device_id,)).fetchone(), int(time.time()))


@router.put("/devices/{device_id}/assignment")
def assign_device(
    device_id: str,
    assignment: DeviceAssignment,
    request: Request,
    username: Annotated[str, Depends(require_admin)],
) -> dict:
    owner = workspace(username, request)
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM esl_devices WHERE id = ? AND owner_username = ?", (device_id, owner)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Device not found")
        if assignment.item_id is not None and connection.execute(
            "SELECT 1 FROM items WHERE id = ? AND owner_username = ?", (assignment.item_id, owner)
        ).fetchone() is None:
            raise HTTPException(status_code=404, detail="Item not found")
        if row["item_id"] != assignment.item_id:
            connection.execute(
                "UPDATE esl_devices SET item_id = ?, desired_version = desired_version + 1, last_error = '' WHERE id = ?",
                (assignment.item_id, device_id),
            )
        updated = connection.execute("SELECT * FROM esl_devices WHERE id = ?", (device_id,)).fetchone()
        return device_record(updated, int(time.time()))


@router.delete("/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_device(
    device_id: str, request: Request, username: Annotated[str, Depends(require_admin)]
) -> None:
    owner = workspace(username, request)
    with connect_db() as connection:
        result = connection.execute(
            "DELETE FROM esl_devices WHERE id = ? AND owner_username = ?", (device_id, owner)
        )
        if not result.rowcount:
            raise HTTPException(status_code=404, detail="Device not found")


@router.post("/device/poll")
async def poll_device(
    report: DeviceReport,
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> dict:
    token_hash = authenticate_device(request, authorization)
    result = await asyncio.to_thread(device_snapshot, token_hash, report)
    if report.wait_version is not None and result["version"] == report.wait_version:
        deadline = time.monotonic() + LONG_POLL_SECONDS
        while time.monotonic() < deadline:
            await asyncio.sleep(1)
            version = await asyncio.to_thread(device_version, token_hash)
            if version != report.wait_version:
                break
        result = await asyncio.to_thread(device_snapshot, token_hash, report)
    return result


def authenticate_device(request: Request, authorization: str | None) -> str:
    allow_local_http = (
        os.environ.get("APP_ENV", "development").lower() != "production"
        and os.environ.get("ESL_ALLOW_INSECURE_HTTP") == "1"
    )
    if request.url.scheme != "https" and not allow_local_http:
        raise HTTPException(status_code=403, detail="HTTPS is required for devices")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Device authentication required")
    try:
        token_hash = hashlib.sha256(authorization[7:].encode("ascii")).hexdigest()
    except UnicodeEncodeError:
        raise HTTPException(status_code=401, detail="Invalid device credentials")
    return token_hash


def label_image(item) -> Image.Image:
    canvas = Image.new("RGB", (320, 240), "white")
    font = ImageFont.load_default()

    def text(value: str, x: int, y: int, width: int, scale: int) -> None:
        layer = Image.new("RGB", (width, 24), "white")
        draw = ImageDraw.Draw(layer)
        try:
            draw.text((0, 0), value, fill="black", font=font)
        except UnicodeEncodeError:
            draw.text((0, 0), value.encode("ascii", "replace").decode("ascii"), fill="black", font=font)
        layer = layer.resize((width * scale, 24 * scale), Image.Resampling.NEAREST)
        canvas.paste(layer.crop((0, 0, width, 24 * scale)), (x, y))

    text(item["name"], 8, 8, 304, 2)
    status_text = item["availability"].upper()
    price = f"${item['asking_price_cents'] // 100}.{item['asking_price_cents'] % 100:02d}"
    text(status_text if item["availability"] in ("sold", "hidden") else price, 8, 58, 164, 3)
    text(item["condition"].replace("_", " "), 8, 115, 164, 2)
    text(status_text, 8, 150, 164, 2)
    text(item["item_number"], 8, 210, 304, 1)
    qr = zxingcpp.write_barcode(zxingcpp.BarcodeFormat.QRCode, item["item_number"], 104, 104, quiet_zone=4)
    canvas.paste(Image.fromarray(qr).convert("RGB"), (180, 64))
    return canvas


@router.get("/device/image")
def device_image(
    request: Request, version: int, authorization: Annotated[str | None, Header()] = None
) -> Response:
    token_hash = authenticate_device(request, authorization)
    with connect_db() as connection:
        connection.execute("BEGIN")
        row = connection.execute("SELECT * FROM esl_devices WHERE token_hash = ?", (token_hash,)).fetchone()
        if row is None:
            raise HTTPException(status_code=401, detail="Invalid device credentials")
        if version != row["desired_version"] or version > row["delivered_version"]:
            raise HTTPException(status_code=409, detail="Display version changed; poll again")
        if row["display_mode"] == "image" and row["image_data"]:
            with Image.open(io.BytesIO(row["image_data"])) as source:
                image = source.convert("RGB")
        elif row["display_mode"] == "label" and row["item_id"]:
            item = connection.execute(
                "SELECT items.name, items.condition, items.asking_price_cents, items.availability, item_labels.item_number "
                "FROM items JOIN item_labels ON item_labels.item_id = items.id "
                "WHERE items.id = ? AND items.owner_username = ?", (row["item_id"], row["owner_username"])
            ).fetchone()
            if item is None:
                raise HTTPException(status_code=409, detail="Item no longer assigned; poll again")
            image = label_image(item)
        else:
            raise HTTPException(status_code=404, detail="No image for this display")
    pixels = bytearray()
    rgb = image.tobytes()
    for offset in range(0, len(rgb), 3):
        r, g, b = rgb[offset:offset + 3]
        value = ((r >> 3) << 11) | ((g >> 2) << 5) | (b >> 3)
        pixels.extend((value >> 8, value & 255))
    return Response(bytes(pixels), media_type="application/octet-stream", headers={"Cache-Control": "no-store"})


def device_version(token_hash: str) -> int:
    with connect_db() as connection:
        row = connection.execute(
            "SELECT desired_version FROM esl_devices WHERE token_hash = ?", (token_hash,)
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=401, detail="Invalid device credentials")
    return row["desired_version"]


def device_snapshot(token_hash: str, report: DeviceReport) -> dict:
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT * FROM esl_devices WHERE token_hash = ?", (token_hash,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=401, detail="Invalid device credentials")
        reported = report.displayed_version
        if reported is not None and (reported > row["delivered_version"] or reported < row["displayed_version"]):
            raise HTTPException(status_code=409, detail="Invalid displayed version")
        displayed = reported if reported is not None else row["displayed_version"]
        connection.execute(
            "UPDATE esl_devices SET displayed_version = ?, delivered_version = desired_version, "
            "last_seen_at = ?, last_error = ? WHERE id = ?",
            (displayed, int(time.time()), report.error, row["id"]),
        )
        item = None
        if row["item_id"]:
            item = connection.execute(
                "SELECT name, condition, asking_price_cents, availability FROM items "
                "WHERE id = ? AND owner_username = ?", (row["item_id"], row["owner_username"])
            ).fetchone()
        content = None if item is None else {
            "name": item["name"],
            "condition": item["condition"],
            "price_cents": item["asking_price_cents"],
            "availability": item["availability"],
        }
        if row["display_mode"] == "image" or (row["display_mode"] == "label" and item is not None):
            content = {"image": True}
        return {"version": row["desired_version"], "content": content}
