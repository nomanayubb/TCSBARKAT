# Moving to a VPS (Hostinger or any Ubuntu/Debian server)

The app code is not changed. Same settings, same pages, same tables. Only the place it runs changes.

## What you need
- The VPS (Ubuntu 22.04 / 24.04 or Debian), root login over SSH.
- A domain or sub-domain with an **A record** pointing to the VPS IP. No domain? Use `<server-ip>.sslip.io` (for example `203.0.113.10.sslip.io`). It needs no setup and gets a real https certificate.
- Shopify webhooks and the Envio webhook need **https**. Caddy does this by itself.

## Steps (about 10 minutes)
1. SSH into the VPS and run:
   ```
   curl -fsSL https://raw.githubusercontent.com/nomanayubb/TCSBARKAT/main/deploy/install.sh -o install.sh
   bash install.sh
   ```
   It installs Docker, copies the code to `/opt/tcsbarkat` and creates `/opt/tcsbarkat/.env`.
2. Open `.env` (`nano /opt/tcsbarkat/.env`) and paste the **same values you have on Render**
   (Render -> service -> Environment). Names are identical. Set:
   - `DOMAIN` = your domain (or the sslip.io name)
   - `APP_BASE_URL` = `https://` + that domain
   - If a variable is not set on Render, delete its line (empty is not the same as unset).
3. Start it:
   ```
   cd /opt/tcsbarkat && bash deploy/update.sh
   ```
4. Check `https://YOUR-DOMAIN/health` (first time the https certificate takes up to a minute), then
   `https://YOUR-DOMAIN/status`.
5. Optional, same as Render's auto-deploy: `bash deploy/auto-update.sh` (checks GitHub every 5 minutes
   and updates itself on a new commit).

## Switch over (so nothing runs twice)
1. With the VPS working, **stop the Render service** (Suspend). Two copies at the same time would both read the TCS portal and the Shopify webhooks.
2. The app registers the Shopify `orders/create` webhook by itself from `APP_BASE_URL`. If the old Render address is still registered, delete it in Shopify (Settings -> Notifications -> Webhooks) once.
3. **Envio webhook**: change the address to `https://YOUR-DOMAIN/webhooks/tcs?key=...` (the same key as before).
4. The GitHub workflow `keepalive.yml` only pings the old Render address. It is not needed on a VPS. It can stay or be disabled.

## What is kept where
- `/opt/tcsbarkat/data/` : `processed_orders.json`, `booked_cns.json` (survive restarts and updates, unlike Render's free disk).
- `/opt/tcsbarkat/.env` : all settings and secrets. Only on the VPS, never in GitHub.
- Profit page settings and tool data live in the **browser** (use "Download backup" there). Moving servers does not touch them, but the address changes, so restore the backup once in the browser for the new address.
- Everything else (reports, payout, bell) is rebuilt from TCS/Shopify, like after a Render restart. The bell history refills from TCS.

## Daily use
| What | Command (in `/opt/tcsbarkat`) |
|---|---|
| Update to latest GitHub code | `bash deploy/update.sh` |
| Logs | `docker compose logs -f app` |
| Restart | `docker compose restart app` |
| Stop | `docker compose down` |
| Backup `data` and `.env` | `bash deploy/backup.sh` (can go in cron) |

## Notes
- Keep **one gunicorn worker** (as in the `Dockerfile`): the app keeps its caches and background loops in memory.
- The VPS never sleeps, so the keep-alive job and the 38 s cold start are gone.
- Ports 80 and 443 must be open in the VPS firewall (Hostinger panel -> Firewall). Port 8000 is not exposed.
- Moving changes no TCS setting: `TCS_ENV` and the account values must be copied exactly as they are on Render.
