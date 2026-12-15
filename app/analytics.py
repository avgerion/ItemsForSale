from __future__ import annotations

import ipaddress
import json
import time
from typing import Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .database import connect_db

RETENTION_SECONDS = 90 * 24 * 60 * 60


class TrafficEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    owner: str = Field(min_length=1, max_length=120)
    event_type: Literal["page_view", "tab_view", "item_view", "search", "filter", "contact_click"]
    item_id: str | None = Field(default=None, max_length=80)
    search_term: str = Field(default="", max_length=200)
    filters: dict[Literal["view", "category", "subcategory", "finish", "condition", "availability", "seller", "price"], str] = Field(default_factory=dict)
    result_count: int | None = Field(default=None, ge=0, le=1_000_000)
    referrer: str = Field(default="", max_length=2048)
    campaign_source: str = Field(default="", max_length=120)

    @model_validator(mode="after")
    def validate_event(self) -> TrafficEvent:
        if any(len(value) > 200 for value in self.filters.values()):
            raise ValueError("Filter values must be 200 characters or fewer")
        if self.event_type in {"item_view", "contact_click"} and not self.item_id:
            raise ValueError("An item is required for this event")
        if self.event_type not in {"item_view", "contact_click"} and self.item_id:
            raise ValueError("Unexpected item")
        if self.event_type == "search" and not self.search_term.strip():
            raise ValueError("A search term is required")
        if self.event_type != "search" and self.search_term:
            raise ValueError("Unexpected search term")
        return self


def purge_traffic() -> None:
    with connect_db() as connection:
        connection.execute("DELETE FROM catalog_traffic WHERE occurred_at < ?", (int(time.time()) - RETENTION_SECONDS,))


def record_traffic(event: TrafficEvent, request: Request) -> None:
    try:
        client_ip = str(ipaddress.ip_address(request.client.host)) if request.client else None
    except ValueError:
        client_ip = None
    try:
        referrer = urlsplit(event.referrer)
        source_host = (referrer.hostname or "")[:253] if referrer.scheme in {"http", "https"} else ""
    except ValueError:
        source_host = ""
    now = int(time.time())
    with connect_db() as connection:
        connection.execute("BEGIN IMMEDIATE")
        if connection.execute(
            "SELECT COUNT(*) FROM catalog_traffic WHERE client_ip IS ? AND occurred_at >= ?",
            (client_ip, now - 60),
        ).fetchone()[0] >= 240:
            raise HTTPException(status_code=429, detail="Traffic event rate limit exceeded")
        if event.item_id and connection.execute(
            """SELECT 1 FROM items WHERE id = ? AND owner_username = ? AND is_published = 1
               AND availability IN ('available', 'reserved')
               AND quantity - reserved_quantity - sold_quantity > 0""",
            (event.item_id, event.owner),
        ).fetchone() is None:
            raise HTTPException(status_code=404, detail="Public item not found")
        connection.execute(
            """INSERT INTO catalog_traffic(owner_username, occurred_at, event_type, client_ip, item_id,
               search_term, filters_json, result_count, source_host, campaign_source)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (event.owner, now, event.event_type, client_ip, event.item_id, event.search_term.strip(),
             json.dumps(event.filters, ensure_ascii=False), event.result_count, source_host, event.campaign_source.strip()),
        )


def traffic_report(owner: str) -> dict:
    cutoff = int(time.time()) - RETENTION_SECONDS
    with connect_db() as connection:
        counts = {row["event_type"]: row["count"] for row in connection.execute(
            """SELECT event_type, COUNT(*) AS count FROM catalog_traffic
               WHERE owner_username = ? AND occurred_at >= ? GROUP BY event_type""", (owner, cutoff),
        )}
        searches = [dict(row) for row in connection.execute(
            """SELECT search_term, COUNT(*) AS count,
                      SUM(CASE WHEN result_count = 0 THEN 1 ELSE 0 END) AS no_results
               FROM catalog_traffic WHERE owner_username = ? AND occurred_at >= ? AND event_type = 'search'
               GROUP BY search_term COLLATE NOCASE ORDER BY count DESC, search_term COLLATE NOCASE LIMIT 20""",
            (owner, cutoff),
        )]
        items = [dict(row) for row in connection.execute(
            """SELECT items.name, SUM(CASE WHEN catalog_traffic.event_type = 'item_view' THEN 1 ELSE 0 END) AS views,
                      SUM(CASE WHEN catalog_traffic.event_type = 'contact_click' THEN 1 ELSE 0 END) AS contact_clicks
               FROM catalog_traffic JOIN items ON items.id = catalog_traffic.item_id
               AND items.owner_username = catalog_traffic.owner_username
               WHERE catalog_traffic.owner_username = ? AND catalog_traffic.occurred_at >= ?
                 AND catalog_traffic.event_type IN ('item_view', 'contact_click')
               GROUP BY items.id ORDER BY views DESC, contact_clicks DESC, items.name COLLATE NOCASE LIMIT 20""",
            (owner, cutoff),
        )]
        sources = [dict(row) for row in connection.execute(
            """SELECT source_host, campaign_source, COUNT(*) AS count FROM catalog_traffic
               WHERE owner_username = ? AND occurred_at >= ? AND event_type = 'page_view'
               GROUP BY source_host, campaign_source ORDER BY count DESC, source_host LIMIT 20""",
            (owner, cutoff),
        )]
        recent = [dict(row) for row in connection.execute(
            """SELECT occurred_at, client_ip, source_host, campaign_source FROM catalog_traffic
               WHERE owner_username = ? AND occurred_at >= ? AND event_type = 'page_view'
               ORDER BY occurred_at DESC, id DESC LIMIT 50""", (owner, cutoff),
        )]
        filters = [dict(row) for row in connection.execute(
            """SELECT occurred_at, search_term, filters_json, result_count FROM catalog_traffic
               WHERE owner_username = ? AND occurred_at >= ? AND event_type IN ('search', 'filter')
               ORDER BY occurred_at DESC, id DESC LIMIT 50""", (owner, cutoff),
        )]
        daily = [dict(row) for row in connection.execute(
               """SELECT date(occurred_at, 'unixepoch') AS day,
                         SUM(CASE WHEN event_type = 'page_view' THEN 1 ELSE 0 END) AS page_views,
                         SUM(CASE WHEN event_type = 'item_view' THEN 1 ELSE 0 END) AS item_views,
                         SUM(CASE WHEN event_type = 'search' THEN 1 ELSE 0 END) AS searches,
                         SUM(CASE WHEN event_type = 'contact_click' THEN 1 ELSE 0 END) AS contact_clicks
                  FROM catalog_traffic WHERE owner_username = ? AND occurred_at >= ?
                  GROUP BY day ORDER BY day DESC LIMIT 91""", (owner, cutoff),
        )]
    for row in filters:
        row["filters"] = json.loads(row.pop("filters_json"))
    return {"counts": counts, "searches": searches, "items": items, "sources": sources, "recent": recent, "filters": filters, "daily": daily}
