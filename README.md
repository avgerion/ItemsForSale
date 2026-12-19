# Items for Sale

A small inventory app with a FastAPI API, SQLite storage, and a Bokeh public catalog. Item photos, owner-managed garage-sale events, and a private assisted-intake review flow are supported.

## Requirements

- Python 3.11 or newer
- An internet connection for installing the packages

## Run the server locally (Windows)

Open PowerShell in the project folder:

```powershell
Set-Location "C:\Users\avger\Offline\Documents\ItemsForSale"
if (-not (Test-Path .venv)) { py -m venv .venv }
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

Generate an owner password hash:

```powershell
python -m scripts.create_user
```

Run this module command from the project folder, not as `python scripts\create_user.py`; module execution keeps the project root available so it can import the `app` package.

Copy the printed JSON object into the `INVENTORY_USERS` line in `.env`, for example:

```dotenv
INVENTORY_USERS={"owner":"PASTE_THE_GENERATED_HASH_HERE"}
INVENTORY_DEFAULT_OWNER=owner
INVENTORY_AGENT_OWNERS={}
```

Do not commit `.env`. Each username is a separate inventory workspace. Before upgrading an existing database, stop the app and make a database/photo backup. Existing inventory is assigned to `INVENTORY_DEFAULT_OWNER` the first time the ownership migration runs; set it to the account that should keep the current inventory before starting the updated app. Keep owner usernames stable because they identify workspace ownership.

The default owner can also create a single-use, 24-hour code in **Account invitations**. Share the code privately; the recipient enters it at `/signup` to create a separate workspace. New accounts are stored in SQLite with password hashes; existing `.env` accounts continue to work. A registered username must not also be added to `INVENTORY_USERS`. This initial invitation flow does not provide password reset, email verification, self-service helper management, or login rate limiting. Do not treat it as ready for unrestricted public signup or a large shared service.

To grant an agent access to another account's workspace, give the agent their own entry in `INVENTORY_USERS`, then map that account to one or more owner usernames. For example, `INVENTORY_AGENT_OWNERS={"helper":["owner"]}` gives `helper` view and edit access to `owner`'s workspace. A user can select their own or a granted workspace in the management page. These grants are configuration-managed, not self-service, and take effect after restarting the server. Do not use the same login for separate people.

The root catalog's **Item list** shows the default owner, while **Discover visually** searches published, available items across sellers. Filter by seller, category, condition, and asking price; tap a chart dot to highlight its item and open the seller's page for details and contact. Each seller's page at `/catalog/<username>` remains scoped to that seller. Only explicitly published listings and selected product photos appear in discovery; sale events stay on their seller's page. Savings comparisons are unavailable because price research is private and may not reflect current prices. Admin records, staged intake photos, private photos, notes, and storage locations remain private to the owner and configured agents. Backups downloaded or saved from the management page contain only the selected workspace's records and associated photos. Category names are scoped to each workspace.

The owner workspace uses a sign-in page and an HTTP-only, server-side session cookie, so it works in browsers that do not show HTTP Basic Auth prompts. Sessions expire after 12 hours and are revoked when you sign out. Only a hash of each random session token is stored in the SQLite database.

Set `PUBLIC_CATALOG_URL` to the public HTTPS catalog base URL when deployed; contact messages include a link to the relevant user's catalog when configured. The root catalog is the default owner's catalog; other users' catalogs are available at `/catalog/<username>`. Locally, the public page remains usable without this setting.

Start the development server in PowerShell:

```powershell
.\.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8000 --reload
```

In VS Code, use **Terminal → Run Task → Start Inventory Server** to start the same app. The app serves the FastAPI routes and Bokeh pages from one server; no separate frontend server is needed. **Check Inventory Server Health**, **Run Inventory Tests**, and **Project Status and Next Steps** are available from the same task menu.

Keep that PowerShell window open while using the app. The server runs in the foreground; closing the window or pressing **Ctrl+C** stops it. `127.0.0.1` is loopback, so these URLs work only on the same computer and only while the server is running.

- Public catalog: <http://127.0.0.1:8000/>
- Private management: <http://127.0.0.1:8000/manage>
- API schema: <http://127.0.0.1:8000/docs>
- Health: <http://127.0.0.1:8000/health>

Check that the server is responding from a second PowerShell window:

```powershell
Invoke-RestMethod http://127.0.0.1:8000/health
```

It should return `status: ok`. If the connection is refused, confirm the first PowerShell window is still running and check its startup error output. If port 8000 is already in use, stop the other server or choose another port, then use that same port in the URLs.

To check that the `.env` account list is being read, use this PowerShell here-string (it prints usernames only, never password hashes):

```powershell
@'
import json
from dotenv import dotenv_values

users = json.loads(dotenv_values(".env").get("INVENTORY_USERS") or "{}")
print("Configured users:", ", ".join(users) if users else "NONE")
'@ | python -
```

The `--reload` option is for local development. Do not use the development server as an internet-facing production host.

### Hosting publicly and HTTPS

For a complete Raspberry Pi deployment procedure with commands for DNS, the router, Uvicorn/systemd, Caddy, production HTTPS, and USB backup storage, see [Raspberry Pi public deployment guide](./RASPBERRY-PI-DEPLOYMENT.md).

### Updating the public server

Test changes locally, then commit and push the verified code to `main`. The local development app does not update itself. On the public Raspberry Pi, the primary owner can use **Backups → Update server** to fetch and fast-forward to `origin/main`, refresh Python dependencies, restart the service, and verify its health. The update refuses to overwrite a dirty or diverged checkout and creates a full pre-update data archive first. It uses `INVENTORY_BACKUP_DIR` when configured; otherwise it stores archives in `INVENTORY_DATA_DIR/system-update-backups`. For a backup directory inside a mounted volume, set `INVENTORY_UPDATE_BACKUP_MOUNT_DIR` to the actual mount point. Otherwise the updater requires `INVENTORY_BACKUP_DIR` itself to be a mount point. The updater refuses to proceed if the specified mount is absent. These archives contain private inventory and photos.

On an existing Pi installation, pull the new code and run `sudo bash /opt/items-for-sale/scripts/deploy.sh` once to install the restricted updater service and sudoers rule. The web app can start only that fixed systemd service; it cannot run arbitrary shell commands or write the source tree. Updates briefly interrupt service. If one fails, inspect `sudo journalctl -u items-for-sale-update -n 100 --no-pager` and the app service logs, then use the pre-update archive or perform the documented manual recovery. The updater is available only to the configured default owner and is disabled on local development hosts.

An HTTPS **reverse proxy** (for example, Caddy or Nginx) is a web server placed in front of this app. The public DNS name points to your network's public IP; the router forwards HTTPS traffic to the proxy, which obtains/uses a TLS certificate, encrypts the browser-to-server connection, and forwards requests to Uvicorn over a private local connection. Only the proxy should accept public web traffic; keep Uvicorn, the SQLite database, and photo directories inaccessible from the internet. A changing home IP may require dynamic DNS, and carrier-grade NAT may prevent router port-forwarding.

A **secure tunnel** uses a client program on your server to make an outbound connection to a tunnel provider. The provider gives you a public HTTPS address and forwards requests through that connection to your app, so you generally do not open inbound router ports. This can work around carrier-grade NAT, but traffic passes through the tunnel provider, so review its account access controls, logging, privacy, reliability, and terms. Configure the tunnel to reach only the local app and enable any available access restrictions.

Both approaches provide public HTTPS; neither automatically secures the app, installs it as a reliable service, or backs up your data. In `APP_ENV=production`, admin routes reject requests the app sees as non-HTTPS, and auth cookies are marked `Secure`. Configure the proxy/tunnel and Uvicorn's trusted forwarded-protocol handling so the app sees the original HTTPS scheme. Do not trust forwarded headers from arbitrary clients. Verify the public catalog and admin sign-in over HTTPS before setting `APP_ENV=production`, then verify administration still works; never expose the SQLite database, uploads directory, or Uvicorn port directly.

The sign-in form protects the management page and admin API; HTTP Basic credentials remain supported for API clients. Use a strong, unique password for every account, keep `.env` private, and restrict administration with the proxy/tunnel access controls where practical. A Raspberry Pi 3 can be a small, low-traffic host, but its limited memory and older CPU make dependency installation, local OCR, image processing, and concurrent traffic slower. Use reliable power and storage, preferably a USB SSD or high-endurance card, and test unattended restarts and backups before relying on it.

## Owner workspace

The `/manage` workspace provides an inventory dashboard with listing search and category/status filters, item create/edit and publication controls, private storage notes, photo upload and visibility management, owner-managed categories, garage-sale event scheduling, and assisted intake. Product images can be explicitly published; package/barcode photos remain private. The dashboard and its API are protected by the configured accounts. Each account sees only its own workspace unless `INVENTORY_AGENT_OWNERS` explicitly grants access to another user's workspace.

Items may be marked **Scratch and dent**; use the description and public photos to explain any damage.

On desktop, Inventory uses the available width and its item table scrolls independently, keeping column headings and any horizontal scrollbar accessible for long lists. The item editor and photo controls are below the table; use a row's **Edit** or **Photos** button to jump to them. On phones, the table can still be scrolled horizontally.

### Traffic insights

The private **Traffic insights** screen shows the last 90 days of catalog page views, item-card views, search terms and filter changes, contact-link clicks, referring hosts, optional `utm_source` values, and recent visitor IP addresses. Daily totals use UTC dates. A card view means at least 10% of a card entered the visible browser viewport, counted once per item per page load; contact clicks do not confirm a message was sent. Search and filter changes are recorded after a one-second pause. Counts are not unique visitors or sales and may include the owner, repeat visitors, and bots; blocked JavaScript or network failures can cause undercounting. They cannot establish why an item did not sell.

The root catalog's page views, searches, and filters belong to the default workspace; item-card views are attributed to the item's seller, including in shared discovery. Seller-specific pages and reports are scoped to that seller and authorized helpers. Add a label such as `?utm_source=community-board` to a catalog link to compare traffic sources. Only the referring hostname, not its path or query, is saved. Search terms and campaign labels can contain sensitive text; protect access to the admin account and database. A notice on the public catalog describes collection. Approximate location is not collected or inferred.

The app records the client address provided by the web server, not arbitrary forwarded headers. Behind Caddy, use the documented loopback-only Uvicorn proxy trust configuration; otherwise the address may be the proxy rather than the visitor. Records expire after 90 days and are purged at startup and hourly while the server is running. Workspace backup ZIPs exclude traffic records, but full server/system backups may contain older records and must be managed separately. No historical traffic is available before this feature is deployed.

In **Categories**, add subcategories under an existing category, such as Lighting → Pendant lights. Select one when creating or editing an item. The optional finish field accepts new values (for example, brushed nickel) and suggests finishes already used in that workspace. Buyers can search and filter by subcategory and finish; these fields are public on published listings. Changing a category clears the selected subcategory in the editor. Existing items remain in their current category until edited.

In **Sale events → Public catalog contact**, save a text number and/or email address for item inquiries. These details are public and each link opens the buyer's own messaging app; the site does not send or store messages. Until the form is saved, item links use an upcoming event's contact if available. Saving both fields blank disables item contact links; event contacts remain separate.

Drop JPEG, PNG, or WebP files onto the photo drop areas in **Assisted intake** or **Inventory → Photos**, or use the existing file picker. In intake, choose the photo type before dropping; in inventory, select an item and upload one photo at a time. Dropped files are not uploaded until you stage the intake or choose **Upload photo**. For an image dragged from another website, the browser may need to download its direct image URL; some sites or browsers block this. If it fails, save the image to your device and choose or drop that file instead. Only explicitly marked product photos can be public.

Inventory's **Delete** action permanently removes a listing, its photos, label, and research after confirmation. A granted helper can delete items in the workspace they can manage; use backups if a deletion must be recovered.

### Inventory labels and sales

The private **Overview** shows potential sale value at asking prices for all unsold units, including reserved units, drafts, and hidden items. Public and available, draft, hidden, and reserved subtotals include unit counts; these groups can overlap and should not be added together. Values are estimates, not guaranteed proceeds.

Each listing has a unique, permanent inventory number, separate from a manufacturer's UPC. Existing listings receive numbers when the updated database first starts. All units in a listing share its number; print as many copies as needed. Back up the database before upgrading and keep the updated database in backups: restoring a backup from before numbers were assigned can make later-printed labels unrecognizable.

In **Inventory**, sort by added or modified date, select listings individually or select all filtered listings, and choose **Print selected**. Selections persist across filters; **Clear selection** clears them. Choose either copies per selected listing or one label per remaining unit (available and reserved, excluding sold); sold-out listings are skipped in the latter mode. Quantities are read when previewing, and a preview is limited to 100 listings and 500 labels. The public catalog also offers owner sign-in and printing for an item or selected rows; private inventory is still accessible only to authorized users. Select a 2-by-2, 4-by-6, or 4-by-8 grid (columns by rows), or enter a custom grid, margins, gaps, copies, and starting position. These presets are grid counts, not guaranteed dimensions for a particular label product: match the settings to your stock. If the price or inventory number does not fit, choose a larger label. Preview on US Letter paper, print at **actual size / 100%**, disable fit-to-page and browser headers/footers, and test alignment on plain paper before using labels. The printer must support the configured printable margins.

On **Print labels**, select items needing labels to pick up to 100 new or modified listings, including photo changes. Existing listings start in this list because earlier print history is unavailable. In remaining-unit mode, the selection skips sold-out listings. Previewing does not clear the list: after the print dialog closes, confirm that the labels printed successfully. Listings changed since the preview, and sold-out listings skipped in remaining-unit mode, remain in the list. Browser confirmation records your answer; it cannot verify the printer.

In **Scan sale**, use the camera to scan an inventory QR label live when the browser supports it. Otherwise capture or upload a label photo for local server-side decoding, or type the printed number. Camera access generally requires HTTPS on a phone; browser permissions and camera hardware also apply. No external barcode service is used, but the browser must be connected to this server.

Scan sale also looks for existing inventory using a product barcode, model, or manufacturer part number, typed or captured in a photo. When no barcode is found, the photo fallback uses local Tesseract OCR if installed; OCR suggestions need verification. Select among possible matches before recording a sale. Matching is exact and limited to the currently loaded workspace; a failed match does not prove that the item is absent.

Review the item, choose available or reserved stock, enter the quantity sold, and confirm. An item with remaining available units stays in the public catalog; a depleted or sold listing does not. Re-scan if inventory changed before confirmation. An already-open public catalog is a snapshot and needs a refresh to reflect sales. The printed price is a snapshot too: reprint labels after a price change.

### Electronic labels: CYD prototype

For the API contract, device polling, and error handling, see [Electronic shelf label API](./ESL-API.md).

Prices remain manual; there is no automatic markdown. **Electronic labels** creates a device credential and assigns one display to an item. The credential is shown once; copy it privately into the device configuration. It is not shown again. An owner or authorized helper may manage displays in the selected workspace. Revoking a device immediately invalidates its credential, but cannot clear its screen: clear the screen physically.

Choose the original text display, a generated product label with an inventory-number QR code, or upload a custom image. Uploads are resized to fit the CYD. Rebuild and flash existing devices before selecting an image mode. Uploaded images are static and do not reflect later price or availability changes; update them manually or use a generated label. Always check the physical display before a sale.

The ESL API runs with the existing FastAPI server. Item name, condition, asking price and availability changes atomically advance a display version in SQLite; unlinking or deleting an item requests a blank/unassigned display in text and generated-label modes. Custom images stay visible until changed. The CYD keeps an outbound HTTPS long poll open; the prototype checks for new versions approximately once per second and retries failures after five seconds. Pending changes survive server restarts and coalesce to the latest state. The device reports the version after it draws the screen. **Refresh status** shows `pending`, `updated`, `offline`, or `failed`; an offline or disconnected screen can retain an old price. Check physical displays at checkout. An acknowledgement indicates firmware drawing, not independent verification of the display hardware. Measure Raspberry Pi load before deploying many displays.

The prototype targets an ESP32-2432S028R with an ILI9341 display and the pins in `firmware/cyd/platformio.ini`. Board variants differ; verify the wiring and display before use. To build and flash with PlatformIO:

1. Copy `firmware/cyd/include/ifs_device_config.example.h` to `firmware/cyd/include/ifs_device_config.h`. Set Wi-Fi credentials, the server's public `https://` base URL, the one-time device credential, and the trusted PEM CA certificate for that server. The configuration is ignored by Git; the firmware image also contains these secrets, so protect the board and build files.
2. Install PlatformIO Core in a suitable Python environment, then from the repository root run `pio run -d firmware\cyd` and `pio run -d firmware\cyd -t upload`. Use `pio device monitor -d firmware\cyd` for non-secret error messages.
3. Assign the display to an item, wait for the connection and refresh its status. Change the item's price and verify the actual screen. The board needs network access to the HTTPS server and an NTP server for certificate validation. It does not expose an inbound device API.

Production device connections require HTTPS with a trusted certificate. `ESL_ALLOW_INSECURE_HTTP=1` is available only in development for local API tests; never use real credentials over HTTP. Configure the production reverse proxy to forward the HTTPS scheme only from trusted proxies. The service currently supports one display per device credential; a multi-display BLE access point, BLE commissioning, and a hardware-verified CYD release remain future work.

### ESPHome CYD with touchscreen setup

The alternative [ESPHome configuration](./firmware/esphome/cyd.yaml) targets the supplied Sunton ST7789V/XPT2046 wiring, not the ILI9341 variant used by the earlier PlatformIO prototype. It is not interchangeable with other board revisions. ESPHome 2026.11.0 or newer, the ESP32 toolchain, and an initial USB flash are required. The configuration uses ESP-IDF, certificate-verified HTTPS, an encrypted ESPHome API and encrypted OTA updates. Home Assistant is optional. Do not expose the device's ESPHome ports to the internet; use it on a trusted network.

1. Copy `firmware/esphome/secrets.example.yaml` to `firmware/esphome/secrets.yaml` and replace both placeholders with unique per-device secrets. Generate an ESPHome API key with `python -c "import base64, secrets; print(base64.b64encode(secrets.token_bytes(32)).decode())"`. Use a separate, strong fallback AP password. Never commit or share the secrets file or firmware binary. The AP is configured to satisfy ESPHome but is not started automatically; provisioning is on the touchscreen.
2. Run `esphome config firmware/esphome/cyd.yaml`, then `esphome run firmware/esphome/cyd.yaml` and choose the USB device. Use the same private configuration and key for later encrypted OTA updates. Flash only the matching display revision.
3. Give your friend a separate account on the shared inventory server. In that account's **Electronic labels**, register a display and copy its one-time device token privately. Assign the display to an item in that account and select a display mode.
4. On the CYD, tap the setup screen, enter the Wi-Fi SSID and password, and tap **Connect Wi-Fi**. Enter the public HTTPS server base URL and the device token; choose **Show label**. Tap the display to return to setup. The keyboard supports printable ASCII; hidden networks and non-ASCII Wi-Fi credentials are not supported by this initial setup. XPT2046 calibration may need adjustment for each unit.

The URL and device token are stored on the device to survive a reboot; the password is retained by ESPHome's Wi-Fi provisioning. They are masked on screen, but ordinary ESP32 flash is not necessarily encrypted. Anyone with physical access may be able to extract them. Revoke the display credential before transferring or discarding a device and protect the board and OTA configuration. Images use an 8-bit display buffer to reduce memory use, so colors are approximate. A connection or image error shows a warning instead of acknowledging a version that was not drawn. Test image colors, QR readability, touch calibration, reconnection, and OTA on the actual device before relying on it; ESPHome configuration and firmware builds do not prove hardware behavior.

### Private system health

The default owner can open **System health** from management. Other accounts and helpers cannot access the dashboard. It reports application and database checks, disk and (on Linux) system memory, display connectivity counts, failed sign-in counts over 24 hours, and public HTTPS catalog and ESL endpoint probes when `PUBLIC_CATALOG_URL` is configured. The external ESL probe deliberately omits credentials and expects an authentication rejection. Probes verify reachability, not the ability of every device to display an item. Failures, unsupported metrics, and unconfigured probes are labeled explicitly. Failed sign-in counts omit usernames and IP addresses, are retained for seven days, and cannot detect or rule out a compromise. Use appropriate firewall, patching, backups, and independent security monitoring too.

For AI or other machine access, configure `MONITORING_TOKEN_SHA256` as the SHA-256 hex digest of a separately generated random token. For example, generate a random token privately with `python -c "import secrets; print(secrets.token_urlsafe(32))"`; compute its digest locally with `python -c "import getpass, hashlib; print(hashlib.sha256(getpass.getpass('Token: ').encode('ascii')).hexdigest())"`. Put only the digest in `.env`, restart the server, and give the token only to an authorized client. Request `GET /api/monitoring/health` with `Authorization: Bearer <token>` over HTTPS; the token grants access only to this read-only endpoint. Rotate it by replacing the digest and restarting. Production always requires HTTPS; `MONITORING_ALLOW_INSECURE_HTTP=1` is only for local development testing and must not be used with real tokens. `/health` remains the existing minimal public readiness check.

The documented Caddy site already proxies the whole application, including the device and monitoring paths. Validate your actual Caddy configuration and HTTPS routing before changing it; do not make device credentials or the detailed health dashboard public. See the [deployment guide](./RASPBERRY-PI-DEPLOYMENT.md).

### Assisted intake and provider integrations

Use **Assisted intake** to stage product, package, or barcode photos and manually enter/correct a UPC or manufacturer part number (MPN) before creating an inventory item. MPN is separate from Model. Staged photos stay on the server, are only available to signed-in admins, and expire after 48 hours. Discarding an intake deletes its staged photos.

Intake review flags possible existing items when an entered or suggested barcode, or an entered product-page URL, exactly matches one in the current workspace. Open a match to review its condition and edit its quantity. Matches are advisory; different conditions may warrant separate listings, and the app never automatically merges them.

In intake review, choose **Crop / rotate** on a photo. Use the slider or enter an angle in degrees (or use the 90-degree buttons), then drag around the text or barcode and save an edited copy. Changing the angle clears the crop selection. The original remains available; select the edited copy for the next local scan. Both copies are transferred privately to an item draft. Cropping can improve recognition, but OCR and barcode suggestions still need manual verification.

For the illustrated orange or yellow return-sticker layout, choose **Scan orange sticker** on a staged photo. The server locates the label, shows number-area crops in both orientations, and runs local Tesseract OCR when available. If OCR readings disagree, select a reading or type the number after checking the crop. Verify or correct every suggestion; test Home Depot or Lowe's searches, then use and save the number in the Home Depot field. The links are searches, not confirmed product matches, and a Home Depot number may not identify an item at Lowe's. Other sticker layouts, glare, and rotated or obscured text may need manual correction or cropping. The original photo remains unchanged and no image is sent to a provider. Without Tesseract (installation described below), enter the number manually from the crop.

Choose exactly one live method per run; results are appended so you can compare sources in sequence. Methods are selectable when their required input is present. Configure any required credentials or local software in `.env`; unconfigured methods report what setup is needed when run. For a live vision request, explicitly check the photos to send; unchecked photos are not included in the request. Local barcode/OCR processing runs on the server. Catalog and eBay requests use only entered identifiers and do not transmit photos.

Configure credentials in the local `.env` file using the names in `.env.example`; never put keys in browser code, source control, or a public page. Restart the server after changing provider settings.

- **Gemini vision:** `GEMINI_API_KEY`; optionally set `GEMINI_MODEL`.
- **OpenAI vision:** `OPENAI_API_KEY`; optionally set `OPENAI_VISION_MODEL`. This is a separately selected comparison, not an automatic second call.
- **GroqCloud vision:** `GROQ_API_KEY`; optionally set `GROQ_VISION_MODEL` (defaults to `qwen/qwen3.8-27b`). Requests use the official Groq Python SDK installed through `requirements.txt`. This is a separately selected comparison and accepts up to three photos per run.
- **UPCitemdb:** Uses its limited public trial endpoint if `UPCITEMDB_USER_KEY` is blank; paid keys can be configured with `UPCITEMDB_KEY_TYPE`. UPC/EAN is required; MPN-only lookup is not supported.
- **UPCDatabase.org:** Requires `UPCDATABASE_API_KEY`; UPC/EAN is required.
- **eBay active listings:** Requires eBay Buy/Browse API production credentials `EBAY_CLIENT_ID` and `EBAY_CLIENT_SECRET`; optionally set `EBAY_MARKETPLACE_ID`. Results are current listing asking prices, not completed sales.
- **Local barcode/OCR:** Installs the Python bindings through `requirements.txt`; also install the Tesseract OCR engine and set `TESSERACT_CMD` to its executable if it is not on `PATH`. No image is sent outside the server by this method.

eBay's official Browse API search returns active listings. Completed/sold-item search is not implemented because official Marketplace Insights access is restricted; the app does not scrape eBay pages or substitute active asking prices for sale prices. Provider failures, no matches, rate limits, and missing credentials are reported without deleting the intake or earlier results.

GroqCloud API error details are written to the server log in a bounded, redacted form to help diagnose provider-side failures.

Vision images are resized before transmission. A run accepts at most four selected photos and a total original upload size of 15 MB. Product-identification and OCR values remain suggestions; verify them manually. Select suggested fields and optional price evidence to carry them into the item form. **Create private draft** transfers staged photos as private photos, stores selected price evidence separately from the owner's asking price, and always creates an unpublished item.

Assisted intake also generates Home Depot, eBay, and Lowe's searches for entered and suggested barcode, MPN, and model values. Save a Lowe's or Home Depot product number to generate retailer searches; Home Depot numbers can also be tested at Lowe's. These are ordinary external search links, not retailer lookups. To save a match, open the search, confirm the result is the same product, paste its product-page URL, and select **Save confirmed match**.

Choose **Continue to private draft** to enter item details even if no provider was run or no suggested fields were selected. This saves any edited identifiers, carries checked links and evidence into the draft, and retains staged photos privately. Review the item name, category, condition, and asking price before creating the unpublished draft; store product numbers remain private.

In **Inventory → Edit**, use **Store references** to add, change, or remove product numbers and product-page URLs. Existing Lowe's `/pd/` and Home Depot `/p/` URLs on published, available listings are public regardless of the entered store name; review them for accuracy and remove any that should not be shared. The app does not independently verify matches or current prices. Other store references, product numbers, search identifiers, and price evidence remain private. Links must use HTTP or HTTPS without credentials; for the built-in Home Depot, Lowe's, and eBay store choices, the URL must be on that retailer's site and must not be a search page. Product numbers from intakes finalized before this feature cannot be recovered if they were not otherwise saved.

## Data and backups

By default, SQLite data and uploads are written to `data/`. `INVENTORY_DATA_DIR`, `INVENTORY_DB_PATH`, and `INVENTORY_UPLOAD_DIR` can override the storage locations. Back up both the database and uploaded photos together, and periodically verify restoration. A second local drive does not provide off-site disaster recovery.

The signed-in admin workspace has a **Backups** page:

- **Download backup ZIP** creates a consistent SQLite snapshot of the selected workspace plus its permanent item photos and private staged intake photos. Your browser downloads the archive to the computer you are using; use the browser's download settings to save it to a USB drive attached to that computer. No `.env` file, credentials, API keys, or login sessions are included. The archive does contain private notes and unpublished inventory, so protect it like the live database.
- **Save / replace server backup** writes a workspace-specific ZIP, such as `items-for-sale-owner-backup.zip`, to the directory configured by `INVENTORY_BACKUP_DIR`. Set this to a directory on the mounted USB drive (for example, `/mnt/inventory-backups` on Raspberry Pi OS). The app does not create the directory or verify that its filesystem is mounted, so verify the USB mount before saving. The app user needs write access. Each save replaces that workspace's previous archive atomically; copy older versions elsewhere if you want history.

Each archive contains a workspace-scoped `inventory.sqlite3`, its associated `uploads/` and `intake/` photos, and `backup-info.json`. Replacing the live database with a workspace archive restores only that user and removes other users' records; do not do this for a multi-user restore. For full multi-user recovery, back up the complete server data directory as described in [the Raspberry Pi deployment guide](./RASPBERRY-PI-DEPLOYMENT.md). Back up regularly and verify restoration periodically. A USB drive attached to the same server is convenient but is not off-site disaster recovery; keep another copy somewhere separate.

Workspace-scoped archives exclude registered accounts, invitations, and electronic-label records and credentials. Recreate device credentials after a workspace restore. Full-server backups contain account password hashes and device token hashes and must be protected as private data.

## Inventory behavior

- Categories and their one-level subcategories are owner-managed and start with Lighting, Tools, and Home.
- Condition values are New/sealed, Open box, Used/good, Used/fair, and For parts/untested.
- Availability values are Available, Reserved, Sold, and Hidden.
- Reserved and sold quantities cannot exceed total quantity. Available quantity is derived.
- Public catalog responses are an explicit allowlist. Draft, sold, hidden, and depleted listings are not public.
- Product photos are private unless explicitly marked public. Package and barcode photos remain private.
- The exact address of a garage-sale event is public only while the event is active. Expired events are omitted.
- Text and email actions open the buyer's messaging app; the app does not send or store messages.

## Tests

```powershell
python -m pytest -q
```

The overview's JavaScript calculation tests also require Node.js 18 or newer:

```powershell
node --test tests\test_overview.js
```
