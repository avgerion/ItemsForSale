# Electronic shelf label API

This document describes the **implemented** electronic shelf label (ESL) API. It runs in the existing FastAPI application under `/api/esl`; there is no separate ESL server process. The API supports the Wi-Fi CYD prototype, with one display per device credential. A BLE access point, BLE commissioning, and multiple displays per hub are not implemented.

See [README.md](./README.md#electronic-labels-cyd-prototype) for CYD setup and [app/esl.py](./app/esl.py) for the routes. When the application is running, its interactive FastAPI documentation is available at `/docs`.

## How updates work

1. An authorized owner or helper registers a display and receives its device credential once.
2. The owner or helper assigns the display to an item in the same workspace.
3. The device makes an outbound HTTPS request to poll for its desired content, draws the returned content, and reports the version it displayed on its next request.
4. A manual change to the item's name, condition, asking price, or availability advances the assigned displays' desired versions in the same SQLite transaction. Changing other item fields does not trigger a display update. Generated labels reflect these changes; uploaded images do not change automatically.
5. The device receives the latest desired version on a subsequent poll. Intermediate changes may be coalesced; the server does not promise to deliver every intermediate price.

Unassigning or deleting an item advances the desired version. In text and generated-label modes, it returns `content: null` to tell the device to show an unassigned screen. Custom-image mode keeps showing its uploaded image. Revoking a device deletes its record and credential immediately; it cannot instruct the revoked device to clear its screen. Clear that screen physically.

Prices are always changed manually. The ESL API does not calculate discounts or change inventory prices.

## Authentication and workspaces

There are two distinct kinds of credentials:

- **Management endpoints** require an authenticated account, using the existing browser session or HTTP Basic authentication. A browser session making a `POST`, `PUT`, or `DELETE` must include a same-origin `Origin` header. Production administration requires HTTPS.
- **Device polling** uses the device's own bearer token, not an account password or browser session. Only a hash of the token is stored. The token is returned when the device is created and cannot be retrieved later.

Management requests default to the signed-in user's workspace. An authorized helper can select a granted workspace with `X-Inventory-Owner: <owner-username>`. The device and assigned item must belong to that workspace. An inaccessible workspace, device, or item returns `404`.

Device polling requires HTTPS unless `ESL_ALLOW_INSECURE_HTTP=1` is explicitly set outside production. That exception is for local testing only: never send real credentials over HTTP. Configure the reverse proxy and trusted forwarded headers so FastAPI sees the original HTTPS scheme. Do not put credentials in source control, URLs, logs, or shared examples.

## Management endpoints

All examples use placeholders rather than actual credentials. JSON request bodies use `Content-Type: application/json`.

| Method and path | Purpose | Success |
| --- | --- | --- |
| `GET /api/esl/devices` | List devices in the selected workspace. | `200` with an array |
| `POST /api/esl/devices` | Register one display and issue its credential. | `201` |
| `PUT /api/esl/devices/{device_id}/assignment` | Assign or unassign an item. | `200` |
| `PUT /api/esl/devices/{device_id}/mode` | Select `text`, `label`, or a previously uploaded `image`. | `200` |
| `PUT /api/esl/devices/{device_id}/image` | Upload and select a custom image. | `200` |
| `DELETE /api/esl/devices/{device_id}` | Revoke and remove the device. | `204`, no body |

### Register a display

```http
POST /api/esl/devices
Authorization: Basic <base64-username-and-password>
Content-Type: application/json

{"name": "Garage display"}
```

The name is trimmed and must contain 1-80 characters. An example response is:

```json
{
  "id": "00000000-0000-4000-8000-000000000001",
  "name": "Garage display",
  "token": "<device-token>"
}
```

Device records returned by the list and update endpoints also include `display_mode`.

Copy the token privately to the device configuration. If it is lost, revoke the device and create another one. The list endpoint never returns device tokens.

### Assign or unassign an item

```http
PUT /api/esl/devices/00000000-0000-4000-8000-000000000001/assignment
Authorization: Basic <base64-username-and-password>
Content-Type: application/json

{"item_id": "<item-id>"}
```

Use `{"item_id": null}` to unassign it. Reassigning to the same item does not create a new version. The response is the current device record, in the same format as an entry in the list response.

### List and interpret device status

An example entry from `GET /api/esl/devices`:

```json
{
  "id": "00000000-0000-4000-8000-000000000001",
  "name": "Garage display",
  "item_id": "<item-id>",
  "desired_version": 3,
  "displayed_version": 2,
  "last_seen_at": 1800000000,
  "error": "",
  "status": "pending"
}
```

`last_seen_at` is Unix time in seconds, or `null` if the device has never polled. Status is evaluated in this order:

1. `offline`: no poll within the last 30 seconds, no previous poll, or the recorded time is in the future.
2. `failed`: the device is online and its most recent report contains a nonempty error.
3. `pending`: the device is online, has no reported error, and its displayed version differs from its desired version.
4. `updated`: the device is online, has no reported error, and the versions match.

An `updated` status means the firmware reported drawing that version; it is not independent proof that the screen is working. An offline device may retain an old price. Check physical displays at checkout.

### Change an item's price

Use the existing inventory API, not an ESL endpoint:

```http
PATCH /api/admin/items/<item-id>
Authorization: Basic <base64-username-and-password>
Content-Type: application/json

{"asking_price": 19.95}
```

This requires account authentication and workspace authorization. If the price actually changes, the database advances the desired version of each assigned display atomically with the item update. The public catalog's existing page is a snapshot and needs a refresh to show the change.

### Display modes and images

The default `text` mode retains the original device protocol. Set `{"mode":"label"}` on the mode endpoint to generate a 320-by-240 label from the assigned item's name, condition, price, availability, and inventory QR code. This QR contains the app's inventory number, not a manufacturer's barcode. An unassigned display shows the unassigned screen. Text may be clipped to fit; check the physical screen and QR readability.

Upload a custom JPEG, PNG, or WebP as multipart form field `file` to `PUT /api/esl/devices/{device_id}/image`. Images are limited to 10 MB and 40 million pixels, scaled to fit 320 by 240 on a white background, and stored privately in the database. Uploading selects `image` mode and advances the version. An existing image can be reselected with `{"mode":"image"}`; selecting it before uploading returns `422`. The assignment is retained when changing modes.

**Custom images are static:** item changes, sales, unassignment, and deletion do not alter the uploaded picture. It can therefore show an incorrect price or availability. Replace it manually or use generated label/text mode, and check the physical screen at checkout. Reflash existing CYDs with the image-capable firmware before choosing either image mode; older firmware cannot render these responses.

## Device polling

### Request

```http
POST /api/esl/device/poll
Authorization: Bearer <device-token>
Content-Type: application/json

{}
```

The body is required; `{}` requests the current content without acknowledging a version. The device token identifies the display, so this endpoint does not take a device ID or workspace header.

The optional report fields are:

| Field | Meaning |
| --- | --- |
| `displayed_version` | Positive integer the device has drawn. Omit it until a version has been drawn. The server rejects a value greater than the most recently marked delivered version or lower than the last acknowledged version with `409`. |
| `wait_version` | Positive integer representing the version the device already has. If it equals the current desired version, the server waits for a change for up to about 20 seconds, checking approximately once per second; otherwise it returns immediately. A timeout returns the current version. |
| `error` | Error text, at most 250 characters. It defaults to an empty string, so omitting it clears the previous reported error. |

An acknowledgement and a long poll can be combined:

```json
{"displayed_version": 2, "wait_version": 2}
```

The CYD prototype makes the next request after drawing a response. It retries failed requests after five seconds. Network outages, proxy timeouts, a device restart, or a server restart can delay updates; the latest desired version remains in SQLite.

### Response

```json
{
  "version": 3,
  "content": {
    "name": "LED pendant light",
    "condition": "open_box",
    "price_cents": 1995,
    "availability": "available"
  }
}
```

The price is an integer number of USD cents, not a floating-point dollar amount. The other content fields are inventory values. Conditions are `new_sealed`, `open_box`, `used_good`, `used_fair`, or `for_parts_untested`; availability is `available`, `reserved`, `sold`, or `hidden`. The current CYD shows a sold/hidden status instead of a price for those states.

For an unassigned display, the response is:

```json
{"version": 4, "content": null}
```

In generated-label or custom-image mode, the response instead contains `{"version": 3, "content": {"image": true}}`. Fetch `GET /api/esl/device/image?version=3` using the same bearer token and HTTPS requirements. The response is exactly 320 × 240 pixels, row-major RGB565 with the most significant byte first (`application/octet-stream`). If the version has changed since polling, it returns `409`; poll again. Do not acknowledge the version unless the entire image was received and drawn. A custom device must implement this image protocol explicitly.

Text mode sends only the four shown item fields, including for unpublished items. Generated labels additionally contain the private inventory number. Uploaded images contain whatever the owner selected. Private notes, storage locations, inventory photos, and account details are not automatically included.

### Errors and recovery

- `401`: missing, invalid, or revoked device credential, or missing/invalid management authentication.
- `403`: HTTPS is required or a session request is not same-origin.
- `404`: the selected workspace, device, or item is not available to the account.
- `409`: the reported displayed version is outside the server's accepted range.
- `422`: invalid or missing request fields.
- `503`: administration is disabled because no accounts are configured.

On a polling failure, do not report an undrawn version. Retry with bounded backoff and retrieve the latest state after reconnecting. The prototype displays an offline warning after a failed request or lost Wi-Fi; other devices may behave differently. If a device was revoked, it must be registered and configured with a new credential.

## Current boundaries

- The image mode targets the CYD's 320-by-240 RGB565 screen; it does not provide a general-purpose display editor or automatically adapt to other screen sizes.
- The server supports one display per device credential. Future BLE hubs will need their own multi-display and commissioning integration; simply supporting Bluetooth 5.4 does not make a hub compatible.
- Workspace-scoped backups exclude ESL records and credentials. Full-server backups contain device token hashes and must be protected.
- The CYD firmware has been compiled but not yet verified on physical hardware. Raspberry Pi performance under a realistic number of simultaneous long polls has not been measured.
