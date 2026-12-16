"""Several TCS accounts and their cost centres, for the admin panel (admin.averixa.pk/apiconfiguration/tcs).

Part 1 only: this file keeps the list of accounts, reads each account's cost centres from TCS and keeps the
current selection. Nothing else in the app reads it yet, so reports, payout and profit behave exactly as before.

- "Account 1" (id "env") is the account from the settings (TCS_ACCOUNT_NO ...). It is shown but never stored or edited here.
- Added accounts are kept in tcs_accounts.json next to processed_orders.json (a persistent folder on a VPS).
  Secrets are never sent back: the API only says whether a password / token is set.
- Every route needs the same key as the report pages (ORDERS_PAGE_KEY), sent as header X-Service-Key or ?key=.
  The admin panel's own server sends it; it is never put in a browser.
"""
import hmac
import json
import os
import threading
import time
import urllib.parse
import uuid

from flask import abort, jsonify, request

ENV_ID = "env"
MAX_ACCOUNTS = 20
SECRET_FIELDS = ("password", "bearer_token", "client_secret", "envio_password")
TEXT_FIELDS = ("name", "account_no", "customer_no", "username", "client_id", "cost_center_code", "envio_username")
MODES = ("cost_center", "account", "all", "custom")
CC_CACHE_SECONDS = 20  # short: a cost centre made at TCS must show up at once (it was 600 s and hid new ones)

_lock = threading.Lock()
_cc_cache = {}  # account id -> (time, result)


def register(flask_app, A):
    path = A.PROCESSED_ORDERS_FILE.with_name("tcs_accounts.json")

    # ---------- storage ----------
    def load():
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            d = {}
        d.setdefault("accounts", [])
        d.setdefault("selection", {"mode": "account", "account": ENV_ID, "cost_center": ""})
        return d

    def save(d):
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        os.replace(tmp, path)

    def env_account():
        return {"id": ENV_ID, "name": "Account 1", "account_no": A.TCS_ACCOUNT_NO, "customer_no": A.TCS_CUSTOMER_NO,
                "username": A.TCS_USERNAME, "client_id": A.TCS_CLIENT_ID, "cost_center_code": A.TCS_COST_CENTER_CODE,
                "password": A.TCS_PASSWORD, "bearer_token": A.TCS_BEARER_TOKEN, "client_secret": A.TCS_CLIENT_SECRET,
                "from_settings": True}

    def public(a):
        out = {k: a.get(k, "") for k in ("id", "name") + TEXT_FIELDS[1:]}
        out["has_password"] = bool(a.get("password"))
        out["has_token"] = bool(a.get("bearer_token"))
        out["has_client_secret"] = bool(a.get("client_secret"))
        out["has_envio_password"] = bool(a.get("envio_password"))
        out["from_settings"] = bool(a.get("from_settings"))
        return out

    def all_accounts(d=None):
        d = d or load()
        return [env_account()] + d["accounts"]

    def find(aid):
        return next((a for a in all_accounts() if a["id"] == aid), None)

    def guard():
        key = request.headers.get("X-Service-Key") or request.args.get("key", "")
        if not A.ORDERS_PAGE_KEY or not hmac.compare_digest(key, A.ORDERS_PAGE_KEY):
            abort(401)

    def clean(body, partial=False):
        out = {}
        for f in TEXT_FIELDS:
            if f in body:
                out[f] = str(body[f] or "").strip()[:120]
        for f in SECRET_FIELDS:
            v = str(body.get(f) or "")
            if v.strip():  # blank = keep the saved one
                out[f] = v.strip()[:2000]
        if not partial and not out.get("name"):
            raise ValueError("name is required")
        return out

    # ---------- TCS calls for one account ----------
    def tokens(a):
        """(bearer, ecom access token) for this account, on the live host. Same steps as the main app, but with this account's own login."""
        base = A._tcs_base("connect")
        bearer = a.get("bearer_token", "")
        if not bearer:
            r = A.requests.get(f"{base}/auth/api/auth", params={"clientid": a.get("client_id", ""),
                               "clientsecret": a.get("client_secret", "")}, timeout=(10, 30))
            r.raise_for_status()
            bearer = ((r.json() or {}).get("result") or {}).get("accessToken", "")
            if not bearer:
                raise RuntimeError("TCS authorization returned no token (check client id / secret)")
        if not (a.get("username") and a.get("password")):
            return bearer, bearer
        r = A.requests.get(f"{base}/ecom/api/authentication/token", headers={"Authorization": f"Bearer {bearer}"},
                           params={"username": a["username"], "password": a["password"]}, timeout=(10, 30))
        if r.status_code >= 400:  # never raise_for_status: its text contains the password URL
            raise RuntimeError(f"TCS e-com login failed ({r.status_code})")
        tok = (r.json() or {}).get("accesstoken")
        if not tok:
            raise RuntimeError("TCS e-com authentication returned no token (check username / password)")
        return bearer, urllib.parse.unquote(tok)

    def first_list(x, depth=0):
        if isinstance(x, list):
            return x
        if isinstance(x, dict) and depth < 3:
            for v in x.values():
                r = first_list(v, depth + 1)
                if r:
                    return r
        return []

    def pick(row, *words):
        for k, v in row.items():
            lk = k.lower()
            if all(w in lk for w in words) and v not in (None, ""):
                return str(v)
        return ""

    def cost_centers(a):
        hit = _cc_cache.get(a["id"])
        if hit and time.time() - hit[0] < CC_CACHE_SECONDS:
            return hit[1]
        if a.get("from_settings"):
            bearer, ecom = A._tcs_get_tokens("connect")
        else:
            bearer, ecom = tokens(a)
        cust = a.get("customer_no") or a.get("account_no")
        if not cust:
            raise RuntimeError("this account has no customer / account number")
        r = A.requests.get(f"{A._tcs_base('connect')}/ecom/api/inquiry/costcenterinquiry",
                           headers={"Authorization": f"Bearer {bearer}"},
                           params={"accesstoken": ecom, "customerno": cust}, timeout=(10, 60))
        if r.status_code >= 400:
            raise RuntimeError(f"TCS cost centre call failed ({r.status_code})")
        body = r.json()
        items = []
        for row in first_list(body):
            if not isinstance(row, dict):
                continue
            code = pick(row, "costcenter", "code") or pick(row, "costcenter", "no") or pick(row, "costcenter", "id") or pick(row, "code")
            name = pick(row, "costcenter", "name") or pick(row, "name")
            items.append({"code": code, "name": name or code, "raw": row})
        res = {"items": items, "count": len(items)}
        if items:  # never keep an empty answer: it would hide the cost centres TCS gives a moment later
            _cc_cache[a["id"]] = (time.time(), res)
        return res

    # ---------- for the rest of the app (read only) ----------
    A._acct_all = all_accounts          # [Account 1 (env), added accounts...] with their secrets: never send these to a browser
    A._acct_selection = lambda: load()["selection"]

    # ---------- routes ----------
    @flask_app.route("/api/tcs-accounts", methods=["GET"])
    def acc_list():
        guard()
        d = load()
        return jsonify({"accounts": [public(a) for a in all_accounts(d)], "selection": d["selection"]})

    @flask_app.route("/api/tcs-accounts", methods=["POST"])
    def acc_add():
        guard()
        try:
            new = clean(request.get_json(silent=True) or {})
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        with _lock:
            d = load()
            if len(d["accounts"]) >= MAX_ACCOUNTS:
                return jsonify({"ok": False, "error": "too many accounts"}), 400
            new["id"] = uuid.uuid4().hex[:8]
            d["accounts"].append(new)
            save(d)
        return jsonify({"ok": True, "account": public(new)})

    @flask_app.route("/api/tcs-accounts/<aid>", methods=["PUT"])
    def acc_edit(aid):
        guard()
        if aid == ENV_ID:
            return jsonify({"ok": False, "error": "Account 1 comes from the server settings and is not edited here"}), 400
        try:
            upd = clean(request.get_json(silent=True) or {}, partial=True)
        except ValueError as e:
            return jsonify({"ok": False, "error": str(e)}), 400
        with _lock:
            d = load()
            a = next((x for x in d["accounts"] if x["id"] == aid), None)
            if not a:
                return jsonify({"ok": False, "error": "no such account"}), 404
            if "name" in upd and not upd["name"]:
                return jsonify({"ok": False, "error": "name is required"}), 400
            a.update(upd)
            save(d)
            _cc_cache.pop(aid, None)
        return jsonify({"ok": True, "account": public(a)})

    @flask_app.route("/api/tcs-accounts/<aid>", methods=["DELETE"])
    def acc_delete(aid):
        guard()
        if aid == ENV_ID:
            return jsonify({"ok": False, "error": "Account 1 comes from the server settings and cannot be deleted here"}), 400
        with _lock:
            d = load()
            n = len(d["accounts"])
            d["accounts"] = [x for x in d["accounts"] if x["id"] != aid]
            if len(d["accounts"]) == n:
                return jsonify({"ok": False, "error": "no such account"}), 404
            sl = d["selection"]
            if sl.get("mode") == "custom" and aid in (sl.get("accounts") or []):
                sl["accounts"] = [x for x in sl["accounts"] if x != aid]
                (sl.get("cost_centers") or {}).pop(aid, None)
                if not sl["accounts"]:
                    d["selection"] = {"mode": "account", "account": ENV_ID, "cost_center": ""}
            elif sl.get("account") == aid:
                d["selection"] = {"mode": "account", "account": ENV_ID, "cost_center": ""}
            save(d)
            _cc_cache.pop(aid, None)
        return jsonify({"ok": True})

    @flask_app.route("/api/tcs-accounts/<aid>/cost-centers", methods=["GET"])
    def acc_cc(aid):
        guard()
        a = find(aid)
        if not a:
            return jsonify({"ok": False, "error": "no such account"}), 404
        try:
            res = cost_centers(a)
        except Exception as e:
            return jsonify({"ok": False, "error": f"{type(e).__name__}: {str(e).split('?')[0][:200]}"}), 502
        return jsonify({"ok": True, **res})

    @flask_app.route("/api/tcs-selection", methods=["GET", "PUT"])
    def acc_selection():
        guard()
        with _lock:
            d = load()
            if request.method == "GET":
                return jsonify(d["selection"])
            b = request.get_json(silent=True) or {}
            mode = b.get("mode")
            if mode not in MODES:
                return jsonify({"ok": False, "error": "mode must be one of " + ", ".join(MODES)}), 400
            sel = {"mode": mode, "account": "", "cost_center": ""}
            if mode == "custom":
                # Any set of accounts, and for each one any set of its cost centres (none ticked = all of that account's).
                ids = []
                for x in (b.get("accounts") or []):
                    x = str(x)
                    if x not in ids:
                        if not find(x):
                            return jsonify({"ok": False, "error": "choose existing accounts"}), 400
                        ids.append(x)
                if not ids:
                    return jsonify({"ok": False, "error": "tick at least one account"}), 400
                ccs = {}
                for aid, codes in (b.get("cost_centers") or {}).items():
                    if str(aid) in ids and isinstance(codes, list):
                        keep = []
                        for c in codes[:100]:
                            c = str(c).strip()[:60]
                            if c and c not in keep:
                                keep.append(c)
                        if keep:
                            ccs[str(aid)] = keep
                sel["accounts"], sel["cost_centers"] = ids, ccs
            elif mode != "all":
                if not find(str(b.get("account", ""))):
                    return jsonify({"ok": False, "error": "choose an existing account"}), 400
                sel["account"] = str(b["account"])
            if mode == "cost_center":
                sel["cost_center"] = str(b.get("cost_center", "")).strip()[:60]
                if not sel["cost_center"]:
                    return jsonify({"ok": False, "error": "choose a cost centre"}), 400
            d["selection"] = sel
            save(d)
        try:
            A._live_wake.set()  # the live report and the bell follow the new selection at once
        except Exception:
            pass
        return jsonify({"ok": True, "selection": sel})
