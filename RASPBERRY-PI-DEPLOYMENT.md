# Raspberry Pi public deployment guide

This guide describes one small, single-server production setup:

- A Raspberry Pi running Raspberry Pi OS 64-bit.
- This application served by Uvicorn on loopback only.
- Caddy as the public HTTPS reverse proxy.
- A domain name pointed at your home network. Several domains or subdomains can share the one public IP address; Caddy routes each request to the right site by hostname (see "Host multiple sites behind one public IP").
- The OS, application source, and Python environment on the Pi's microSD card; the inventory database, item photos, and intake photos on a USB drive mounted at `/mnt/items-for-sale`.
- A separate backup destination. Backups stored on the same USB drive do not protect against that drive failing.

Commands assume Raspberry Pi OS/Debian and a local console or trusted LAN SSH session. Replace example names, paths, addresses, and UUIDs with your own. Do not paste passwords, password hashes, or API keys into shared messages or source control.

## 1. Confirm the prerequisites

Before installing anything, collect:

- The Pi model, power supply, and a reliable storage device. A Pi 3 can serve a small, low-traffic catalog, but has limited memory and CPU; OCR, image resizing, and package installation may be slow.
- A wired Ethernet connection if possible.
- A domain name you control, such as `example.com`, and the subdomain you want, such as `items.example.com`.
- Access to the router's DHCP reservation, firewall, and port-forwarding settings.
- Whether your ISP connection has a reachable public IP address.

### Check for carrier-grade NAT

1. Find the router's Internet/WAN IPv4 address in its status page.
2. From a device on the home network, find the public IPv4 address seen by the internet using a reputable IP-check service.
3. Compare the two addresses. If they differ, or the router's WAN address is in a private range (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`) or the shared carrier range (`100.64.0.0/10`), inbound port forwarding may not work. Ask the ISP whether a public IPv4 address is available.
4. If a reachable address is unavailable, stop the port-forwarding plan here. Use a secure tunnel or a host with a public address instead. Review the tunnel provider's privacy, access controls, logging, and terms.

Do not expose SSH or Uvicorn to the public internet as a workaround.

## 2. Install and update Raspberry Pi OS

1. Use Raspberry Pi Imager to install a current **64-bit Raspberry Pi OS Lite** release supported by the Pi. Enable SSH in Imager only if you need it, and use a strong password or SSH key.
2. Boot the Pi, connect it to the home network, and apply updates:

   ```bash
   sudo apt update
   sudo apt full-upgrade
   sudo reboot
   ```

3. After reboot, check the architecture and Python version:

   ```bash
   uname -m
   python3 --version
   ```

   Prefer `aarch64` and Python 3.11 or newer. The app requires Python 3.11+. If the OS provides an older Python, use a supported OS/Python installation method rather than changing the system Python in place.

4. In the router, create a DHCP reservation for the Pi's Ethernet MAC address so its **private LAN address** remains stable. This is not the same as a public IP address.
5. Prefer a reliable power supply and a USB SSD or high-endurance storage for ongoing use. Keep the SD card or another separate device available for recovery.

### Prepare the USB data drive

Attach a reliable USB SSD or drive. Use an **ext4** filesystem for Linux permissions and SQLite reliability. These steps mount an existing ext4 partition; they do not format it. Formatting erases data, so do not format a drive that contains anything you need.

1. Identify the USB partition, filesystem, and UUID:

   ```bash
   lsblk -f
   ```

2. Create the mount point and add an `/etc/fstab` entry using the partition's actual UUID:

   ```bash
   sudo mkdir -p /mnt/items-for-sale
   sudo vi /etc/fstab
   ```

   Add this line, replacing the UUID with the actual UUID of the ext4 partition:

   ```fstab
   UUID=REPLACE_WITH_ACTUAL_UUID /mnt/items-for-sale ext4 defaults,nofail,x-systemd.device-timeout=10s 0 2
   ```

3. Verify and mount the drive:

   ```bash
   sudo findmnt --verify
   sudo mount /mnt/items-for-sale
   mountpoint /mnt/items-for-sale
   df -h /mnt/items-for-sale
   ```

   Confirm the mount point reports as mounted and the expected USB filesystem is shown. `nofail` lets the Pi boot if the drive is absent; the application service will be configured to require this mount, so it will not silently store inventory on the microSD card.

### Connect to the Pi over SSH

From PowerShell on Windows, Terminal on macOS, or a Linux terminal, connect with:

```bash
ssh <username>@<pi-lan-ip>
```

Replace `<username>` with the account name you created in Raspberry Pi Imager, and `<pi-lan-ip>` with the Pi's private address shown in your router's device list. For example:

```bash
ssh alex@192.168.1.25
```

Current Raspberry Pi OS installations do not necessarily have a default `pi` account. SSH must be enabled during setup or on the Pi. On the first connection, SSH may ask you to confirm the host key; if you can, verify its fingerprint from the Pi's local console before accepting it. Use this command only from your trusted LAN; do not expose SSH to the public internet.

To connect from Windows PowerShell using your private key, specify it with `-i`:

```powershell
ssh -i "$env:USERPROFILE\.ssh\id_ed25519" alex@192.168.1.25
```

Replace the key path, username, and address with yours. Point `-i` at the private key file (for example, `id_ed25519`), not its `.pub` file. If you have a separate OpenSSH user certificate, specify both files:

```powershell
ssh -i "$env:USERPROFILE\.ssh\id_ed25519" -o CertificateFile="$env:USERPROFILE\.ssh\id_ed25519-cert.pub" alex@192.168.1.25
```

## 3. Install the application and create its service account

This step uses `scripts/deploy.sh` for the application installation. The remaining setup in this guide is performed manually; the script does not configure the network, Caddy, public HTTPS, or application credentials.

Install system packages used by Python, Git, and the deployment script:

```bash
sudo apt install --yes git python3-venv python3-pip python3-dev build-essential curl sudo
sudo apt install --yes tesseract-ocr
```

Tesseract is optional. It enables local OCR; it does not enable the vision providers. Python package installation may take time on a Pi 3. If a dependency cannot install, record the exact package/build error and resolve compatibility before making the site public.

Clone the repository into the deployment directory and run its installer:

```bash
sudo git clone https://github.com/avgerion/ItemsForSale.git /opt/items-for-sale
cd /opt/items-for-sale
sudo bash scripts/deploy.sh
```

`deploy.sh` automates these application setup tasks:

- Creates the `items-for-sale` system account/group and the installer's default data directory at `/var/lib/items-for-sale`. The app will use the USB data directory configured in step 4 instead.
- Creates `.venv` and installs `requirements.txt`.
- Creates `.env` from `.env.example` only if `.env` does not already exist, and sets its data directory.
- Installs/enables the Uvicorn systemd service if it does not already exist.
- Installs the root-owned update service and narrow sudoers rule used by the admin **Update server** button.
- Restarts the app service after installation when an owner account is configured.

The script does **not** configure `.env` credentials, create the owner password hash, install/configure Caddy, set up DNS/router/firewall rules, enable production HTTPS checks, or mount/configure USB storage. It also does not run `git pull`. On an existing checkout, pull the desired commit yourself before running the script. It preserves an existing `.env` and existing app service unit.

The source and virtual environment are root-owned and readable by the service group, so the app process cannot modify its code or dependencies. Keep runtime data and backups outside the source tree.
The installer and updater restore service-group read/traverse access on the application and virtual environment after installing files, without making them writable by that group or accessible to other users.

## 4. Configure persistent application data and credentials

The installer creates `/var/lib/items-for-sale` and creates the private environment file on first run. The app's live inventory data will be on the USB drive instead. Edit the environment file:

```bash
sudo vi /opt/items-for-sale/.env
```

Set at least:

```dotenv
APP_ENV=development
INVENTORY_DATA_DIR=/mnt/items-for-sale/data
INVENTORY_BACKUP_DIR=/mnt/items-for-sale/backups
INVENTORY_UPDATE_BACKUP_MOUNT_DIR=/mnt/items-for-sale
INVENTORY_DEFAULT_OWNER=owner
INVENTORY_USERS={}
INVENTORY_AGENT_OWNERS={}
PUBLIC_CATALOG_URL=https://sale.beyondthesystem.com
```

Keep `APP_ENV=development` until the HTTPS proxy is working and the admin checks in step 9 are complete.

Verify the USB is mounted, then create the data and backup directories with permissions for the service account:

```bash
mountpoint -q /mnt/items-for-sale || { echo "USB drive is not mounted; stop here."; exit 1; }
sudo install -d -o items-for-sale -g items-for-sale -m 750 /mnt/items-for-sale/data /mnt/items-for-sale/backups
```

The guard stops before directory creation if the USB is not mounted; otherwise the directories would be created on the microSD card.

For an existing installation currently storing its data in `/var/lib/items-for-sale`, stop the service and copy the full data directory to the USB before starting the updated app. Keep the original directory as a rollback until you have verified the inventory and photos:

```bash
sudo systemctl stop items-for-sale
sudo tar -C /var/lib -czf "/mnt/items-for-sale/backups/items-for-sale-before-usb-$(date +%Y%m%d-%H%M%S).tar.gz" items-for-sale
sudo cp -a /var/lib/items-for-sale/. /mnt/items-for-sale/data/
sudo chown -R items-for-sale:items-for-sale /mnt/items-for-sale/data
```

Make the application service require the USB mount. This prevents a missing drive from causing the app to create a new, empty database on the microSD card:

```bash
sudo systemctl edit items-for-sale
```

Add this drop-in content in the editor:

```ini
[Unit]
RequiresMountsFor=/mnt/items-for-sale/data
```

Save and exit the editor, then reload systemd:

```bash
sudo systemctl daemon-reload
```

Do not set `INVENTORY_DB_PATH`, `INVENTORY_UPLOAD_DIR`, or `INVENTORY_INTAKE_DIR` to locations on the microSD card. By default, the database and both photo directories are created under `INVENTORY_DATA_DIR`.

Generate the owner's password hash without putting the password in shell history:

```bash
cd /opt/items-for-sale
sudo -u items-for-sale .venv/bin/python -m scripts.create_user
```

The command prompts for the username and password and prints a JSON object. Copy that object into the `INVENTORY_USERS` line in `.env` (replacing `{}`). The password must be at least 14 characters. Use a strong, unique password.

Each configured username has a separate inventory workspace. Before the updated app's first startup, set `INVENTORY_DEFAULT_OWNER` to the account that should receive any inventory already in the database. To add a separate seller, generate another account hash and add it to `INVENTORY_USERS`. To let an agent work in a seller's workspace, add a mapping such as `INVENTORY_AGENT_OWNERS={"helper":["owner"]}`; this grants that agent view and edit access. Configure the grant on the server and restart the service. The app's root catalog shows the default owner's published items; other users' public catalogs use `/catalog/<username>`.

For an existing installation, make a full backup before installing/starting an updated version. The ownership migration assigns existing records to `INVENTORY_DEFAULT_OWNER`; set it to an account that exists in `INVENTORY_USERS` before startup. Keep usernames stable because they identify workspace ownership.

Workspace isolation is enforced in the database/API: item and event records, categories, intake records, and their photo links are scoped to the owner. The app currently keeps these records in one SQLite database and UUID-named photo directories rather than creating separate OS accounts or physical directories per seller. Public catalogs show only each owner's approved content, and each workspace's backup contains only that workspace's records and associated photos.

Optionally add provider credentials such as `GROQ_API_KEY` to `.env`. Do not put them in the Caddyfile, browser code, Git, or a public message. Restart the app service after editing `.env`.

Confirm the USB is still mounted and the service account can read the settings and write application data, then start the service:

```bash
mountpoint /mnt/items-for-sale
sudo -u items-for-sale test -r /opt/items-for-sale/.env && echo ".env readable"
sudo -u items-for-sale test -w /mnt/items-for-sale/data && echo "USB data directory writable"
sudo -u items-for-sale test -w /mnt/items-for-sale/backups && echo "USB backup directory writable"
sudo systemctl start items-for-sale
sudo systemctl status items-for-sale --no-pager
curl --fail http://127.0.0.1:8000/health
```

## 5. Run Uvicorn as a local system service

The installer writes `/etc/systemd/system/items-for-sale.service` with the settings below. `--host 127.0.0.1` ensures Uvicorn does not listen on the LAN or public interfaces. The proxy-header trust list is limited to loopback because Caddy will connect from this Pi. Do not change it to `*`. If you need to customize the unit, edit it directly; subsequent installer runs preserve an existing unit.

```ini
[Unit]
Description=Items for Sale application
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=items-for-sale
Group=items-for-sale
WorkingDirectory=/opt/items-for-sale
Environment=PYTHONUNBUFFERED=1
ExecStart=/opt/items-for-sale/.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
Restart=on-failure
RestartSec=5
UMask=0077

[Install]
WantedBy=multi-user.target
```

The USB mount requirement is configured separately as a systemd drop-in in step 4, so it does not appear in this base unit. The drop-in is preserved when the installer updates the base service.

Expected health response:

```json
{"status":"ok"}
```

If the service fails, inspect its logs before proceeding:

```bash
sudo journalctl -u items-for-sale -n 100 --no-pager
```

Test the local site from a device on the Pi's LAN if you choose, but Uvicorn should remain loopback-only. You can verify its listener with:

```bash
sudo ss -ltnp | grep ':8000'
```

It should show `127.0.0.1:8000`, not `0.0.0.0:8000` or the Pi's LAN address.

## 6. Prepare DNS and the router

Do this only after the local app works.

1. In your DNS provider, create **A records** for `home.beyondthesystem.com`, `sale.beyondthesystem.com`, and `treasure.beyondthesystem.com`, all pointing to your public IPv4 address. Ports 80 and 443 are forwarded once, to the machine running Caddy.
2. If your public IP changes, use a dynamic DNS updater that updates this record. Caddy obtains certificates but does not update your DNS records by itself.
3. Add an **AAAA record** only if you have working public IPv6 connectivity, the Pi and Caddy are reachable over IPv6, and your router/firewall permits inbound IPv6 web traffic. A stale or unreachable AAAA record can make some visitors fail to connect; remove it if you cannot support IPv6.
4. Wait for DNS to resolve and verify the A/AAAA records using your DNS provider or a DNS lookup tool.
5. In the router, forward TCP ports **80 and 443** to the Pi running Caddy (the Items for Sale Pi in this example). Remove any existing public 443 forward directly to Home Assistant; a typical router cannot send the same public port to both Caddy and Home Assistant. Do not forward port 8000, Home Assistant's port, the treasure server's port, or SSH (port 22) to the internet.
6. If using a host firewall, permit inbound TCP 80 and 443. Permit SSH only from your trusted LAN if needed. Configure and test the SSH allow rule before enabling a firewall remotely, so you do not lock yourself out.

If ISP/router networking prevents inbound traffic, stop here and use a tunnel instead. Do not expose Uvicorn directly.

## 7. Install and configure Caddy

Use Caddy's official Debian/Raspbian package repository so the packaged systemd service and updates are available. Confirm the current instructions at [Caddy's install page](https://caddyserver.com/docs/install) for your OS release. The stable Debian/Raspbian commands are:

```bash
sudo apt install --yes debian-keyring debian-archive-keyring apt-transport-https curl
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list
sudo chmod o+r /usr/share/keyrings/caddy-stable-archive-keyring.gpg
sudo chmod o+r /etc/apt/sources.list.d/caddy-stable.list
sudo apt update
sudo apt install caddy
```

Edit `/etc/caddy/Caddyfile`. Replace the sample `192.168.1.20` and `192.168.1.30` addresses with the reserved LAN addresses of the Home Assistant and treasure Pis, respectively, and change the upstream ports if those services use different ports:

```caddyfile
sale.beyondthesystem.com {
    encode zstd gzip
    reverse_proxy 127.0.0.1:8000
}

home.beyondthesystem.com {
    reverse_proxy https://192.168.50.48:8123 {
        transport http {
            tls_server_name home.beyondthesystem.com
        }
    }
}

treasure.beyondthesystem.com {
    reverse_proxy https://192.168.1.30:443 {
        transport http {
            tls_server_name treasure.beyondthesystem.com
        }
    }
}
```

Caddy terminates browser HTTPS and obtains/renews a public certificate for each hostname. The Home Assistant and treasure backends use HTTPS too; Caddy verifies their certificates against the hostname set by `tls_server_name`. Use a certificate trusted by the Caddy host and valid for that hostname. Do not add `tls_insecure_skip_verify`. If either backend uses a private CA or self-signed certificate, configure that CA as trusted by Caddy rather than disabling verification. Caddy's `reverse_proxy` passes the request information needed by the app; do not add broad custom `X-Forwarded-*` headers or configure Uvicorn to trust arbitrary sources.

The sale site's catch-all `reverse_proxy` already forwards the catalog, `/api/esl/device/poll`, `/api/esl/device/image`, and the protected monitoring routes. No separate unauthenticated device route is needed: the app requires a per-device bearer token over HTTPS. The detailed `/system-health` page requires the default owner account; `/api/monitoring/health` requires the separately configured monitoring token. Keep `/health` as the minimal public readiness endpoint. If your actual Caddyfile uses path-specific handlers, make sure these paths reach the app without bypassing its authentication, then validate the complete Caddyfile before reloading. Do not expose Uvicorn directly or log authorization headers.

Validate and reload:

```bash
sudo caddy validate --config /etc/caddy/Caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy
sudo systemctl status caddy --no-pager
sudo journalctl -u caddy -n 100 --no-pager
```

Caddy automatically obtains and renews publicly trusted TLS certificates and redirects HTTP to HTTPS when its hostname is public, DNS points to the server, ports 80/443 reach Caddy, and its data directory is writable and persistent. See [Caddy Automatic HTTPS](https://caddyserver.com/docs/automatic-https). Certificate issuance can fail until DNS and router forwarding are correct.

From a device outside your home network (such as a phone with Wi-Fi disabled), test all three sites:

- `https://sale.beyondthesystem.com/`
- `https://sale.beyondthesystem.com/health`
- `https://sale.beyondthesystem.com/manage`
- `https://home.beyondthesystem.com/`
- `https://treasure.beyondthesystem.com/`

The catalog and health check should load with a valid certificate; `/manage` should take an unauthenticated visitor to sign-in. Check Caddy logs if certificate issuance or proxying fails.

### Backend and Home Assistant setup

Caddy is the single public entry point: only it receives the router's public 80/443 forwards. The Home Assistant certificate remains on the Home Assistant server for Caddy's verified HTTPS connection to it; browsers see the public certificate managed by Caddy. If Home Assistant must continue presenting its existing certificate directly to browsers, it cannot also share the same public IP's port 443 with Caddy using an ordinary router port-forward. That requires a different public IP, a TLS/SNI-aware front end, or a nonstandard external port.

For Home Assistant, keep its HTTPS listener and certificate enabled on the LAN at port 8123 (or adjust the Caddy upstream if yours differs). Configure Home Assistant to accept forwarded requests only from the Caddy Pi's reserved LAN address. In `configuration.yaml`, merge these settings into any existing `http:` section rather than creating a duplicate:

```yaml
http:
  use_x_forwarded_for: true
  trusted_proxies:
    - 192.168.1.10
```

Replace `192.168.1.10` with the Caddy Pi's LAN IP and restart Home Assistant. Do not trust the whole LAN or expose the Home Assistant port through the router.

For the treasure server, reserve its LAN address and keep its HTTPS listener reachable from Caddy on the configured upstream port. Caddy-to-backend traffic remains encrypted and certificate-verified. Only the Caddy Pi should be exposed to the internet; do not forward either backend's port. Keep the app's `--forwarded-allow-ips=127.0.0.1` setting, and keep each site's secrets and data separate.

After each Caddyfile edit, run `sudo caddy validate --config /etc/caddy/Caddyfile` and `sudo systemctl reload caddy`, then test every hostname from outside your network. A mistake in one block can prevent reload for all sites, so validate before reloading.

## 8. Protect the USB data and backups

The application stores its database and item/intake photos under `/mnt/items-for-sale/data`; the server-side backup and update archives go under `/mnt/items-for-sale/backups`. These directories are on the same USB drive, so those archives are useful for recovery from mistakes but **are not protection against USB-drive failure**. Periodically copy backups to another drive or a trusted remote backup location.

Do not unplug or unmount the USB drive while the app is running. To safely detach it:

```bash
sudo systemctl stop items-for-sale
sudo umount /mnt/items-for-sale
```

After reconnecting the drive, mount it and start the app:

```bash
sudo mount /mnt/items-for-sale
mountpoint /mnt/items-for-sale
sudo systemctl start items-for-sale
```

If the USB drive is absent at boot, the app service is expected to fail rather than write data to the microSD card. After reconnecting and mounting the drive, start the service as above.

## 9. Turn on production HTTPS checks and verify

Do this only after the public HTTPS site has a valid certificate and the proxy is working.

1. Confirm Uvicorn is bound to `127.0.0.1:8000` and port 8000 is not forwarded in the router.
2. From the public HTTPS address, sign in, view the catalog, visit `/manage`, upload a test photo, and perform an admin action.
3. Edit `.env` and change:

   ```dotenv
   APP_ENV=production
   PUBLIC_CATALOG_URL=https://sale.beyondthesystem.com
   ```

4. Restart the app:

   ```bash
   sudo systemctl restart items-for-sale
   sudo systemctl status items-for-sale --no-pager
   ```

5. Sign out and sign in again over HTTPS. Confirm the browser remains authenticated and admin actions work. The app rejects admin requests it sees as HTTP and marks authentication cookies `Secure`; a proxy/scheme-forwarding error will make administration fail. Check Uvicorn and Caddy logs rather than disabling HTTPS enforcement.
6. Confirm plain HTTP redirects to HTTPS and never exposes admin cookies over HTTP.

`APP_ENV=production` does not enable TLS, configure Caddy, create accounts, or install the application as a service. Those are separate steps above.

### Verify inventory labels on a phone

After upgrading, sign in over the public HTTPS address on the phone and open **Scan sale**. Grant camera permission and test a printed inventory QR label. Live scanning depends on browser support; use photo capture/upload or manual number entry if it is unavailable. The phone must reach this server, but label generation and photo decoding do not use a cloud barcode service. Print a test sheet at Letter size and 100% scale with headers, footers, and fit-to-page disabled; match margins and gaps to the label stock and printer.

The database stores each listing's inventory number. Back up before upgrading and retain a backup after numbers have been assigned. Restoring a pre-upgrade backup may assign different numbers, so labels printed after that backup may need to be reprinted.

## 10. Create and test backups

1. Sign in at `https://sale.beyondthesystem.com/manage` and open **Backups**.
2. Choose **Download backup ZIP** to save the selected workspace's archive to the computer/browser you are using.
3. Confirm the page reports the server backup directory is available and choose **Save / replace server backup**. This creates/replaces a selected-workspace archive such as `/mnt/items-for-sale/backups/items-for-sale-owner-backup.zip`.
4. Copy backups to a separate drive or trusted remote location. The same USB drive holds both live data and these server-side archives, so it is not an independent backup.
5. The ZIP contains only the selected workspace's `inventory.sqlite3` records and associated `uploads/` and `intake/` photos; it contains private notes and unpublished inventory, so protect it. It is not a full multi-user database backup.

For disaster recovery of a multi-user installation, use a trusted server-operator backup of the entire data directory while the service is stopped. This captures every workspace and its photos without exposing the other users' records through the application UI:

```bash
sudo systemctl stop items-for-sale
sudo tar -C /mnt/items-for-sale -czf "/mnt/items-for-sale/backups/items-for-sale-data-$(date +%Y%m%d-%H%M%S).tar.gz" data
sudo systemctl start items-for-sale
```

Keep that archive restricted because it contains every user's private data. Back up the deployment configuration and source separately; never put `.env` secrets in an unencrypted archive.

For multi-user disaster recovery, restore the full data-directory archive as follows:

1. Inspect the archive and confirm it contains `data/`:

   ```bash
   DATA_BACKUP=/path/to/items-for-sale-data-backup.tar.gz
   sudo tar -tzf "$DATA_BACKUP" | sed -n '1,20p'
   ```

2. Confirm the USB drive is mounted, stop the service, and rename the current USB data directory for rollback:

   ```bash
   mountpoint /mnt/items-for-sale
   sudo systemctl stop items-for-sale
   sudo mv /mnt/items-for-sale/data "/mnt/items-for-sale/data-before-restore-$(date +%Y%m%d-%H%M%S)"
   ```

3. Restore the full directory, correct ownership, and verify:

   ```bash
   sudo tar -C /mnt/items-for-sale -xzf "$DATA_BACKUP"
   sudo chown -R items-for-sale:items-for-sale /mnt/items-for-sale/data
   sudo systemctl start items-for-sale
   sudo systemctl status items-for-sale --no-pager
   curl --fail http://127.0.0.1:8000/health
   ```

4. Verify inventory and photos from each workspace before removing the preserved directory.

For a restore from the workspace ZIP below, use the following procedure only on a single-workspace deployment. Replacing the database with a one-workspace ZIP on a multi-user installation removes the other workspaces. Before restoring, check `backup-info.json` and ensure `.env` still configures an account with the same username as the archived workspace; changing `INVENTORY_DEFAULT_OWNER` does not reassign already-owned rows.

1. Extract and inspect the archive in a temporary directory; do not extract directly over live data:

   ```bash
   sudo mkdir -m 700 -p /tmp/items-for-sale-restore
   unzip -l /path/to/items-for-sale-owner-backup.zip
   sudo unzip /path/to/items-for-sale-owner-backup.zip -d /tmp/items-for-sale-restore
   ```

2. Confirm the extracted directory contains `inventory.sqlite3`, `uploads/`, `intake/`, and `backup-info.json`. Confirm the USB drive is mounted, stop the app, and rename the current data folder so it remains available as a rollback:

   ```bash
   mountpoint /mnt/items-for-sale
   sudo systemctl stop items-for-sale
   sudo mv /mnt/items-for-sale/data "/mnt/items-for-sale/data-before-restore-$(date +%Y%m%d-%H%M%S)"
   sudo install -d -o items-for-sale -g items-for-sale -m 750 /mnt/items-for-sale/data
   ```

3. Copy the restored database and photos, then set ownership:

   ```bash
   sudo cp -a /tmp/items-for-sale-restore/inventory.sqlite3 /mnt/items-for-sale/data/
   sudo cp -a /tmp/items-for-sale-restore/uploads /tmp/items-for-sale-restore/intake /mnt/items-for-sale/data/
   sudo chown -R items-for-sale:items-for-sale /mnt/items-for-sale/data
   ```

4. Restart and verify the app:

   ```bash
   sudo systemctl start items-for-sale
   sudo systemctl status items-for-sale --no-pager
   curl --fail http://127.0.0.1:8000/health
   ```

5. Sign in over HTTPS and inspect some inventory items and photos before removing the old data directory or temporary extracted archive. Keep the old directory until you have confirmed the restore.

The ZIP's SQLite snapshot is workspace-scoped. Restoring it replaces the live database with that selected workspace's records, so do not use a single-workspace archive to restore a multi-user installation while expecting other users' records to remain. The restore paths above assume the `INVENTORY_DATA_DIR=/mnt/items-for-sale/data` configuration and default upload subdirectories. If you changed `INVENTORY_DB_PATH`, `INVENTORY_UPLOAD_DIR`, or `INVENTORY_INTAKE_DIR`, restore to those configured paths instead.

Schedule backups for a low-activity time. SQLite is copied with its online backup API, but photo files can still be added or removed while an archive is being built; avoid uploads, photo edits, and intake cleanup during the backup when you need the closest matching database/photo set.

## 11. Routine maintenance and troubleshooting

- Check services: `sudo systemctl status items-for-sale caddy --no-pager`.
- Check app logs: `sudo journalctl -u items-for-sale -n 100 --no-pager`.
- If `/manage` fails with permission denied on `app/templates/admin.html`, check `sudo namei -l /opt/items-for-sale/app/templates/admin.html`. For an older installation, restore the template with `sudo chown root:items-for-sale /opt/items-for-sale/app/templates/admin.html` and `sudo chmod 640 /opt/items-for-sale/app/templates/admin.html`. Install the latest deployment/updater code to prevent the same issue on later updates.
- Check proxy/certificate logs: `sudo journalctl -u caddy -n 100 --no-pager`.
- Check application data and USB free space: `df -h /mnt/items-for-sale`.
- To install an update interactively, first test the changes locally, then commit and push them to `main`. Sign in as the configured default owner on the Pi and choose **Backups → Update server**. The updater refuses a dirty or diverged checkout, creates a full archive of the database and photos, fast-forwards to `origin/main`, installs the requirements, restarts the app, and checks `/health`. With this guide's configuration, update archives are stored in `/mnt/items-for-sale/backups`; `INVENTORY_UPDATE_BACKUP_MOUNT_DIR` identifies the actual USB mount and the update fails if it is absent. Without that setting, the configured backup directory itself must be a mount point. If `INVENTORY_BACKUP_DIR` is unset, the fallback is `/mnt/items-for-sale/data/system-update-backups`. Treat these archives as private data. This update action is disabled on local development hosts.

  On an existing Pi installation, the updater service is installed the first time you deploy this version. If the installed updater cannot update because it requires the backup subdirectory itself to be mounted, first verify the USB mount, stop the app, and make a full data backup as described in section 10. Confirm the backup succeeded and leave the app stopped. Add `INVENTORY_UPDATE_BACKUP_MOUNT_DIR=/mnt/items-for-sale` to the private environment file. After the fix has been committed and pushed, pull the code and run the deployment installer once:

  ```bash
  sudo git -C /opt/items-for-sale pull --ff-only origin main
  sudo bash /opt/items-for-sale/scripts/deploy.sh
  ```

  To distinguish an older installed helper from a missing mount or directory, run `findmnt -T /mnt/items-for-sale`, `ls -ld /mnt/items-for-sale /mnt/items-for-sale/backups`, and `sudo grep -n INVENTORY_UPDATE_BACKUP_MOUNT_DIR /usr/local/lib/items-for-sale/update_server.py`. No grep output means the installed helper predates support for that setting; changing `.env` alone cannot update the helper. Follow the backup and one-time installation steps above after the fix is on `origin/main`.

  If a UI update fails, inspect `sudo journalctl -u items-for-sale-update -n 100 --no-pager` and `sudo journalctl -u items-for-sale -n 100 --no-pager`. The updater records the pre-update archive location in the admin status; it does not automatically roll back an unsuccessful code or database migration.
- Apply OS and Caddy security updates regularly, and periodically test reboot, USB mount, and restore behavior.
- If DNS resolves but certificate issuance fails, check DNS A/AAAA records, router forwarding, firewall rules, Caddy logs, correct system time, and whether the ISP blocks inbound traffic.
- If one hostname works and another fails, check that its A record points to the same public IP, its site block exists, and its backend is running. Use `sudo journalctl -u caddy -n 100 --no-pager` for per-site errors.
- If the app works locally but returns 502 through Caddy, verify the app service is healthy and Caddy proxies to `127.0.0.1:8000`.
- If the public site works but admin sign-in fails only after setting production mode, verify Uvicorn's proxy-header settings and that only the local Caddy proxy is trusted.

## References

- [Caddy installation](https://caddyserver.com/docs/install)
- [Caddy automatic HTTPS](https://caddyserver.com/docs/automatic-https)
- [Caddy reverse proxy directive](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy)
- [Uvicorn settings](https://www.uvicorn.org/settings/)
- [Project README](./README.md)
