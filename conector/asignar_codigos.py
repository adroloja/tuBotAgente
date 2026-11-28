"""Empareja cada plato/tamaño de la carta del agente con su código de PizzaGest.

Uso:  python3 conector/asignar_codigos.py [--carta cartas/atracon.json] [--csv codigos/carta_completa_atracon.csv]

Genera <carta>_codigos.json (p. ej. cartas/atracon_codigos.json) con una entrada por plato y tamaño:
    {"plato": "AC/DC", "talla": "grande", "codigo": "PGACDC", "tpv": "Pizza Gr. AC/DC",
     "precio_carta": 19.7, "precio_tpv": 19.7, "estado": "auto" | "dudoso" | "sin_codigo" | "manual"}

Las entradas con estado "manual" no se tocan al volver a ejecutarlo: para corregir un emparejamiento,
cambia "codigo" y pon "estado": "manual". Las "dudoso" (nombre parecido pero no igual, o precio distinto)
y "sin_codigo" hay que revisarlas a mano: el servidor no manda al TPV un pedido con un plato sin código.
"""
import argparse
import csv
import difflib
import json
import re
import unicodedata
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent

# Familia de PizzaGest → tamaño de la carta del agente (solo pizzas: el resto son de tamaño único)
FAMILIA_TALLA = {"pizza pequena": "pequeña", "pizza mediana": "mediana", "pizza grande": "grande", "pizza xxl": "xxl"}

# Palabras que PizzaGest pone delante del nombre y que en la carta no aparecen
_PREFIJOS = re.compile(r"^(pizz?a?\s+)?(peq|med|gr|gde|xxl|pequena|mediana|grande)\b\.?\s*")


def normalizar(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def nombre_tpv(descripcion: str, es_pizza: bool) -> str:
    n = normalizar(descripcion)
    if es_pizza:
        n = _PREFIJOS.sub("", n).strip()
    return n


def precio(texto) -> float | None:
    if texto in (None, ""):
        return None
    if isinstance(texto, (int, float)):
        return float(texto)
    m = re.search(r"\d+(?:[.,]\d+)?", str(texto))
    return float(m.group().replace(",", ".")) if m else None


def talla_carta(talla: str) -> str:
    t = normalizar(talla).replace(" ", "")
    return {"pequena": "pequeña"}.get(t, t)


def cargar_csv(ruta: Path) -> list[dict]:
    with open(ruta, encoding="utf-8-sig", newline="") as f:
        filas = list(csv.DictReader(f, delimiter=";"))
    productos = []
    for fila in filas:
        codigo = (fila.get("Código") or "").strip()
        if not codigo:
            continue
        familia = normalizar(fila.get("Familia") or "")
        talla = FAMILIA_TALLA.get(familia)
        productos.append({
            "codigo": codigo,
            "descripcion": fila["Descripción"].strip(),
            "nombre": nombre_tpv(fila["Descripción"], talla is not None),
            "talla": talla,
            "precio": precio(fila.get("PVP Local")),
            "precio_dom": precio(fila.get("PVP Dom.")),
        })
    return productos


_VACIAS = {"a", "al", "la", "las", "el", "los", "de", "del", "con", "y", "en", "x", "por"}


def _palabras(texto: str) -> set[str]:
    return {w for w in texto.split() if w not in _VACIAS}


def mismas_palabras(a: str, b: str) -> bool:
    """Cada palabra que no está en ambos nombres se parece mucho a otra del otro (erratas: "Frankurt", "Gamberi").
    "pollo" frente a "lomo" no vale: es otro plato."""
    pa, pb = _palabras(a), _palabras(b)
    for w in pa ^ pb:
        otras = pb if w in pa else pa
        if not any(difflib.SequenceMatcher(None, w, o).ratio() >= 0.8 for o in otras):
            return False
    return True


def parecido(a: str, b: str) -> float:
    """0..1. Combina el parecido de la cadena con el de las palabras (el orden importa poco)."""
    a, b = " ".join(w for w in a.split() if w not in _VACIAS), " ".join(w for w in b.split() if w not in _VACIAS)
    r = difflib.SequenceMatcher(None, a, b).ratio()
    pa, pb = set(a.split()), set(b.split())
    jac = len(pa & pb) / len(pa | pb) if pa | pb else 0
    return max(r, jac)


def emparejar(plato: str, talla: str, productos: list[dict], precio_carta: float | None) -> tuple[dict | None, str]:
    nombre = normalizar(plato)
    es_pizza = talla in FAMILIA_TALLA.values()
    candidatos = [p for p in productos if p["talla"] == talla] if es_pizza else [p for p in productos if p["talla"] is None]
    if es_pizza:
        nombre = _PREFIJOS.sub("", nombre).strip()
    mejores = sorted(candidatos, key=lambda p: parecido(nombre, p["nombre"]), reverse=True)[:5]
    if not mejores:
        return None, "sin_codigo"
    # Entre los más parecidos, preferir el que tiene el mismo precio
    puntuados = []
    for p in mejores:
        s = parecido(nombre, p["nombre"])
        mismo_precio = precio_carta is not None and precio_carta in (p["precio"], p["precio_dom"])
        puntuados.append((s + (0.15 if mismo_precio else 0), s, mismo_precio, p))
    puntuados.sort(key=lambda x: x[0], reverse=True)
    _, s, _, p = puntuados[0]
    if s >= 0.85 and mismas_palabras(nombre, p["nombre"]):   # mismo nombre salvo tildes o una letra ("Bolognese"/"Bolognesa"): el precio no cuenta, la carta puede estar desfasada
        return p, "auto"
    if s >= 0.55:
        return p, "dudoso"
    return None, "sin_codigo"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--carta", default="cartas/atracon.json")
    ap.add_argument("--csv", default="codigos/carta_completa_atracon.csv")
    args = ap.parse_args()

    ruta_carta = RAIZ / args.carta
    ruta_salida = ruta_carta.with_name(ruta_carta.stem + "_codigos.json")
    carta = json.loads(ruta_carta.read_text(encoding="utf-8"))
    productos = cargar_csv(RAIZ / args.csv)

    previas = {}
    if ruta_salida.exists():
        for e in json.loads(ruta_salida.read_text(encoding="utf-8")):
            previas[(e["plato"], e["talla"])] = e

    salida = []
    for cat in carta["carta"]:
        for plato in cat["platos"]:
            for talla_txt, precio_txt in (plato.get("precios") or {"unico": None}).items():
                talla = talla_carta(talla_txt)
                clave = (plato["nombre"], talla)
                if clave in previas and previas[clave].get("estado") == "manual":
                    salida.append(previas[clave])
                    continue
                pc = precio(precio_txt)
                p, estado = emparejar(plato["nombre"], talla, productos, pc)
                salida.append({
                    "categoria": cat["categoria"], "plato": plato["nombre"], "talla": talla,
                    "codigo": p["codigo"] if p else None, "tpv": p["descripcion"] if p else None,
                    "precio_carta": pc, "precio_tpv": p["precio"] if p else None, "estado": estado,
                })
                if p and pc is not None and p["precio"] is not None and abs(pc - p["precio"]) > 0.005:
                    salida[-1]["precio_distinto"] = True

    ruta_salida.write_text(json.dumps(salida, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    cuenta = {}
    for e in salida:
        cuenta[e["estado"]] = cuenta.get(e["estado"], 0) + 1
    print(f"{ruta_salida.relative_to(RAIZ)}: {len(salida)} entradas {cuenta}, "
          f"{sum(1 for e in salida if e.get('precio_distinto'))} con precio distinto al de PizzaGest")
    for e in salida:
        if e["estado"] in ("dudoso", "sin_codigo"):
            print(f"  [{e['estado']:10}] {e['plato']} ({e['talla']}, {e['precio_carta']}) → "
                  f"{e['codigo']} {e['tpv']!r} {e['precio_tpv']}")


if __name__ == "__main__":
    main()
