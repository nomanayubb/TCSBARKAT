"""The TCS app in the admin's menu: "Booked orders" and "Ship by TCS" (generate orders).

A booking happens only when a signed-in person presses the button here: nothing on this page books by itself, and it is
separate from the automatic (dry-run) order webhook. It is switched on with BOOKING_LIVE=1; without it every check runs
but TCS is not asked to make a parcel."""
import hmac
import json
import os
import re
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone

from flask import Response, abort, jsonify, request

_book_lock = threading.Lock()
_rep_cache = {}  # (account id, from, to) -> (time, rows)
REP_CACHE_SECONDS = 120
REF_DAYS = 45  # how far back the load sheets are read to see whether an order already has a parcel


def find_cn(x, depth=0) -> str:
    """The CN anywhere in TCS's booking answer (the spelling of the field is not documented)."""
    if depth > 4:
        return ""
    if isinstance(x, dict):
        for k, v in x.items():
            if str(k).lower() in ("consignmentno", "consignmentnumber", "cnno", "cn", "cnnumber") and str(v or "").strip().isdigit():
                return str(v).strip()
        x = list(x.values())
    if isinstance(x, list):
        for v in x:
            got = find_cn(v, depth + 1)
            if got:
                return got
    return ""


def register(flask_app, A):
    store = A.PROCESSED_ORDERS_FILE.with_name("manual_bookings.json")

    def live() -> bool:
        return os.environ.get("BOOKING_LIVE", "").strip() == "1"

    def guard():
        key = request.headers.get("X-Service-Key") or request.args.get("key", "")
        if not A.ORDERS_PAGE_KEY or not hmac.compare_digest(key, A.ORDERS_PAGE_KEY):
            abort(401)

    def account(aid):
        a = next((x for x in A._acct_all() if x["id"] == (aid or "env")), None)
        if not a:
            abort(404)
        return a

    @contextmanager
    def working_for(a):
        """Everything inside talks to TCS as this account (Account 1: the server settings, as always)."""
        v = None if a["id"] == "env" else {"id": a["id"], "name": a.get("name") or a["id"], "acc": a, "envio": A._envio_ctx(a)}
        tok = A._ACC.set(v)
        try:
            yield
        finally:
            A._ACC.reset(tok)

    # ---------- what was booked from this page ----------
    def bookings() -> list:
        try:
            return json.loads(store.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []

    def remember(rec):
        rows = bookings() + [rec]
        store.parent.mkdir(parents=True, exist_ok=True)
        tmp = store.with_name(store.name + ".tmp")
        tmp.write_text(json.dumps(rows, indent=1), encoding="utf-8")
        os.replace(tmp, store)

    # ---------- Shopify ----------
    ORDER_FIELDS = ("id,name,created_at,fulfillment_status,cancelled_at,total_price,financial_status,line_items,"
                    "shipping_address,billing_address,phone,email")

    def shopify_open(days=60) -> list:
        since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = A._shopify_orders_page_through(
            {"status": "open", "limit": 250, "created_at_min": since, "fields": ORDER_FIELDS}, 2000)
        return [o for o in rows if not o.get("cancelled_at") and o.get("fulfillment_status") != "fulfilled"]

    # ---------- which orders already have a parcel ----------
    def booked_refs(a) -> dict:
        """reference -> CN of everything TCS already has on the load sheets (this account and Account 1) plus what was
        booked here. Raises when a load sheet cannot be read: then nothing is booked (never twice)."""
        out = {}
        today = datetime.now(timezone(timedelta(hours=5))).date()
        for acc in {x["id"]: x for x in (account("env"), a)}.values():
            with working_for(acc):
                bearer, ecom = A._tcs_get_tokens("connect")
                cur = today - timedelta(days=REF_DAYS)
                while cur <= today:
                    end = min(cur + timedelta(days=6), today)
                    r = A.requests.get(f"{A._tcs_base('connect')}/ecom/api/report/loadsheetlogs",
                                       headers={"Authorization": f"Bearer {bearer}"},
                                       params={"accesstoken": ecom, "customerno": A._cust(),
                                               "fromdate": cur.isoformat(), "todate": end.isoformat()}, timeout=(10, 30))
                    if r.status_code != 200:
                        raise RuntimeError(f"TCS load sheet not readable ({r.status_code})")
                    for sh in ((r.json() or {}).get("detail") or []):
                        for ln in ((sh or {}).get("loadsheetdetails") or []):
                            if isinstance(ln, dict) and ln.get("orderrefno"):
                                out[str(ln["orderrefno"]).strip()] = str(ln.get("consignmentno") or "")
                    cur = end + timedelta(days=1)
        for p in ((A._live.get("rep") or {}).get("parcels") or []):
            if p.get("order"):
                out.setdefault(str(p["order"]).strip(), str(p.get("cn") or ""))
        for b in bookings():
            out[str(b["ref"])] = str(b["cn"]) or "unknown - check Envio"
        return out

    # ---------- data ----------
    @flask_app.route("/tcs-app/accounts.json")
    def app_accounts():
        guard()
        return jsonify({"ok": True, "live": live(),
                        "accounts": [{"id": a["id"], "name": a.get("name") or a["id"]} for a in A._acct_all()]})

    @flask_app.route("/tcs-app/booked.json")
    def app_booked():
        guard()
        a = account(request.args.get("account"))
        try:
            d_to = date.fromisoformat(request.args.get("to") or datetime.now().date().isoformat())
            d_from = date.fromisoformat(request.args.get("from") or (d_to - timedelta(days=60)).isoformat())
        except ValueError:
            return jsonify({"ok": False, "error": "bad date"}), 400
        key = (a["id"], d_from, d_to)
        hit = _rep_cache.get(key)
        if not hit or time.time() - hit[0] > REP_CACHE_SECONDS:
            try:
                with working_for(a):
                    rep = A._attach_cost_centers(A._build_report(d_from, d_to, ""), d_from, d_to)
            except Exception as e:
                return jsonify({"ok": False, "error": f"TCS did not answer ({type(e).__name__})"}), 502
            rows = [{k: p.get(k, "") for k in ("cn", "booked", "order", "city", "status", "cod", "cost_center", "product")}
                    for p in rep["parcels"]]
            _rep_cache[key] = hit = (time.time(), rows)
        rows = list(hit[1])
        have = {str(r["cn"]) for r in rows}
        for b in reversed(bookings()):
            if b["account"] == a["id"] and b["cn"] and str(b["cn"]) not in have:
                rows.insert(0, {"cn": b["cn"], "booked": b["at"][:10], "order": b["ref"], "city": b["city"],
                                "status": "Booked", "cod": b["cod"], "cost_center": b["cost_center"], "product": b["content"]})
        return jsonify({"ok": True, "rows": rows})

    @flask_app.route("/tcs-app/open-orders.json")
    def app_open_orders():
        guard()
        a = account(request.args.get("account"))
        try:
            refs = booked_refs(a)
            orders = shopify_open()
        except Exception as e:
            return jsonify({"ok": False, "error": f"Could not read the orders ({type(e).__name__}: {str(e).split('?')[0][:120]})"}), 502
        out = []
        for o in orders:
            name = str(o.get("name") or "")
            if name in refs:
                continue
            ship = o.get("shipping_address") or o.get("billing_address") or {}
            lines = o.get("line_items") or []
            grams = sum((li.get("grams") or 0) * (li.get("quantity") or 1) for li in lines)
            phone = ship.get("phone") or o.get("phone") or ""
            try:
                phone = A._pk_mobile(phone)
            except ValueError:
                pass
            out.append({"ref": name, "created": str(o.get("created_at") or "")[:10],
                        "name": " ".join(x for x in (ship.get("first_name"), ship.get("last_name")) if x),
                        "mobile": phone,
                        "address": " ".join(x for x in (ship.get("address1"), ship.get("address2")) if x),
                        "city": ship.get("city") or "",
                        "cod": 0 if o.get("financial_status") == "paid" else int(round(float(o.get("total_price") or 0))),
                        "weight": max(0.5, round(grams / 1000, 2)),
                        "pieces": max(1, sum((li.get("quantity") or 1) for li in lines)),
                        "content": ", ".join(str(li.get("title") or "") for li in lines)[:50]})
        return jsonify({"ok": True, "orders": out})

    # ---------- booking ----------
    def clean(row) -> dict:
        d = {k: str(row.get(k) or "").strip() for k in ("ref", "name", "mobile", "address", "city", "content")}
        for k, label in (("ref", "order number"), ("name", "name"), ("address", "address"), ("city", "city"),
                         ("content", "contents")):
            if not d[k]:
                raise ValueError(f"{label} is empty")
        d["mobile"] = A._pk_mobile(row.get("mobile"))
        try:
            d["cod"] = int(round(float(row.get("cod"))))
            d["weight"] = round(float(row.get("weight")), 2)
            d["pieces"] = int(row.get("pieces"))
        except (TypeError, ValueError):
            raise ValueError("COD, weight and pieces must be numbers")
        if not 0 <= d["cod"] <= 250000:
            raise ValueError("COD must be between 0 and 250000")
        if not (0.5 <= d["weight"] <= 100 and 1 <= d["pieces"] <= 100):
            raise ValueError("check weight and pieces")
        return d

    def payload(a, cc, d, ecom) -> dict:
        order = {"name": d["ref"], "total_price": d["cod"], "email": "",
                 "shipping_address": {"first_name": d["name"], "address1": d["address"], "city": d["city"], "phone": d["mobile"]},
                 "line_items": [{"title": d["content"], "quantity": d["pieces"], "grams": 0, "price": max(1, d["cod"])}]}
        p = A._build_tcs_payload(order, ecom)
        p["shipmentinfo"].update(costcentercode=cc["code"], weightinkg=d["weight"], pieces=d["pieces"],
                                 contentdesc=A._pad3(d["content"])[:50], remarks=f"Order {d['ref']}"[:100])
        p["shipmentinfo"]["skus"][0]["weight"] = max(0.5, d["weight"])
        if a["id"] != "env":
            raw = cc.get("raw") or {}
            p["shipperinfo"].update(tcsaccount=a.get("account_no") or a.get("customer_no"),
                                    shippername=raw.get("costcentername") or cc["name"],
                                    address1=raw.get("pickupaddress") or "", cityname=raw.get("costcentercity") or "",
                                    mobile=raw.get("phoneno") or "", citycode="", zip="")
        return p

    def cost_center(a, code) -> dict:
        r = flask_app.test_client().get(f"/api/tcs-accounts/{a['id']}/cost-centers",
                                        headers={"X-Service-Key": A.ORDERS_PAGE_KEY}).get_json() or {}
        cc = next((c for c in r.get("items", []) if c["code"] == code), None)
        if not cc:
            raise ValueError("choose a cost centre of this account")
        return cc

    @flask_app.route("/tcs-app/book", methods=["POST"])
    def app_book():
        guard()
        b = request.get_json(silent=True) or {}
        a = account(b.get("account"))
        rows = b.get("orders") if isinstance(b.get("orders"), list) else []
        if not rows or len(rows) > 50:
            return jsonify({"ok": False, "error": "select 1 to 50 orders"}), 400
        if not live():
            return jsonify({"ok": False, "error": "Booking is switched off (BOOKING_LIVE). Nothing was sent to TCS."}), 409
        with _book_lock:
            try:
                cc = cost_center(a, str(b.get("cost_center") or ""))
                refs = booked_refs(a)
                shop = {str(o.get("name")): o for o in shopify_open()}
                with working_for(a):
                    bearer, ecom = A._tcs_get_tokens("connect")
            except Exception as e:
                return jsonify({"ok": False, "error": f"Nothing booked: {str(e).split('?')[0][:200]}"}), 502
            results = []
            for row in rows:
                ref = str((row or {}).get("ref") or "").strip()
                try:
                    d = clean(row)
                    if ref in refs:
                        raise ValueError(f"already booked (CN {refs[ref]})")
                    resp = A.requests.post(f"{A._tcs_base('connect')}/ecom/api/booking/create",
                                           headers={"Authorization": f"Bearer {bearer}"},
                                           json=payload(a, cc, d, ecom), timeout=(10, 30))
                    A.log.info("Booking answer for %s: %s %s", ref, resp.status_code, resp.text[:600])
                    data = resp.json()
                    low = {str(k).lower(): v for k, v in data.items()}
                    cn = find_cn(data)
                    ok = str(low.get("status")).lower() == "true" or str(low.get("message")).upper() == "SUCCESS"
                    if ok and not cn:
                        # TCS says yes but gives no number: keep the order blocked so it cannot be booked twice
                        remember({"ref": ref, "cn": "", "account": a["id"], "cost_center": cc["name"], "city": d["city"],
                                  "cod": d["cod"], "content": d["content"], "at": datetime.now().isoformat(timespec="seconds")})
                        results.append({"ref": ref, "ok": False,
                                        "error": "TCS answered SUCCESS but sent no CN number. Check Envio before booking again."})
                        continue
                    if not (ok and cn):
                        errors = "; ".join(str(e.get("errorname", "")) for e in (data.get("error") or []) if isinstance(e, dict))
                        raise ValueError(f"TCS refused: {errors or data.get('message') or resp.status_code}")
                except ValueError as e:
                    results.append({"ref": ref, "ok": False, "error": str(e)})
                    continue
                except Exception as e:
                    # no clear answer: TCS may have made the parcel, so say so instead of inviting a second try
                    results.append({"ref": ref, "ok": False,
                                    "error": f"No clear answer from TCS ({type(e).__name__}). Check Envio before booking again."})
                    continue
                remember({"ref": ref, "cn": cn, "account": a["id"], "cost_center": cc["name"], "city": d["city"],
                          "cod": d["cod"], "content": d["content"], "at": datetime.now().isoformat(timespec="seconds")})
                refs[ref] = cn
                res = {"ref": ref, "ok": True, "cn": cn, "shopify": ""}
                if ref in shop:
                    try:
                        A.mark_order_fulfilled(shop[ref]["id"], cn, "")
                        res["shopify"] = "fulfilled"
                    except Exception:
                        A.log.exception("Booked CN %s but Shopify was not updated", cn)
                        res["shopify"] = "not updated: mark it fulfilled in Shopify"
                results.append(res)
            _rep_cache.clear()
        return jsonify({"ok": True, "results": results})

    # ---------- the slip (label) with the CN, exactly as TCS prints it ----------
    @flask_app.route("/tcs-app/slip")
    def app_slip():
        guard()
        a = account(request.args.get("account"))
        cn = request.args.get("cn", "").strip()
        if not cn.isdigit():
            return jsonify({"ok": False, "error": "bad CN"}), 400
        try:
            with working_for(a):
                bearer, ecom = A._tcs_get_tokens("connect")
            r = A.requests.get(f"{A._tcs_base('connect')}/ecom/api/print/label",
                               headers={"Authorization": f"Bearer {bearer}"},
                               params={"accesstoken": ecom, "consignmentno": cn, "printtype": 6, "shipperDetails": "true"},
                               timeout=(10, 60))
        except Exception as e:
            return jsonify({"ok": False, "error": f"Could not reach TCS ({type(e).__name__})"}), 502
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            return jsonify({"ok": False, "error": f"TCS gave no slip for this CN ({r.status_code})"}), 502
        return Response(r.content, mimetype="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="TCS-{cn}.pdf"'})

    # ---------- pages ----------
    @flask_app.route("/tcs-app/booked")
    def page_booked():
        guard()
        return PAGE.replace("__MODE__", "booked")

    @flask_app.route("/tcs-app/generate")
    def page_generate():
        guard()
        return PAGE.replace("__MODE__", "generate")


PAGE = r"""<!doctype html><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>TCS orders</title>
<style>
body{font-family:Arial,sans-serif;margin:16px}select,input,button{font:inherit;padding:6px 8px;border:1px solid #bbb;border-radius:6px}
button{cursor:pointer;background:#f3f3f3}button.go{background:#111;color:#fff;border-color:#111}
table{border-collapse:collapse;width:100%;margin-top:12px}th,td{border:1px solid #ddd;padding:5px 8px;text-align:left;font-size:14px}th{background:#f0f0f0}
.bar{display:flex;flex-wrap:wrap;gap:10px;align-items:center}.w{overflow-x:auto}td input{width:100%;min-width:80px;box-sizing:border-box}
.done{background:#e7f7e7;color:#146c14;font-weight:bold;white-space:nowrap;border-radius:4px;padding:2px 6px}.bad{color:#b00020}
</style>
<h2 id="title"></h2>
<div class="bar">
 <label>Account <select id="acc"></select></label>
 <label>Cost centre <select id="cc"></select></label>
 <span id="dates"><label>From <input type="date" id="from"></label> <label>To <input type="date" id="to"></label></span>
 <button id="reload">Show</button>
</div>
<p id="msg"></p>
<div id="gen" style="display:none"><div class="bar"><button id="add">+ New order (type it yourself)</button>
<button id="book" class="go">Book selected with TCS</button></div></div>
<div class="w"><table id="t"></table></div>
<script>
(function(){
var MODE="__MODE__",KEY=new URLSearchParams(location.search).get('key')||'',live=false,booked=[];
var $=function(i){return document.getElementById(i)};
function esc(s){return String(s==null?'':s).replace(/[&<>"]/g,function(c){return{'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]})}
function api(path,params,body){params=params||{};params.key=KEY;
 return fetch(path+'?'+new URLSearchParams(params),body?{method:'POST',headers:{'content-type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'})
 .then(function(r){return r.json().catch(function(){return{ok:false,error:'Server error '+r.status}})})}
function slip(cn){return '<a href="/tcs-app/slip?'+esc(new URLSearchParams({key:KEY,account:$('acc').value,cn:cn}).toString())+'" target="_blank">Slip</a>'}
function msg(t,bad){$('msg').textContent=t||'';$('msg').className=bad?'bad':''}
function loadCc(){var sel=$('cc');sel.innerHTML='<option>loading...</option>';
 return api('/api/tcs-accounts/'+encodeURIComponent($('acc').value)+'/cost-centers').then(function(d){
  var items=d.items||[];sel.innerHTML=(MODE==='booked'?'<option value="">All cost centres</option>':'')+items.map(function(c){
   return '<option value="'+esc(c.code)+'" data-name="'+esc(c.name)+'">'+esc(c.code+(c.name&&c.name!==c.code?' - '+c.name:''))+'</option>'}).join('');
  if(!d.ok)msg(d.error,true)})}
function drawBooked(){var o=$('cc').selectedOptions[0],name=o&&o.value?o.getAttribute('data-name'):'';
 var rows=booked.filter(function(r){return !name||r.cost_center===name});
 $('t').innerHTML='<tr><th>#</th><th>CN</th><th>Booked</th><th>Order</th><th>City</th><th>Status</th><th>COD</th><th>Product</th><th>Cost centre</th><th>Slip</th><th>Fulfilment</th></tr>'+
  rows.map(function(r,i){return '<tr><td>'+(i+1)+'</td><td>'+esc(r.cn)+'</td><td>'+esc(r.booked)+'</td><td>'+esc(r.order)+'</td><td>'+esc(r.city)+'</td><td>'+esc(r.status)+
  '</td><td>'+esc(r.cod)+'</td><td>'+esc(r.product)+'</td><td>'+esc(r.cost_center)+'</td><td>'+slip(r.cn)+'</td><td><span class="done">Fulfilled by TCS</span></td></tr>'}).join('');
 msg(rows.length+' orders')}
var F=[['ref','Order no'],['name','Name'],['mobile','Mobile'],['address','Address'],['city','City'],['cod','COD'],['weight','Kg'],['pieces','Pieces'],['content','Contents']];
function row(o){var tr=document.createElement('tr');tr.innerHTML='<td><input type="checkbox" class="pick"></td>'+F.map(function(f){
  return '<td><input data-f="'+f[0]+'" value="'+esc(o[f[0]])+'"></td>'}).join('')+'<td class="res"></td>';$('t').appendChild(tr);return tr}
function drawOpen(list){$('t').innerHTML='<tr><th><input type="checkbox" id="all" title="Select all"></th>'+F.map(function(f){return '<th>'+f[1]+'</th>'}).join('')+'<th>Result</th></tr>';
 $('all').onchange=function(){var on=this.checked;document.querySelectorAll('.pick').forEach(function(c){c.checked=on})};list.forEach(row)}
function show(){msg('Loading... (the first time can take half a minute)');
 if(MODE==='booked')return api('/tcs-app/booked.json',{account:$('acc').value,from:$('from').value,to:$('to').value}).then(function(d){
  if(!d.ok){msg(d.error,true);return}booked=d.rows;drawBooked()});
 return api('/tcs-app/open-orders.json',{account:$('acc').value}).then(function(d){
  if(!d.ok){msg(d.error,true);drawOpen([]);return}drawOpen(d.orders);
  msg(d.orders.length+' Shopify orders are not booked yet.'+(live?'':' Booking is switched off: nothing will be sent to TCS.'))})}
function book(){var trs=[].filter.call($('t').rows,function(r){var c=r.querySelector('.pick');return c&&c.checked});
 if(!trs.length){msg('Tick the orders first',true);return}
 var orders=trs.map(function(tr){var o={};tr.querySelectorAll('[data-f]').forEach(function(i){o[i.getAttribute('data-f')]=i.value});return o});
 var cc=$('cc').selectedOptions[0];
 if(!confirm('Book '+orders.length+' REAL TCS parcel(s)?\nAccount: '+$('acc').selectedOptions[0].text+'\nCost centre: '+(cc?cc.text:'')))return;
 $('book').disabled=true;msg('Booking...');
 api('/tcs-app/book',{},{account:$('acc').value,cost_center:$('cc').value,orders:orders}).then(function(d){
  $('book').disabled=false;if(!d.ok){msg(d.error,true);return}
  d.results.forEach(function(x,i){var tr=trs[i],td=tr.querySelector('.res');
   if(x.ok){td.innerHTML='<span class="done">Fulfilled by TCS</span><br>CN '+esc(x.cn)+' &middot; '+slip(x.cn)+(x.shopify&&x.shopify!=='fulfilled'?'<br><span class="bad">Shopify '+esc(x.shopify)+'</span>':'');
    var c=tr.querySelector('.pick');c.checked=false;c.disabled=true;c.className=''}
   else td.innerHTML='<span class="bad">'+esc(x.error)+'</span>'});
  msg('Done. Booked orders are in the "Booked orders" tab.')})}
$('title').textContent=MODE==='booked'?'Booked orders':'Ship by TCS';
var now=new Date(),ago=new Date(now-60*864e5);$('to').value=now.toISOString().slice(0,10);$('from').value=ago.toISOString().slice(0,10);
if(MODE==='generate'){$('gen').style.display='';$('dates').style.display='none'}
$('reload').onclick=show;$('book').onclick=book;
$('add').onclick=function(){row({weight:0.5,pieces:1,cod:0}).querySelector('.pick').checked=true};
$('acc').onchange=function(){loadCc().then(show)};
$('cc').onchange=function(){if(MODE==='booked')drawBooked()};
api('/tcs-app/accounts.json').then(function(d){live=d.live;
 $('acc').innerHTML=d.accounts.map(function(a){return '<option value="'+esc(a.id)+'">'+esc(a.name)+'</option>'}).join('');
 loadCc().then(show)});
})();
</script>"""
