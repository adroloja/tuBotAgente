#!/usr/bin/env python3
"""
Scraper de la carta de Fusión Loja (https://fusionloja.com) -> JSON.

Estrategia:
  1. WooCommerce Store API pública (/wp-json/wc/store/v1): productos, categorías,
     atributos (tamaños) y precio de cada variación.
  2. Si la API está desactivada, fallback a HTML: categorías -> fichas de producto,
     leyendo el JSON `data-product_variations` del formulario de variaciones.

Uso:
  pip install requests beautifulsoup4
  python scraper_fusionloja.py                 # API (con fallback automático)
  python scraper_fusionloja.py --html          # forzar modo HTML
  python scraper_fusionloja.py -o carta.json --delay 0.5
"""
import argparse
import html as htmllib
import json
import re
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE = "https://fusionloja.com"
API = f"{BASE}/wp-json/wc/store/v1"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "Accept-Language": "es-ES,es;q=0.9",
}

RESTAURANTE = {
    "nombre": "Fusión Loja",
    "web": BASE,
    "direccion": "C/ Granada 19, Loja (Granada)",
    "telefonos": ["958 32 21 12", "958 32 29 29"],
    "horario": {
        "lunes_jueves_domingo": ["12:00-16:00", "19:30-23:30"],
        "viernes_sabado": ["12:00-16:00", "20:00-00:00"],
    },
    "precios_con_iva": True,
    "moneda": "EUR",
}

S = requests.Session()
S.headers.update(HEADERS)
DELAY = 0.4


# ----------------------------------------------------------------- utilidades
def get(url, **kw):
    last = None
    for i in range(4):
        try:
            r = S.get(url, timeout=30, **kw)
            if r.status_code in (429, 500, 502, 503, 504):
                time.sleep(2 * (i + 1))
                last = r
                continue
            r.raise_for_status()
            return r
        except requests.RequestException as e:
            last = e
            time.sleep(2 * (i + 1))
    raise RuntimeError(f"GET {url} falló: {last}")


def clean(fragment):
    if not fragment:
        return ""
    txt = BeautifulSoup(fragment, "html.parser").get_text(" ", strip=True)
    txt = htmllib.unescape(txt).replace("\xa0", " ")
    return re.sub(r"\s+", " ", txt).strip()


SHORT_DESC_SEL = "div.woocommerce-product-details__short-description"


def short_desc_from_html(page_html):
    """Texto del div .woocommerce-product-details__short-description (ignora <p>&nbsp;</p>)."""
    soup = BeautifulSoup(page_html, "html.parser")
    div = soup.select_one(SHORT_DESC_SEL)
    if not div:
        return ""
    parrafos = [clean(str(p)) for p in div.find_all("p")] or [clean(str(div))]
    return " ".join(t for t in parrafos if t).strip()


def parse_ingredientes(desc):
    """'Mozzarella, pulled pork, cebolla y guanciale.' -> lista."""
    if not desc or not desc.strip():
        return None
    t = desc.strip().rstrip(".")
    parts = re.split(r",|;|\s+\+\s+|\s+y\s+|\s*\n\s*", t)
    out = []
    for p in parts:
        p = p.strip(" .·-").strip()
        if p:
            out.append(p[0].upper() + p[1:] if len(p) > 1 else p)
    return out


def eur(amount, minor=2):
    if amount in (None, ""):
        return None
    return round(int(amount) / (10 ** int(minor)), 2)


def eur_text(txt):
    """'€14,90' -> 14.9"""
    m = re.search(r"(\d+(?:\.\d{3})*(?:,\d{1,2})?)", txt or "")
    return float(m.group(1).replace(".", "").replace(",", ".")) if m else None


def nice_name(name):
    """'pIZZA POLLO EXTREME fUSIÓN' -> tal cual pero sin espacios raros."""
    return re.sub(r"\s+", " ", htmllib.unescape(name or "")).strip()


# ----------------------------------------------------------------- modo API
def api_available():
    try:
        r = S.get(f"{API}/products", params={"per_page": 1}, timeout=20)
        return r.status_code == 200 and isinstance(r.json(), list)
    except Exception:
        return False


def api_paginate(path, params=None):
    params = dict(params or {}, per_page=100)
    page, out = 1, []
    while True:
        params["page"] = page
        r = get(f"{API}{path}", params=params)
        data = r.json()
        if not data:
            break
        out.extend(data)
        total = int(r.headers.get("X-WP-TotalPages", page))
        if page >= total:
            break
        page += 1
        time.sleep(DELAY)
    return out


def api_variations(prod):
    # slug -> nombre legible de cada término de atributo
    term_names = {}
    for att in prod.get("attributes", []):
        for t in att.get("terms", []):
            term_names[(att["name"].lower(), t["slug"])] = t["name"]
            term_names[(att.get("taxonomy", "") or "", t["slug"])] = t["name"]

    variantes = []
    for v in prod.get("variations", []):
        try:
            d = get(f"{API}/products/{v['id']}").json()
        except RuntimeError:
            continue
        pr = d.get("prices", {})
        minor = pr.get("currency_minor_unit", 2)
        opciones = {}
        for a in v.get("attributes", []):
            val = a.get("value", "")
            opciones[a["name"]] = term_names.get((a["name"].lower(), val), val)
        variantes.append({
            "id": v["id"],
            "opciones": opciones,
            "precio": eur(pr.get("price"), minor),
            "precio_regular": eur(pr.get("regular_price"), minor),
            "en_stock": d.get("is_in_stock"),
        })
        time.sleep(DELAY)
    return variantes


def scrape_api():
    print("[API] categorías...", file=sys.stderr)
    cats = api_paginate("/products/categories")
    print(f"[API] {len(cats)} categorías. Productos...", file=sys.stderr)
    prods = api_paginate("/products")
    print(f"[API] {len(prods)} productos.", file=sys.stderr)

    productos = []
    for i, p in enumerate(prods, 1):
        pr = p.get("prices", {})
        minor = pr.get("currency_minor_unit", 2)
        short = clean(p.get("short_description"))
        longd = clean(p.get("description"))
        if not short and p.get("permalink"):
            try:
                short = short_desc_from_html(get(p["permalink"]).text)
                time.sleep(DELAY)
            except RuntimeError:
                pass
        desc = short or longd
        item = {
            "id": p["id"],
            "nombre": nice_name(p["name"]),
            "slug": p["slug"],
            "url": p.get("permalink"),
            "tipo": p.get("type"),
            "categorias": [c["name"] for c in p.get("categories", [])],
            "descripcion": desc,
            "descripcion_larga": longd if longd and longd != desc else None,
            "ingredientes": parse_ingredientes(desc),
            "precio": eur(pr.get("price"), minor),
            "precio_min": eur((pr.get("price_range") or {}).get("min_amount"), minor),
            "precio_max": eur((pr.get("price_range") or {}).get("max_amount"), minor),
            "atributos": {
                a["name"]: [t["name"] for t in a.get("terms", [])]
                for a in p.get("attributes", [])
            },
            "variantes": [],
            "en_stock": p.get("is_in_stock"),
            "imagen": (p.get("images") or [{}])[0].get("src"),
        }
        if p.get("type") == "variable" and p.get("variations"):
            print(f"  [{i}/{len(prods)}] variaciones: {item['nombre']}", file=sys.stderr)
            item["variantes"] = api_variations(p)
            if not item["variantes"] and item["url"]:
                item["variantes"] = html_variations(get(item["url"]).text)
        productos.append(item)

    categorias = [{
        "id": c["id"], "nombre": nice_name(c["name"]), "slug": c["slug"],
        "padre": c.get("parent") or None, "num_productos": c.get("count"),
    } for c in cats]
    return categorias, productos


# ----------------------------------------------------------------- modo HTML
def html_variations(page_html):
    soup = BeautifulSoup(page_html, "html.parser")
    form = soup.select_one("form.variations_form")
    if not form:
        return []
    raw = form.get("data-product_variations")
    if not raw or raw == "false":
        return []  # variaciones por AJAX (>30): la API sí las daría
    data = json.loads(raw)

    # etiquetas legibles: attribute_pa_tamano -> "Tamaño", valor slug -> texto
    labels, values = {}, {}
    for sel in form.select("table.variations select, .variations select"):
        name = sel.get("name") or sel.get("data-attribute_name")
        lab = form.select_one(f"label[for='{sel.get('id')}']")
        labels[name] = clean(str(lab)) if lab else name.replace("attribute_pa_", "").replace("attribute_", "")
        for opt in sel.select("option"):
            if opt.get("value"):
                values[(name, opt["value"])] = clean(opt.text)

    out = []
    for v in data:
        opciones = {labels.get(k, k): values.get((k, val), val) for k, val in v.get("attributes", {}).items()}
        out.append({
            "id": v.get("variation_id"),
            "opciones": opciones,
            "precio": v.get("display_price"),
            "precio_regular": v.get("display_regular_price"),
            "en_stock": v.get("is_in_stock"),
        })
    return out


def html_extras(soup):
    """Best-effort para plugins de extras/añadidos (ingredientes extra, salsas...)."""
    form = soup.select_one("form.cart")
    if not form:
        return []
    extras = []
    for lab in form.select("label"):
        if lab.find_parent("table", class_="variations"):
            continue
        txt = clean(str(lab))
        if "€" in txt:
            extras.append({"texto": txt, "precio": eur_text(txt.split("€")[-1] if txt.rstrip().endswith("€") else txt[txt.find("€"):])})
    return extras


def html_product(url):
    page_html = get(url).text
    soup = BeautifulSoup(page_html, "html.parser")
    h1 = soup.select_one("h1.product_title, h1")
    longd = soup.select_one("#tab-description")
    desc = short_desc_from_html(page_html)
    if not desc:
        og = soup.select_one("meta[property='og:description']")
        desc = clean(og["content"]) if og and og.get("content") else ""
    price_el = soup.select_one("p.price, .summary .price")
    price_txt = clean(str(price_el)) if price_el else ""
    precios = [eur_text(x) for x in re.findall(r"€\s?[\d.,]+", price_txt)]
    cats = [clean(str(a)) for a in soup.select(".posted_in a")]
    variantes = html_variations(str(soup))
    return {
        "nombre": nice_name(h1.text if h1 else ""),
        "slug": url.rstrip("/").split("/")[-1],
        "url": url,
        "tipo": "variable" if variantes or len(precios) > 1 else "simple",
        "categorias": cats,
        "descripcion": desc,
        "descripcion_larga": clean(str(longd)) if longd else None,
        "ingredientes": parse_ingredientes(desc),
        "precio": precios[0] if len(precios) == 1 else None,
        "precio_min": min(precios) if precios else None,
        "precio_max": max(precios) if precios else None,
        "variantes": variantes,
        "extras": html_extras(soup),
    }


def scrape_html():
    soup = BeautifulSoup(get(f"{BASE}/tienda/").text, "html.parser")
    cat_urls = sorted({a["href"].split("?")[0] for a in soup.select("a[href*='/categoria-producto/']")})
    print(f"[HTML] {len(cat_urls)} categorías", file=sys.stderr)

    prod_urls, categorias = {}, []
    for cu in cat_urls:
        page, found = 1, []
        while True:
            url = cu if page == 1 else urljoin(cu, f"page/{page}/")
            r = S.get(url, timeout=30)
            if r.status_code != 200:
                break
            s = BeautifulSoup(r.text, "html.parser")
            links = [a["href"] for a in s.select("ul.products li.product a[href*='/producto/']")]
            if not links:
                break
            found.extend(links)
            if not s.select_one("a.next.page-numbers"):
                break
            page += 1
            time.sleep(DELAY)
        found = list(dict.fromkeys(found))
        slug = cu.rstrip("/").split("/")[-1]
        categorias.append({"slug": slug, "url": cu, "num_productos": len(found)})
        for u in found:
            prod_urls.setdefault(u, None)
        time.sleep(DELAY)

    print(f"[HTML] {len(prod_urls)} productos únicos", file=sys.stderr)
    productos = []
    for i, u in enumerate(prod_urls, 1):
        print(f"  [{i}/{len(prod_urls)}] {u}", file=sys.stderr)
        try:
            productos.append(html_product(u))
        except Exception as e:
            print(f"    ! error: {e}", file=sys.stderr)
        time.sleep(DELAY)
    return categorias, productos


# ----------------------------------------------------------------- main
def main():
    global DELAY
    ap = argparse.ArgumentParser()
    ap.add_argument("-o", "--output", default="carta_fusionloja.json")
    ap.add_argument("--html", action="store_true", help="forzar scraping HTML")
    ap.add_argument("--delay", type=float, default=0.4)
    args = ap.parse_args()
    DELAY = args.delay

    if not args.html and api_available():
        modo = "store_api"
        categorias, productos = scrape_api()
    else:
        modo = "html"
        categorias, productos = scrape_html()

    # tamaños resumidos (lo más útil para un agente de pedidos)
    for p in productos:
        tam = []
        for v in p.get("variantes", []):
            etiqueta = " / ".join(str(x) for x in v["opciones"].values())
            tam.append({"tamano": etiqueta, "precio": v["precio"]})
        p["tamanos"] = sorted(tam, key=lambda t: (t["precio"] is None, t["precio"]))

    productos.sort(key=lambda p: ((p["categorias"] or ["~"])[0], p["nombre"]))
    out = {
        "restaurante": RESTAURANTE,
        "fuente": BASE,
        "modo_scraping": modo,
        "fecha_scraping": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "num_productos": len(productos),
        "categorias": categorias,
        "productos": productos,
    }
    with open(args.output, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print(f"OK -> {args.output} ({len(productos)} productos, modo {modo})", file=sys.stderr)


if __name__ == "__main__":
    main()
