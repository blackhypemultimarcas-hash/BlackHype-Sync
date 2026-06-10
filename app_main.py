#!/usr/bin/env python3
"""
BlackHype — Sync Panel
Sincroniza o metafield custom.checkout_store_variant_id entre a loja de
navegação (Store 1) e a loja de checkout (Store 2) da BlackHype.
"""

import json
import os
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests as http
from flask import Flask, jsonify, render_template, request

app = Flask(__name__)

# ── Token loader ──────────────────────────────────────────────────────────────

def _load_token(env_key: str) -> str:
    val = os.environ.get(env_key, "")
    if not val:
        try:
            import config as _cfg
            val = getattr(_cfg, env_key, "")
        except ImportError:
            pass
    return val

# ── Configuração da loja ──────────────────────────────────────────────────────

STORE1_DOMAIN = "02pbvf-an.myshopify.com"   # Navegação
STORE2_DOMAIN = "xzvgfq-si.myshopify.com"   # Checkout

STORE1_TOKEN = _load_token("STORE1_TOKEN")
STORE2_TOKEN = _load_token("STORE2_TOKEN")

API_VERSION  = "2024-10"
RATE_LIMIT   = 0.3
MF_NS        = "custom"
MF_KEY       = "checkout_store_variant_id"
MAPPINGS_FILE = "mappings.json"

# ── Estado em memória ─────────────────────────────────────────────────────────

_cache       = {"store1": [], "store2": []}
_status      = {"store1": "idle", "store2": "idle"}
_cache_lock  = threading.Lock()
_sync        = {"running": False, "total": 0, "done": 0, "errors": 0, "log": [], "finished": False}
_sync_lock   = threading.Lock()

# ── Helpers Shopify ───────────────────────────────────────────────────────────

def _url(domain: str, path: str) -> str:
    return "https://{}/admin/api/{}/{}".format(domain, API_VERSION, path)

def _hdr(token: str) -> Dict[str, str]:
    return {"X-Shopify-Access-Token": token, "Content-Type": "application/json"}

def _next_cursor(link: Optional[str]) -> Optional[str]:
    if not link:
        return None
    m = re.search(r'page_info=([^&>]+)[^>]*>;\s*rel="next"', link)
    return m.group(1) if m else None

def _get(url: str, token: str, params: Optional[Dict] = None) -> http.Response:
    time.sleep(RATE_LIMIT)
    r = http.get(url, headers=_hdr(token), params=params, timeout=30)
    r.raise_for_status()
    return r

def _put(url: str, token: str, body: Dict) -> http.Response:
    time.sleep(RATE_LIMIT)
    r = http.put(url, headers=_hdr(token), json=body, timeout=30)
    r.raise_for_status()
    return r

def _post(url: str, token: str, body: Dict) -> http.Response:
    time.sleep(RATE_LIMIT)
    r = http.post(url, headers=_hdr(token), json=body, timeout=30)
    r.raise_for_status()
    return r

# ── Busca de produtos ─────────────────────────────────────────────────────────

def _do_load(store_key: str) -> None:
    domain = STORE1_DOMAIN if store_key == "store1" else STORE2_DOMAIN
    token  = STORE1_TOKEN  if store_key == "store1" else STORE2_TOKEN
    try:
        _status[store_key] = "loading"
        with _cache_lock:
            _cache[store_key] = []

        url    = _url(domain, "products.json")
        cursor = None
        while True:
            params = {"limit": 250, "page_info": cursor} if cursor else {
                "limit": 250, "fields": "id,title,variants,images"
            }
            r = _get(url, token, params)
            page_products = []
            for p in r.json().get("products", []):
                imgs = p.get("images", [])
                page_products.append({
                    "id":    p["id"],
                    "title": p.get("title", ""),
                    "image": imgs[0]["src"] if imgs else None,
                    "variants": [
                        {"id": v["id"], "title": v.get("title", ""),
                         "sku": v.get("sku", ""), "price": v.get("price", "")}
                        for v in p.get("variants", [])
                    ],
                })
            with _cache_lock:
                _cache[store_key].extend(page_products)
            cursor = _next_cursor(r.headers.get("Link"))
            if not cursor:
                break

        _status[store_key] = "ready"
    except Exception as exc:
        _status[store_key] = "error:{}".format(exc)

# ── Auto-match ────────────────────────────────────────────────────────────────

def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def run_auto_match() -> Tuple[int, int]:
    import difflib

    with _cache_lock:
        s1 = list(_cache["store1"])
        s2 = list(_cache["store2"])

    s2_idx: Dict    = {}
    s2_pnorms: List = []

    for p2 in s2:
        pn = _norm(p2["title"])
        if pn not in s2_pnorms:
            s2_pnorms.append(pn)
        for v2 in p2["variants"]:
            s2_idx[(_norm(p2["title"]), _norm(v2["title"]))] = {
                "store2_variant_id":    v2["id"],
                "store2_product_title": p2["title"],
                "store2_variant_title": v2["title"],
            }

    mappings  = load_mappings()
    new_count = 0
    already   = 0

    for p1 in s1:
        p1n        = _norm(p1["title"])
        matched_pn = p1n if p1n in s2_pnorms else None
        if not matched_pn:
            close      = difflib.get_close_matches(p1n, s2_pnorms, n=1, cutoff=0.85)
            matched_pn = close[0] if close else None
        if not matched_pn:
            continue

        var_norms = [k[1] for k in s2_idx if k[0] == matched_pn]

        for v1 in p1["variants"]:
            sid = str(v1["id"])
            if sid in mappings:
                already += 1
                continue

            v1n   = _norm(v1["title"])
            entry = s2_idx.get((matched_pn, v1n))
            if not entry:
                close = difflib.get_close_matches(v1n, var_norms, n=1, cutoff=0.80)
                if close:
                    entry = s2_idx.get((matched_pn, close[0]))

            if entry:
                mappings[sid] = {
                    "store1_variant_id":    v1["id"],
                    "store1_product_title": p1["title"],
                    "store1_variant_title": v1["title"],
                    "store2_variant_id":    entry["store2_variant_id"],
                    "store2_product_title": entry["store2_product_title"],
                    "store2_variant_title": entry["store2_variant_title"],
                    "method": "auto",
                }
                new_count += 1

    save_mappings(mappings)
    return (new_count, already)

# ── Persistência ──────────────────────────────────────────────────────────────

def load_mappings() -> Dict:
    if os.path.exists(MAPPINGS_FILE):
        with open(MAPPINGS_FILE, "r", encoding="utf-8") as fh:
            return json.load(fh)
    return {}


def save_mappings(m: Dict) -> None:
    with open(MAPPINGS_FILE, "w", encoding="utf-8") as fh:
        json.dump(m, fh, indent=2, ensure_ascii=False)

# ── Sync ──────────────────────────────────────────────────────────────────────

def _find_product_id(variant_id: int) -> Optional[int]:
    with _cache_lock:
        products = list(_cache["store1"])
    for p in products:
        for v in p["variants"]:
            if v["id"] == variant_id:
                return p["id"]
    return None


def _get_existing_mf(domain: str, token: str, pid: int, vid: int) -> Optional[Dict]:
    url = _url(domain, "products/{}/variants/{}/metafields.json".format(pid, vid))
    try:
        r   = _get(url, token, {"namespace": MF_NS, "key": MF_KEY})
        mfs = r.json().get("metafields", [])
        return mfs[0] if mfs else None
    except http.HTTPError:
        return None


def _do_sync() -> None:
    mappings = load_mappings()
    items    = list(mappings.values())

    with _sync_lock:
        _sync.update({"running": True, "total": len(items), "done": 0,
                       "errors": 0, "log": [], "finished": False})

    try:
        for item in items:
            s1id  = item["store1_variant_id"]
            s2id  = item["store2_variant_id"]
            label = "{} / {}".format(item["store1_product_title"], item["store1_variant_title"])
            pid   = _find_product_id(s1id)

            if not pid:
                with _sync_lock:
                    _sync["done"]   += 1
                    _sync["errors"] += 1
                    _sync["log"].append({"ok": False, "label": label, "msg": "produto não encontrado no cache"})
                continue

            existing = _get_existing_mf(STORE1_DOMAIN, STORE1_TOKEN, pid, s1id)

            try:
                create_body = {"metafield": {"namespace": MF_NS, "key": MF_KEY, "value": str(s2id), "type": "single_line_text_field"}}
                if existing:
                    try:
                        mf_url = _url(STORE1_DOMAIN, "metafields/{}.json".format(existing["id"]))
                        _put(mf_url, STORE1_TOKEN, {"metafield": {"id": existing["id"], "value": str(s2id)}})
                        action = "atualizado"
                    except http.HTTPError:
                        del_url = _url(STORE1_DOMAIN, "metafields/{}.json".format(existing["id"]))
                        time.sleep(RATE_LIMIT)
                        http.delete(del_url, headers=_hdr(STORE1_TOKEN), timeout=30)
                        mf_url = _url(STORE1_DOMAIN, "products/{}/variants/{}/metafields.json".format(pid, s1id))
                        _post(mf_url, STORE1_TOKEN, create_body)
                        action = "recriado"
                else:
                    mf_url = _url(STORE1_DOMAIN, "products/{}/variants/{}/metafields.json".format(pid, s1id))
                    _post(mf_url, STORE1_TOKEN, create_body)
                    action = "criado"

                with _sync_lock:
                    _sync["done"] += 1
                    _sync["log"].append({"ok": True, "label": label, "action": action})

            except http.HTTPError as exc:
                with _sync_lock:
                    _sync["done"]   += 1
                    _sync["errors"] += 1
                    _sync["log"].append({"ok": False, "label": label, "msg": str(exc)})

    finally:
        with _sync_lock:
            _sync["running"]  = False
            _sync["finished"] = True

# ── Rotas Flask ───────────────────────────────────────────────────────────────

@app.route("/")
def home():
    return render_template("blackhype.html",
                           store1_domain=STORE1_DOMAIN,
                           store2_domain=STORE2_DOMAIN,
                           base="")


@app.route("/api/store/<store_key>/products")
def api_products(store_key):
    if store_key not in ("store1", "store2"):
        return jsonify({"error": "invalid"}), 400
    with _cache_lock:
        data = list(_cache[store_key])
    return jsonify({"products": data, "status": _status[store_key]})


@app.route("/api/store/<store_key>/load", methods=["POST"])
def api_load(store_key):
    if store_key not in ("store1", "store2"):
        return jsonify({"error": "invalid"}), 400
    if _status[store_key] == "loading":
        return jsonify({"error": "already loading"}), 409
    threading.Thread(target=_do_load, args=(store_key,), daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/mappings", methods=["GET"])
def api_mappings_get():
    return jsonify(load_mappings())


@app.route("/api/mappings", methods=["POST"])
def api_mappings_post():
    d        = request.json or {}
    required = ["store1_variant_id", "store1_product_title", "store1_variant_title",
                "store2_variant_id", "store2_product_title", "store2_variant_title"]
    for k in required:
        if k not in d:
            return jsonify({"error": "missing: " + k}), 400
    mappings = load_mappings()
    key      = str(d["store1_variant_id"])
    mappings[key] = dict(d)
    mappings[key]["method"] = d.get("method", "manual")
    save_mappings(mappings)
    return jsonify({"ok": True, "key": key})


@app.route("/api/mappings/<s1id>", methods=["DELETE"])
def api_mappings_delete(s1id):
    mappings = load_mappings()
    mappings.pop(s1id, None)
    save_mappings(mappings)
    return jsonify({"ok": True})


@app.route("/api/mappings/clear", methods=["POST"])
def api_mappings_clear():
    save_mappings({})
    return jsonify({"ok": True})


@app.route("/api/auto-match", methods=["POST"])
def api_auto_match():
    with _cache_lock:
        has_s1 = bool(_cache["store1"])
        has_s2 = bool(_cache["store2"])
    if not has_s1 or not has_s2:
        return jsonify({"error": "Carregue os produtos das duas lojas primeiro."}), 400
    new_c, already = run_auto_match()
    return jsonify({"new": new_c, "already": already})


@app.route("/api/sync", methods=["POST"])
def api_sync():
    with _sync_lock:
        if _sync["running"]:
            return jsonify({"error": "Sync já em andamento."}), 409
    if not load_mappings():
        return jsonify({"error": "Nenhum mapeamento para sincronizar."}), 400
    threading.Thread(target=_do_sync, daemon=True).start()
    return jsonify({"ok": True})


@app.route("/api/sync/reset", methods=["POST"])
def api_sync_reset():
    with _sync_lock:
        _sync.update({"running": False, "finished": True})
    return jsonify({"ok": True})


@app.route("/api/sync/progress")
def api_sync_progress():
    with _sync_lock:
        return jsonify(dict(_sync))


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    print("\n BlackHype — Sync Panel")
    print(" Acesse: http://localhost:{}\n".format(port))
    app.run(debug=False, host="0.0.0.0", port=port, threaded=True)
