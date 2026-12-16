# Moving to a VPS (Hostinger or any Ubuntu/Debian server)

The app code is not changed. Same settings, same pages, same tables. Only the place it runs changes.

## What you need
- The VPS (Ubuntu 22.04 / 24.04 or Debian), root login over SSH.
- The VPS is the averixa shop server (`76.13.209.242`). Its Caddy already owns ports 80 and 443, so this app does **not** run its own Caddy. It listens only on `127.0.0.1:8000` and the shop server's Caddy gives it https.
- **Cloudflare** (averixa.pk DNS): one record, `A  tcs  ->  76.13.209.242`, **DNS only** (grey cloud, so a slow first report is not cut at 100 s).
- **Caddy**: a `tcs.averixa.pk` block that forwards to `127.0.0.1:8000`. `deploy/generate.mjs` of the shop repo writes it (`deploy/out/Caddyfile`); install that Caddyfile on the server and reload Caddy.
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
   - `DOMAIN` = `tcs.averixa.pk`
   - `APP_BASE_URL` = `https://tcs.averixa.pk`
   - If a variable is not set on Render, delete its line (empty is not the same as unset).
3. Start it:
   ```
   cd /opt/tcsbarkat && bash deploy/update.sh
   ```
4. On the server: `curl http://127.0.0.1:8000/health`. Then, once the DNS record and the Caddy block are in, `https://tcs.averixa.pk/health` (first time the https certificate takes up to a minute) and `https://tcs.averixa.pk/status`.
5. Optional, same as Render's auto-deploy: `bash deploy/auto-update.sh` (checks GitHub every 5 minutes
   and updates itself on a new commit).

## Switch over (so nothing runs twice)
1. With the VPS working, **stop the Render service** (Suspend). Two copies at the same time would both read the TCS portal and the Shopify webhooks.
2. The app registers the Shopify `orders/create` webhook by itself from `APP_BASE_URL`. If the old Render address is still registered, delete it in Shopify (Settings -> Notifications -> Webhooks) once.
3. **Envio webhook**: change the address to `https://tcs.averixa.pk/webhooks/tcs?key=...` (the same key as before). Do this for **every** TCS account (each account has its own Envio webhook setting; the address is the same for all of them).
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
- Ports 80 and 443 are already open for the shops. Port 8000 is bound to `127.0.0.1` only, so it is not reachable from outside.
- The shop admin reaches this app at its public address (the admin page also shows the report inside the page in the browser, so the address must work from outside): set `TCS_SERVICE_URL=https://tcs.averixa.pk` (and `TCS_SERVICE_KEY`) in the shop repo's `apps/api/.env`.
- Moving changes no TCS setting: `TCS_ENV` and the account values must be copied exactly as they are on Render.
