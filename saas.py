"""
Conexión con el SaaS de gestión: carta con disponibilidad en vivo, estado del local, zonas de reparto y comandas.

  python main_local.py --local [NOMBRE]      (SAAS_URL y SAAS_API_KEY[_NOMBRE] en el .env)

La carta del SaaS se convierte al mismo formato que los JSON de cartas/, así que el resto del agente (búsqueda difusa,
validación de precios y tamaños, prompts) no cambia. `CartaSaaS` la vuelve a leer cada SAAS_REFRESCO_S segundos
(producto agotado, sección desactivada, reparto cerrado...) y, al confirmar, crea la comanda en el SaaS (canal VOICE_AGENT).

API del agente (backend: API_REFERENCE.md §26). La API key (cabecera X-Api-Key) identifica el local: no hay slug ni id.
  GET  /api/agent/config          local (horario, reparto/recogida activos, pagos aceptados) + zonas de reparto
  GET  /api/agent/menu            secciones, productos, tamaños, extras, masa, disponibilidad (ETag)
  GET  /api/agent/delivery-check  ¿se reparte a esta dirección? y en qué zona
  POST /api/agent/orders/quote    total real (se compara con el que oyó el cliente)
  POST /api/agent/orders          crear la comanda (Idempotency-Key obligatoria: reintentar es seguro)
  GET  /api/agent/reservations/availability   horas con mesa libre (mesas ocupadas ahora + reservas) y, con time, esa hora
  POST /api/agent/reservations    reservar mesa (Idempotency-Key); GET ?phone= sus reservas; PUT /{code} cambiarla;
                                  POST /{code}/cancel anularla (§26.9 y §32.6)
"""
import hashlib
import json
import os
import re
import threading
import time
import uuid
from difflib import SequenceMatcher

import httpx

import config
from datetime import date, datetime, time as dtime, timedelta

from carta import Carta, _euros, _sin_acentos, texto_cuando

# removedIngredientIds lleva el id del INGREDIENTE (ingredients[].ingredientId), no el de la línea de receta (confirmado con el backend)
_CAMPO_ID_INGREDIENTE = "ingredientId"

_DIAS = {"MONDAY": "lunes", "TUESDAY": "martes", "WEDNESDAY": "miercoles", "THURSDAY": "jueves",
         "FRIDAY": "viernes", "SATURDAY": "sabado", "SUNDAY": "domingo"}
_TIPO_API = {"domicilio": "DELIVERY", "recoger": "TAKEAWAY"}
_PAGO_API = {"efectivo": "CASH", "tarjeta": "CARD"}
_PAGO_CARTA = {v: k for k, v in _PAGO_API.items()}
# Lo que dice el cliente que obliga a que una persona revise la comanda
_RE_ALERGIA = re.compile(r"alerg|intoleran|celiac|gluten|lactosa|frutos secos|cacahuete|marisco", re.IGNORECASE)


# ── Cliente HTTP ────────────────────────────────────────────────────────────

class ErrorSaaS(Exception):
    """kind: 'sin_conexion' (no llegó) | 'rechazado' (el SaaS dijo que no) | 'dudoso' (pudo llegar: reintentar con la misma clave)."""

    def __init__(self, kind: str, mensaje: str, codigo: str | None = None):
        super().__init__(mensaje)
        self.kind, self.mensaje, self.codigo = kind, mensaje, codigo


def _texto_error(r: httpx.Response) -> tuple[str, str | None]:
    """(mensaje, código) de un 4xx del backend: { code, message } o { fieldErrors }."""
    try:
        j = r.json()
    except ValueError:
        return f"HTTP {r.status_code}", None
    if not isinstance(j, dict):
        return f"HTTP {r.status_code}", None
    campos = j.get("fieldErrors")
    if campos:
        detalle = "; ".join(f"{c}: {m}" for c, m in (campos.items() if isinstance(campos, dict)
                                                       else ((e.get("field"), e.get("message")) for e in campos)))
        return f"datos no válidos ({detalle})", j.get("code")
    return j.get("message") or f"HTTP {r.status_code}", j.get("code")


class ClienteSaaS:
    def __init__(self, url: str, api_key: str, timeout: float = 6.0):
        self._base = f"{url.rstrip('/')}/api/agent"
        self._http = httpx.Client(timeout=timeout, headers={"X-Api-Key": api_key})
        self._menu: tuple[str, dict] | None = None   # (ETag, carta): si no ha cambiado el SaaS contesta 304

    def _pedir(self, metodo: str, ruta: str, timeout: float | None = None, **kw) -> httpx.Response:
        try:
            r = self._http.request(metodo, self._base + ruta, timeout=timeout or self._http.timeout, **kw)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            raise ErrorSaaS("sin_conexion", f"no hay conexión con el SaaS ({type(exc).__name__})")
        except httpx.HTTPError as exc:   # p. ej. ReadTimeout: la petición pudo llegar
            raise ErrorSaaS("dudoso", f"el SaaS no contestó a tiempo ({type(exc).__name__})")
        if r.status_code == 429:
            raise ErrorSaaS("sin_conexion", "demasiadas peticiones al SaaS (429)")
        if r.status_code in (401, 402, 403):
            mensaje, codigo = _texto_error(r)
            raise ErrorSaaS("rechazado", {401: "API key no válida o revocada", 402: "suscripción del local no activa"}.get(
                r.status_code, mensaje), codigo)
        if r.status_code in (400, 404, 409, 422):
            mensaje, codigo = _texto_error(r)
            raise ErrorSaaS("rechazado", mensaje, codigo)
        if r.status_code >= 400:
            raise ErrorSaaS("dudoso", f"el SaaS contestó HTTP {r.status_code}")
        return r

    def config(self, timeout: float | None = None) -> dict:
        """{ pizzeria: {...}, deliveryZones: [...] }"""
        return self._pedir("GET", "/config", timeout).json()

    def menu(self, timeout: float | None = None) -> dict:
        cabeceras = {"If-None-Match": self._menu[0]} if self._menu else {}
        r = self._pedir("GET", "/menu", timeout, headers=cabeceras)
        if r.status_code == 304 and self._menu:
            return self._menu[1]
        carta = r.json()
        self._menu = (r.headers["ETag"], carta) if r.headers.get("ETag") else None
        return carta

    def comprobar_entrega(self, calle: str, ciudad: str, codigo_postal: str = "") -> dict:
        params = {"street": calle, "city": ciudad, **({"postalCode": codigo_postal} if codigo_postal else {})}
        return self._pedir("GET", "/delivery-check", params=params).json()

    def wait_time(self, timeout: float | None = None) -> dict:
        """Espera real de cocina: { pendingPizzas, readyMinutes, deliveryMinutes|None, totalMinutes|None, estimatedReadyAt }"""
        return self._pedir("GET", "/wait-time", timeout).json()

    def presupuesto(self, cuerpo: dict) -> dict:
        return self._pedir("POST", "/orders/quote", json=cuerpo).json()

    def crear_pedido(self, cuerpo: dict, clave: str) -> dict:
        """Con la misma clave y el mismo cuerpo, el SaaS devuelve el pedido original (no crea otro)."""
        return self._pedir("POST", "/orders", json=cuerpo, headers={"Idempotency-Key": clave}).json()

    # Reservas de mesa (§26 / §32)
    def disponibilidad_mesa(self, fecha: str, personas: int, hora: str | None = None) -> dict:
        """{ date, partySize, durationMinutes, slots[{time, reservedAt, available}], openingRanges, message,
        (con hora) available?, alternatives? }. Cuenta las mesas ocupadas ahora y las reservas que se solapan."""
        params = {"date": fecha, "partySize": personas, **({"time": hora} if hora else {})}
        return self._pedir("GET", "/reservations/availability", params=params).json()

    def crear_reserva(self, cuerpo: dict, clave: str) -> dict:
        return self._pedir("POST", "/reservations", json=cuerpo, headers={"Idempotency-Key": clave}).json()

    def reservas_de(self, telefono: str) -> list[dict]:
        r = self._pedir("GET", "/reservations", params={"phone": telefono}).json()
        return r if isinstance(r, list) else r.get("content") or r.get("reservations") or []

    def cancelar_reserva(self, codigo: str) -> dict:
        return self._pedir("POST", f"/reservations/{codigo}/cancel").json()

    def cambiar_reserva(self, codigo: str, cambios: dict) -> dict:
        """{ reservedAt?, partySize?, notes? }: revalida como una nueva (sin contarse a sí misma) y conserva la mesa si puede."""
        return self._pedir("PUT", f"/reservations/{codigo}", json=cambios).json()


# ── Conversión de la carta del SaaS al formato de cartas/*.json ─────────────

def _precio(valor) -> str:
    return _euros(float(valor))


def _hora(texto: str) -> str:
    return texto[:5]   # "12:00:00" → "12:00"


def _a_horario(abierto: list[dict]) -> tuple[dict, dict]:
    """openingHours → ({dia: ["12:00-16:30", ...]}, {"semana": texto, "finde": texto})."""
    por_dia: dict[str, list[str]] = {d: [] for d in _DIAS.values()}
    for tramo in abierto or []:
        dia = _DIAS.get(str(tramo.get("dayOfWeek")).upper())
        if dia:
            por_dia[dia].append(f"{_hora(tramo['openTime'])}-{_hora(tramo['closeTime'])}")

    def texto(dias: list[str]) -> str:
        return "; ".join(f"{d}: {' y '.join(por_dia[d]) or 'cerrado'}" for d in dias)
    return por_dia, {"semana": texto(["lunes", "martes", "miercoles", "jueves"]),
                     "finde": texto(["viernes", "sabado", "domingo"])}


def _es_masa(grupo: dict) -> bool:
    return "masa" in _sin_acentos(grupo.get("name") or "")


def _producto(p: dict, seccion: str) -> tuple[dict, dict]:
    """Producto del SaaS → (plato en formato carta, datos extra de la sección: masa, extras)."""
    tamanos = {s["name"]: s for s in p.get("sizes") or []}
    if tamanos:
        precios = {nombre: _precio(s["price"]) for nombre, s in tamanos.items()}
    else:
        base = p.get("basePrice") if p.get("basePrice") is not None else p.get("fromPrice")
        precios = {"unico": _precio(base or 0)}

    ingredientes = [i["ingredientName"] for i in p.get("ingredients") or [] if i.get("ingredientName")]
    meta = {
        "productId": p["id"],
        "sizes": {_sin_acentos(n): s["id"] for n, s in tamanos.items()},
        "ingredientes": {_sin_acentos(i["ingredientName"]): i.get(_CAMPO_ID_INGREDIENTE)
                         for i in p.get("ingredients") or [] if i.get("ingredientName")},
        # ingredientes de la receta que el local no deja quitar (optional=false en el SaaS)
        "fijos": {_sin_acentos(i["ingredientName"]) for i in p.get("ingredients") or []
                  if i.get("ingredientName") and i.get("optional") is False},
        "opciones": {},          # extra (nombre normalizado) → id de opción
        "precio_opciones": {},   # extra (nombre normalizado) → precio en este producto
        "masas": {},             # masa (nombre normalizado) → id de opción
        "masa_defecto": None,
        "obligatorios": [],      # grupos obligatorios que el agente no sabe elegir
    }
    extras, masas = [], []
    for g in p.get("modifierGroups") or []:
        opciones = [o for o in g.get("options") or [] if o.get("available", True)]
        if _es_masa(g):
            for o in opciones:
                meta["masas"][_sin_acentos(o["name"])] = o["id"]
                masas.append(o["name"].strip())
            meta["masa_defecto"] = opciones[0]["id"] if opciones else None
            continue
        if g.get("required") or (g.get("minSelect") or 0) > 0:
            meta["obligatorios"].append(g.get("name") or "opción obligatoria")
        for o in opciones:
            meta["opciones"][_sin_acentos(o["name"])] = o["id"]
            meta["precio_opciones"][_sin_acentos(o["name"])] = _precio(o.get("price") or 0)
            extras.append({"nombre": o["name"].strip(), "precio": _precio(o.get("price") or 0), "categorias": [seccion]})

    plato = {
        "nombre": p["name"].strip(),
        "precios": precios,
        "ingredientes": ingredientes,
        "descripcion": (p.get("description") or "").strip(),
        "disponible": bool(p.get("available", True)),
        "_extras": [e["nombre"] for e in extras],   # extras disponibles en ESTE producto
        "_saas": meta,
    }
    return plato, {"extras": extras, "masas": masas}


def _de_la_receta(meta: dict, texto: str) -> str | None:
    """Ingrediente de la receta (nombre normalizado) al que se refiere el cliente ("sin cebolla"), o None."""
    clave = _sin_acentos(texto).strip()
    mejor = max(meta["ingredientes"], key=lambda n: (clave in n or n in clave, SequenceMatcher(None, clave, n).ratio()),
                default=None)
    if mejor and (clave in mejor or mejor in clave or SequenceMatcher(None, clave, mejor).ratio() >= 0.8):
        return mejor
    return None


def a_datos_carta(menu: dict, local: dict, zonas: list[dict]) -> tuple[dict, dict]:
    """(datos para Carta, info propia del SaaS: ciudad, zonas, tipos de pedido por sección)."""
    categorias, extras, tipos_seccion = [], {}, {}
    masas, secciones_masa = [], []
    # Si ningún ingrediente de la carta se puede quitar, el backend aún no distingue quitables (optional=false en todos):
    # se deja quitar cualquiera de la receta, como antes
    distingue_quitables = any(i.get("optional") for sec in menu.get("sections") or []
                              for p in sec.get("products") or [] for i in p.get("ingredients") or [])
    for sec in menu.get("sections") or []:
        if sec.get("disabled"):
            continue
        platos = []
        for p in sec.get("products") or []:
            plato, aux = _producto(p, sec["name"])
            if not distingue_quitables:
                plato["_saas"]["fijos"] = set()
            platos.append(plato)
            for e in aux["extras"]:
                extras.setdefault((e["nombre"].lower(), sec["name"]), e)
            if aux["masas"]:
                if sec["name"] not in secciones_masa:
                    secciones_masa.append(sec["name"])
                for m in aux["masas"]:
                    if m.lower() not in [x.lower() for x in masas]:
                        masas.append(m)
        if platos:
            categorias.append({"categoria": sec["name"], "platos": platos})
            tipos_seccion[sec["name"]] = {str(t).upper() for t in sec.get("orderTypes") or []}

    zonas = [z for z in zonas or [] if z.get("active", True)]
    horario_semanal, horario = _a_horario(local.get("openingHours") or [])
    reparto = bool(local.get("deliveryEnabled")) and bool(zonas)
    tarifas = sorted({float(z.get("fee") or 0) for z in zonas})
    minutos = sorted({int(z["estimatedMinutes"]) for z in zonas if z.get("estimatedMinutes")})
    minimos = sorted({float(z.get("minOrder") or 0) for z in zonas})
    r: dict = {
        "nombre": local["name"],
        "telefono": local.get("phone") or "",
        "direccion": ", ".join(x for x in (local.get("address"), local.get("city")) if x),
        "horario": horario,
        "horario_semanal": horario_semanal,
        "servicio_domicilio": reparto,
        "servicio_recoger": bool(local.get("takeawayEnabled", True)),
        "minimo_domicilio": f"desde {_euros(minimos[0])}" if minimos and minimos[0] else "ninguno",
        "tiempo_entrega": (f"{minutos[0]} minutos" if len(minutos) == 1 else f"entre {minutos[0]} y {minutos[-1]} minutos")
        if minutos else "consultar con el local",
        "zona_horaria": "Europe/Madrid",
        # Sin concepto de mitad y mitad en el SaaS: no se ofrece
        "mitad_y_mitad": False,
        "formas_pago_domicilio": [_PAGO_CARTA[m] for m in local.get("acceptedPaymentMethods") or ["CASH", "CARD"]
                                  if m in _PAGO_CARTA] or ["efectivo", "tarjeta"],
    }
    if local.get("avgPreparationMinutes"):
        r["tiempo_recoger"] = f"{local['avgPreparationMinutes']} minutos"
    if tarifas:   # con varias zonas el recargo depende de la dirección: CartaSaaS.zona_entrega lo calcula
        r["recargo_domicilio"] = _euros(tarifas[0]) if len(tarifas) == 1 and tarifas[0] else (
            f"desde {_euros(tarifas[0])} según la zona" if tarifas[-1] else "")
    if r.get("minimo_domicilio") and minimos and minimos[0]:
        r["pedido_minimo_domicilio"] = r["minimo_domicilio"] + " según la zona" if len(minimos) > 1 else _euros(minimos[0])
    if masas:
        r["masas"] = {"opciones": masas, "categorias": secciones_masa}

    nombre = config.SAAS_AGENTE_NOMBRE
    datos = {
        "restaurante": r,
        "agente": {
            "nombre": nombre,
            "voz_edge_tts": config.SAAS_AGENTE_VOZ,
            "voz_gemini": "Aoede",
            "idioma": "es",
            "personalidad": config.SAAS_AGENTE_PERSONALIDAD or (
                f"Eres {nombre}, la asistente virtual de {local['name']}. Hablas por teléfono con clientes reales, así que sé "
                "cercana y amable. Eres un asistente virtual: si te lo preguntan, no digas que eres una persona. "
                "IMPORTANTE: No uses listas ni guiones. Si el cliente pide recomendaciones o ver la carta, menciona 2 o 3 "
                "opciones destacadas y pregúntale si quiere saber más. Mantén tus respuestas breves y directas, integrando "
                "los precios de forma natural en la charla. Una pregunta por turno. Y no inventes, usa las tools que tienes."),
        },
        "carta": categorias,
        "extras": list(extras.values()),
    }
    antelacion = local.get("reservationMinAdvanceMinutes")
    reservas = {   # sin reservationsEnabled (backend antiguo) el agente no reserva
        "activas": bool(local.get("reservationsEnabled")),
        "antelacion": int(antelacion if antelacion is not None else config.RESERVA_ANTELACION_MIN),
        "max_personas": local.get("reservationMaxPartySize"),
        "max_dias": local.get("reservationMaxDaysAhead"),
    }
    return datos, {"ciudad": local.get("city") or "", "zonas": zonas, "tipos_seccion": tipos_seccion,
                   "pagos": [m for m in local.get("acceptedPaymentMethods") or ["CASH", "CARD"] if m in _PAGO_CARTA],
                   "reservas": reservas}


# ── Carta en vivo + comandas ────────────────────────────────────────────────

def _telefono(valor: str | None) -> str:
    cifras = re.sub(r"\D", "", valor or "")
    if cifras.startswith("0034"):
        cifras = cifras[4:]
    elif cifras.startswith("34") and len(cifras) == 11:
        cifras = cifras[2:]
    return cifras


def _min(hhmm: str) -> int:
    h, m = hhmm.split(":")[:2]
    return int(h) * 60 + int(m)


def _tramos_horas(horas: list[str]) -> str:
    """['20:00', '20:15', '20:30', '22:00'] → 'de 20:00 a 20:30 y a las 22:00' (para decirlo por teléfono)."""
    tramos: list[list[str]] = []
    for h in horas:
        if tramos and _min(h) - _min(tramos[-1][-1]) <= 15:
            tramos[-1].append(h)
        else:
            tramos.append([h])
    partes = [f"de {t[0]} a {t[-1]}" if len(t) > 1 else f"a las {t[0]}" for t in tramos]
    return partes[0] if len(partes) == 1 else f"{', '.join(partes[:-1])} y {partes[-1]}"


def _horas_cercanas(horas: list[str], hhmm: str, n: int = 3) -> list[str]:
    """Las n horas libres más cercanas a la pedida, en orden."""
    return sorted(sorted(horas, key=lambda h: abs(_min(h) - _min(hhmm)))[:n], key=_min)


_TTL_ESPERA_S = 20   # la cola de cocina cambia despacio: no se pregunta en cada frase


def _aprox(minutos) -> int:
    """Redondeado a 5 minutos (nadie dice 'en 13 minutos')."""
    return max(5, 5 * round(float(minutos) / 5))


class CartaSaaS(Carta):
    recargo_por_zona = True
    permite_programar = True
    tiempo_en_vivo = True

    def __init__(self, cliente: ClienteSaaS):
        self._cliente = cliente
        self._lock = threading.Lock()
        self._huella = None
        self._proximo_refresco = 0.0
        self._aviso_caida = False
        self._espera_cache: tuple[float, dict] | None = None
        datos, self._saas = self._descargar()   # si falla aquí, no hay carta: que el arranque lo diga
        self._proximo_refresco = time.monotonic() + config.SAAS_REFRESCO_S
        super().__init__(datos)

    def _descargar(self, timeout: float | None = None) -> tuple[dict, dict]:
        cfg = self._cliente.config(timeout)
        menu, local, zonas = self._cliente.menu(timeout), cfg["pizzeria"], cfg.get("deliveryZones") or []
        self._huella = hashlib.sha1(json.dumps([menu, local, zonas], sort_keys=True).encode()).hexdigest()
        return a_datos_carta(menu, local, zonas)

    def refrescar(self, forzar: bool = False) -> bool:
        """Relee la carta y el estado del local (máx. cada SAAS_REFRESCO_S). Si el SaaS no contesta, se sigue con la última."""
        if not forzar and time.monotonic() < self._proximo_refresco:
            return False
        if not self._lock.acquire(blocking=forzar):
            return False
        try:
            antes = self._huella
            try:
                datos, saas = self._descargar(timeout=3.0)
            except ErrorSaaS as exc:
                if not self._aviso_caida:
                    print(f"[saas] Aviso: no se pudo actualizar la carta ({exc.mensaje}); sigo con la última.")
                self._aviso_caida = True
                self._proximo_refresco = time.monotonic() + max(config.SAAS_REFRESCO_S, 30.0)
                return False
            if self._aviso_caida:
                print("[saas] Conexión con el SaaS recuperada.")
            self._aviso_caida = False
            self._proximo_refresco = time.monotonic() + config.SAAS_REFRESCO_S
            self._reintentar_pendientes()
            if self._huella == antes:
                return False
            nueva = Carta(datos)
            self._saas = saas
            self.__dict__.update(nueva.__dict__)
            print("[saas] La carta o el estado del local han cambiado: carta actualizada.")
            return True
        finally:
            self._lock.release()

    # ── Tiempo estimado en vivo ──

    def _espera(self) -> dict | None:
        """Espera real de cocina (cola de pizzas y horno). None si el SaaS no contesta."""
        if self._espera_cache and time.monotonic() - self._espera_cache[0] < _TTL_ESPERA_S:
            return self._espera_cache[1]
        try:
            espera = self._cliente.wait_time(3.0)
        except ErrorSaaS:
            return None
        self._espera_cache = (time.monotonic(), espera)
        return espera

    def _t_recoger(self) -> str | None:
        w = self._espera()
        if w and w.get("readyMinutes") is not None:
            return f"unos {_aprox(w['readyMinutes'])} minutos (con la cola de cocina de ahora)"
        return super()._t_recoger()

    def _t_entrega(self) -> str:
        w = self._espera()
        if w and w.get("totalMinutes") is not None:
            zonas = " según la zona" if len(self._saas.get("zonas") or []) > 1 else ""
            return f"unos {_aprox(w['totalMinutes'])} minutos{zonas} (cocina y reparto, con la cola de ahora)"
        return super()._t_entrega()

    def tiempo_estimado(self, tipo: str | None = None) -> str:
        if self.esta_abierto() is False:
            return ("El local está cerrado ahora, así que no hay tiempo de espera. Los pedidos programados se preparan "
                    "para la hora que elija el cliente.")
        w = self._espera()
        if not w:
            return super().tiempo_estimado(tipo)
        partes = []
        if tipo in (None, "recoger") and self.recoger_activo and w.get("readyMinutes") is not None:
            partes.append(f"Para recoger en el local: unos {_aprox(w['readyMinutes'])} minutos.")
        if tipo in (None, "domicilio") and self.restaurante.get("servicio_domicilio") and w.get("totalMinutes") is not None:
            partes.append(f"A domicilio: unos {_aprox(w['totalMinutes'])} minutos"
                          + (" (depende de la zona)" if len(self._saas.get("zonas") or []) > 1 else "") + ".")
        if w.get("pendingPizzas"):
            partes.append(f"Ahora hay {w['pendingPizzas']} pizzas en cola.")
        return " ".join(partes + ["Es una estimación: di 'aproximadamente'."]) if partes else super().tiempo_estimado(tipo)

    # ── Pedidos programados ──

    def _siguiente_apertura(self, desde: datetime) -> datetime | None:
        """Primera hora de apertura del local después de `desde` (según el horario del SaaS)."""
        if self._horario is None:
            return None
        for d in range(8):
            dia = desde.date() + timedelta(days=d)
            for abre, _ in sorted(self._horario[dia.weekday()]):
                cuando = datetime.combine(dia, abre, tzinfo=desde.tzinfo)
                if cuando > desde:
                    return cuando
        return None

    def validar_programado(self, pedido: dict, cuando: datetime) -> dict:
        """Pregunta al SaaS (presupuesto) si ese pedido se puede dejar para esa hora."""
        cuerpo, problemas = self.construir_pedido({
            **pedido, "programado": cuando.replace(tzinfo=None).isoformat(timespec="seconds"),
            "nombre_cliente": pedido.get("nombre_cliente") or "Cliente", "telefono": pedido.get("telefono") or "600000000"})
        if problemas:
            return {"ok": False, "aviso": "; ".join(problemas)}
        try:
            self._cliente.presupuesto(cuerpo)
        except ErrorSaaS as exc:
            if exc.kind != "rechazado":
                return {"ok": True, "aviso": None}   # sin conexión: lo volverá a comprobar al confirmar
            return {"ok": False, "aviso": self._texto_programado(exc, cuando)}
        return {"ok": True, "aviso": None}

    def _texto_programado(self, exc: ErrorSaaS, cuando: datetime) -> str:
        if exc.codigo == "SCHEDULE_OUT_OF_HOURS":
            texto = "El local está cerrado a esa hora."
            siguiente = self._siguiente_apertura(cuando)
            if siguiente:
                texto += f" Abre {texto_cuando(siguiente, self._ahora())}: propónselo al cliente."
            return texto
        if exc.codigo == "SCHEDULE_TOO_SOON":
            return f"{exc.mensaje}. Díselo al cliente y propón esa hora u otra posterior."
        if exc.codigo == "SCHEDULE_TOO_FAR":
            return "Solo se pueden programar pedidos con hasta 7 días de antelación."
        return self._texto_rechazo(exc)

    def _aviso_tiempo(self, pedido: dict, r: dict) -> str | None:
        """Frase para que el agente le diga al cliente cuándo estará su pedido (la hora que da el SaaS)."""
        ahora = self._ahora()
        if pedido.get("programado"):
            cuando = datetime.fromisoformat(pedido["programado"]).replace(tzinfo=ahora.tzinfo)
            return f"Queda programado para {texto_cuando(cuando, ahora)}. Díselo al cliente."
        domicilio = pedido.get("tipo_pedido") == "domicilio"
        listo = r.get("estimatedDeliveryAt") if domicilio else None
        listo = listo or r.get("estimatedReadyAt")
        try:
            t = datetime.fromisoformat(listo).replace(tzinfo=ahora.tzinfo)
        except (TypeError, ValueError):
            return None
        minutos = _aprox(max(0.0, (t - ahora).total_seconds() / 60))
        hora = (ahora + timedelta(minutes=minutos)).strftime("%H:%M")
        frase = "Se lo llevaremos" if domicilio else "Podrá recogerlo"
        return f"{frase} en unos {minutos} minutos, hacia las {hora}. Díselo al cliente (aproximadamente)."

    # ── Reparto ──

    def zona_entrega(self, direccion: str, codigo_postal: str = "") -> dict:
        zonas = self._saas.get("zonas") or []
        try:
            r = self._cliente.comprobar_entrega(direccion, self._saas.get("ciudad") or "", codigo_postal)
        except ErrorSaaS as exc:
            if exc.kind == "rechazado":   # p. ej. falta el código postal
                return {"ok": False, "aviso": f"No puedo comprobar la dirección: {exc.mensaje}. Pregunta al cliente lo que falte."}
            if len(zonas) == 1:           # sin respuesta pero solo hay una zona: sirve ésa
                return self._condiciones(zonas[0])
            return {"ok": False, "aviso": "Ahora mismo no puedo comprobar si repartimos a esa dirección. Ofrece que lo recoja "
                                          "en el local o que vuelva a llamar en un rato."}
        if not r.get("deliverable"):
            if not codigo_postal:   # una zona definida solo por códigos postales no cubre calle+ciudad sin CP
                return {"ok": False, "aviso": "No he podido ubicar esa dirección en una zona de reparto. Pídele al cliente el "
                                              "código postal y vuelve a llamar con codigo_postal."}
            return {"ok": False, "aviso": (r.get("message") or "Esa dirección está fuera de la zona de reparto.")
                    + " Díselo al cliente y ofrécele recogerlo en el local."}
        zona = r.get("zone") or {}
        zona = next((z for z in zonas if z.get("id") == zona.get("id")), None) or zona or (zonas[0] if len(zonas) == 1 else {})
        return self._condiciones(zona)

    @staticmethod
    def _condiciones(z: dict) -> dict:
        gratis = z.get("freeDeliveryFrom")
        return {"ok": True, "aviso": None, "recargo": float(z.get("fee") or 0), "minimo": float(z.get("minOrder") or 0),
                "gratis_desde": float(gratis) if gratis else None}

    def validar_tipo(self, items: list[dict], tipo: str) -> list[str]:
        problemas = []
        for it in items:
            seccion = self._categoria_de.get(it["nombre"].lower(), "")
            permitidos = self._saas["tipos_seccion"].get(seccion) or set()
            if permitidos and _TIPO_API[tipo] not in permitidos:
                problemas.append(f"{it['nombre']} ({seccion}) no se puede pedir "
                                 f"{'a domicilio' if tipo == 'domicilio' else 'para recoger'}")
        return problemas

    # ── Comanda ──

    def resolver_item(self, item: dict) -> tuple[dict | None, str | None]:
        """Como en la carta, pero los extras y los "sin" se comprueban contra ESTE producto, no contra su sección."""
        resuelto, error = super().resolver_item(item)
        if error:
            return resuelto, error
        plato = self._indice[resuelto["nombre"].lower()]
        meta = plato["_saas"]
        for e in resuelto["extras"]:
            clave = _sin_acentos(e["nombre"])
            if clave not in meta["opciones"]:
                propios = ", ".join(f"{n} ({meta['precio_opciones'][_sin_acentos(n)]})" for n in plato["_extras"])
                return None, (f"A {plato['nombre']} no se le puede añadir {e['nombre']} (o ahora no queda). "
                              + (f"Extras de {plato['nombre']}: {propios}." if propios
                                 else f"{plato['nombre']} no admite extras."))
            e["precio"] = meta["precio_opciones"][clave]
        for s in resuelto["sin"]:
            if _de_la_receta(meta, s) in meta["fijos"]:
                quitables = [i for i in plato["ingredientes"] if _sin_acentos(i) not in meta["fijos"]]
                return None, (f"{plato['nombre']} no se puede pedir sin {s}: el local no lo quita. "
                              + (f"Se le puede quitar: {', '.join(quitables)}." if quitables
                                 else "No se le puede quitar ningún ingrediente."))
        return resuelto, None

    def construir_pedido(self, pedido: dict) -> tuple[dict, list[str]]:
        """Pedido confirmado por el agente → (cuerpo para POST /orders, problemas que impiden crearlo)."""
        problemas, lineas, revisar = [], [], []
        for it in pedido.get("items") or []:
            plato = self._indice.get(it["nombre"].lower())
            if not plato:
                problemas.append(f"{it['nombre']} ya no está disponible")
                continue
            meta = plato["_saas"]
            if meta["obligatorios"]:
                problemas.append(f"{it['nombre']} necesita elegir {', '.join(meta['obligatorios'])} y por teléfono no puedo "
                                 "tomarlo: ofrece quitarlo del pedido o pasar con una persona")
                continue
            opciones = []
            masa = _sin_acentos(it.get("masa") or "")
            if meta["masas"]:
                id_masa = meta["masas"].get(masa) if masa else meta["masa_defecto"]
                if id_masa is None:
                    problemas.append(f"la masa {it.get('masa')} no está disponible en {it['nombre']}")
                else:
                    opciones.append(id_masa)
            for e in it.get("extras") or []:
                id_extra = meta["opciones"].get(_sin_acentos(e["nombre"]))
                if id_extra is None:
                    problemas.append(f"el extra {e['nombre']} no está disponible en {it['nombre']}")
                else:
                    opciones.append(id_extra)
            quitados, notas = [], []
            for s in it.get("sin") or []:
                antes = len(quitados)
                mejor = _de_la_receta(meta, s)
                if mejor in meta["fijos"]:   # la carta ha cambiado desde que se añadió
                    problemas.append(f"{it['nombre']} ya no se puede pedir sin {s}")
                    continue
                if mejor and meta["ingredientes"][mejor] is not None:
                    quitados.append(meta["ingredientes"][mejor])
                if len(quitados) == antes:   # no está en la receta: que cocina lo lea en las notas y una persona lo revise
                    notas.append(f"sin {s}")
                    revisar.append(f"Ingrediente a quitar sin identificar: {s} ({it['nombre']})")
            linea = {"productId": meta["productId"], "quantity": int(it.get("cantidad") or 1)}
            if meta["sizes"]:
                id_tamano = meta["sizes"].get(_sin_acentos(it.get("talla") or ""))
                if id_tamano is None:
                    problemas.append(f"el tamaño {it.get('talla')} de {it['nombre']} no está disponible")
                    continue
                linea["sizeId"] = id_tamano
            if opciones:
                linea["modifierOptionIds"] = opciones
            if quitados:
                linea["removedIngredientIds"] = quitados
            if notas:
                linea["notes"] = "; ".join(notas)
            lineas.append(linea)
        if not lineas and not problemas:
            problemas.append("el pedido no tiene platos")

        tipo = pedido.get("tipo_pedido")
        motivos = list(revisar)
        notas = []
        if pedido.get("notas"):
            notas.append(pedido["notas"])
            if _RE_ALERGIA.search(_sin_acentos(pedido["notas"])):
                motivos.append("Alérgeno o intolerancia mencionados")
        if tipo == "recoger":
            notas.append("Pago al recoger en el local")
        programado = pedido.get("programado")
        pagos = self._saas.get("pagos") or ["CASH", "CARD"]
        pago = _PAGO_API.get(pedido.get("forma_pago") or "") or ("CASH" if "CASH" in pagos else pagos[0])
        cuerpo: dict = {
            "type": _TIPO_API.get(tipo),
            "customer": {"name": pedido.get("nombre_cliente") or "", "phone": _telefono(pedido.get("telefono"))},
            "items": lineas,
            "paymentMethod": pago,
        }
        if programado:
            cuerpo["scheduledFor"] = programado   # LocalDateTime sin zona, en hora local del local
        if notas:
            cuerpo["notes"] = " | ".join(notas)[:500]
        if pedido.get("paga_con") and pago == "CASH":
            cuerpo["cashTendered"] = pedido["paga_con"]
        if motivos:
            cuerpo["needsReview"], cuerpo["reviewReasons"] = True, motivos[:10]
        if tipo == "domicilio":
            direccion = {"line1": pedido.get("direccion") or "", "city": self._saas.get("ciudad") or ""}
            if pedido.get("codigo_postal"):
                direccion["postalCode"] = pedido["codigo_postal"]
            cuerpo["address"] = direccion
        return cuerpo, problemas

    def _texto_rechazo(self, exc: ErrorSaaS) -> str:
        if exc.codigo == "CLOSED":
            return "el local está cerrado ahora mismo: díselo al cliente y no insistas"
        if exc.codigo and exc.codigo.startswith("SCHEDULE_"):
            return self._texto_programado(exc, self._ahora())
        if exc.codigo in ("SECTION_DISABLED", "SECTION_NOT_AVAILABLE_FOR_TYPE"):
            return f"{exc.mensaje}. Díselo al cliente y ofrécele quitarlo del pedido o cambiar de tipo de pedido"
        if exc.codigo in ("OPTION_NOT_AVAILABLE", "INGREDIENT_NOT_REMOVABLE", "INGREDIENT_NOT_IN_RECIPE"):
            self.refrescar(forzar=True)   # la carta ha cambiado: que lo siguiente se valide con la nueva
            return (f"{exc.mensaje}. Díselo al cliente, ofrécele pedirlo sin ese cambio (quita el plato y vuelve a "
                    "añadirlo) o quitarlo del pedido")
        return f"{exc.mensaje}. Explícaselo al cliente y busca una solución con él"

    def enviar_pedido(self, pedido: dict) -> dict | None:
        """Crea la comanda en el SaaS. {"error": texto} si no se pudo y el cliente tiene que decidir algo;
        si no, {"estado": enviado | pendiente, "codigo": ...}. "pendiente" = sin conexión o sin respuesta: queda guardada
        y se reenvía con la MISMA Idempotency-Key (el SaaS no crea otra aunque la primera sí hubiera llegado)."""
        self.refrescar(forzar=True)   # lo último: producto agotado o sección cerrada hace un momento
        cuerpo, problemas = self.construir_pedido(pedido)
        if problemas:
            return {"error": "; ".join(problemas)}
        clave = str(uuid.uuid4())
        try:   # el total que oyó el cliente tiene que ser el que cobrará el SaaS (precios, recargo, descuentos)
            total = self._cliente.presupuesto(cuerpo).get("total")
            if total is not None and abs(float(total) - float(pedido["total"])) > 0.011:
                return {"error": f"el total real es {_euros(float(total))} y no {_euros(float(pedido['total']))}. Díselo al cliente "
                                 "y vuelve a llamar a ver_pedido para que acepte el total correcto"}
        except ErrorSaaS as exc:
            if exc.kind == "rechazado":
                return {"error": self._texto_rechazo(exc)}
        for intento in (1, 2):   # un timeout se reintenta una vez: con la misma clave no puede duplicar
            try:
                r = self._cliente.crear_pedido(cuerpo, clave)
            except ErrorSaaS as exc:
                if exc.kind == "rechazado":
                    return {"error": self._texto_rechazo(exc)}
                if exc.kind == "dudoso" and intento == 1:
                    continue
                ruta = self._guardar("pendiente", clave, cuerpo, exc.mensaje)
                print(f"[saas] ATENCIÓN: pedido NO entregado al SaaS ({exc.mensaje}). Guardado en {ruta}; se reenviará solo.")
                return {"estado": "pendiente"}
            print(f"[saas] Comanda creada en el SaaS: {r.get('orderNumber') or r.get('code')}")
            return {"estado": "enviado", "codigo": r.get("code"), "numero": r.get("orderNumber"),
                    "aviso_tiempo": self._aviso_tiempo(pedido, r)}

    # ── Pedidos que no llegaron ──

    # ── Reservas de mesa ───────────────────────────────────────────────────

    @property
    def permite_reservar(self) -> bool:
        return bool((self._saas.get("reservas") or {}).get("activas"))

    @property
    def antelacion_reserva(self) -> int:
        return int((self._saas.get("reservas") or {}).get("antelacion", config.RESERVA_ANTELACION_MIN))

    def consultar_mesa(self, fecha: date, personas: int, hora: dtime | None = None) -> tuple[bool, str]:
        """(hay mesa a esa hora, texto para el modelo). Sin hora: las horas libres del día. El SaaS cuenta las mesas
        ocupadas ahora y las reservas que se solapan; la antelación mínima la configura el dueño."""
        r = self._saas.get("reservas") or {}
        if not r.get("activas"):
            return False, "Este local no admite reservas de mesa ahora mismo. Díselo al cliente."
        if r.get("max_personas") and personas > r["max_personas"]:
            return False, (f"Se puede reservar como mucho para {r['max_personas']} personas. Para {personas} ofrécele pasar con "
                           "una persona del local o que llame en horario de apertura.")
        ahora = self._ahora()
        cuando = datetime.combine(fecha, hora, tzinfo=ahora.tzinfo) if hora else None
        minimo = ahora + timedelta(minutes=self.antelacion_reserva)
        try:
            disp = self._cliente.disponibilidad_mesa(fecha.isoformat(), personas, hora.strftime("%H:%M") if hora else None)
        except ErrorSaaS as exc:
            if exc.kind == "rechazado":
                return False, f"No se puede reservar así: {exc.mensaje}. Díselo al cliente."
            return False, ("Ahora mismo no puedo consultar las mesas (sin conexión con el sistema). Díselo al cliente y "
                           "ofrécele pasar con una persona o llamar un poco más tarde. NO le digas que hay mesa.")
        libres = [s["time"] for s in disp.get("slots") or [] if s.get("available")]
        el_dia = texto_cuando(datetime.combine(fecha, dtime(0, 0), tzinfo=ahora.tzinfo), ahora).rsplit(" a las", 1)[0]
        if cuando is None:
            if not libres:
                return False, (f"No queda mesa para {personas} personas {el_dia}. {disp.get('message') or ''} "
                               "Ofrécele otro día.").replace("  ", " ")
            return False, (f"Horas con mesa libre para {personas} personas {el_dia}: {_tramos_horas(libres)}. "
                           "Pregúntale a qué hora la quiere y llama otra vez a consultar_mesa con esa hora.")
        hhmm = hora.strftime("%H:%M")
        libre = disp["requestedAvailable"] if isinstance(disp.get("requestedAvailable"), bool) else hhmm in libres
        motivo = (disp.get("requestedMessage") or disp.get("message")
                  or "a esa hora todas las mesas para ese número de personas están ocupadas o reservadas")
        if cuando < minimo:
            libre = False
            motivo = (f"hay que reservar con al menos {self.antelacion_reserva} minutos de antelación "
                      f"(lo más pronto, a partir de las {minimo.strftime('%H:%M')})")
        if libre:
            return True, (f"HAY MESA para {personas} personas {texto_cuando(cuando, ahora)}. Si no sabes su nombre, pídeselo. Dile el día, "
                          "la hora y las personas y pregúntale si te confirma la reserva. Solo cuando diga que sí, llama a "
                          "reservar_mesa con estos mismos datos.")
        alternativas = [a if isinstance(a, str) else a.get("time") for a in disp.get("alternatives") or []]
        alternativas = [a for a in alternativas if a] or _horas_cercanas(libres, hhmm)
        return False, (f"No hay mesa para {personas} personas {texto_cuando(cuando, ahora)}: {motivo}. "
                       + (f"Horas libres más cercanas ese día: {', '.join(alternativas)}. Ofrécele esas."
                          if alternativas else "Ese día no queda ninguna hora libre: ofrécele otro día."))

    def reservar_mesa(self, nombre: str, telefono: str, cuando: datetime, personas: int, notas: str,
                      clave: str) -> tuple[dict | None, str]:
        """(reserva, texto para el modelo). Con la misma clave el SaaS no crea otra (reintentar es seguro)."""
        cuerpo = {"customerName": nombre, "customerPhone": _telefono(telefono),
                  "reservedAt": cuando.replace(tzinfo=None).isoformat(timespec="seconds"), "partySize": personas}
        if notas:
            cuerpo["notes"] = notas[:500]
        for intento in range(2):
            try:
                r = self._cliente.crear_reserva(cuerpo, clave)
                break
            except ErrorSaaS as exc:
                if exc.kind == "dudoso" and intento == 0:
                    continue
                if exc.kind == "rechazado":
                    return None, (f"NO se ha reservado: {exc.mensaje}. Díselo al cliente y, si quiere, busca otra hora con "
                                  "consultar_mesa.")
                return None, ("NO se ha podido guardar la reserva (sin conexión con el sistema). No le digas que está reservada: "
                              "ofrécele pasar con una persona o llamar un poco más tarde.")
        ahora = self._ahora()
        reserva = {"codigo": r.get("code"), "mesa": r.get("tableName"), "estado": r.get("status"), "nombre": nombre,
                   "personas": personas, "cuando": cuando.replace(tzinfo=None).isoformat(timespec="minutes")}
        texto = f"Reserva guardada: {texto_cuando(cuando, ahora)}, {personas} personas, a nombre de {nombre}."
        if reserva["estado"] == "PENDING":
            texto += " Queda pendiente de que el local la confirme: díselo (si hubiera algún problema le llamarán)."
        else:
            texto += " Está confirmada."
        if reserva["codigo"]:
            texto += f" Código de reserva: {reserva['codigo']} (dáselo solo si lo pide, letra a letra)."
        return reserva, texto

    def reservas_de(self, telefono: str) -> tuple[list[dict], str]:
        """(reservas futuras de ese teléfono en este local, texto para el modelo)."""
        try:
            lista = self._cliente.reservas_de(_telefono(telefono))
        except ErrorSaaS:
            return [], ("Ahora mismo no puedo consultar las reservas (sin conexión con el sistema). Ofrécele pasar con una "
                        "persona o llamar más tarde.")
        lista = [x for x in lista if x.get("status") in ("PENDING", "CONFIRMED")]
        if not lista:
            return [], "No hay ninguna reserva a nombre de este teléfono. Pregúntale si la hizo con otro número."
        ahora = self._ahora()
        lineas = [f"- código {x.get('code')}: {texto_cuando(datetime.fromisoformat(x['reservedAt']), ahora.replace(tzinfo=None))}, "
                  f"{x.get('partySize')} personas, a nombre de {x.get('customerName')}"
                  + (" (pendiente de confirmar)" if x.get("status") == "PENDING" else "") for x in lista]
        return lista, "Reservas de este teléfono:\n" + "\n".join(lineas)

    def cancelar_reserva(self, codigo: str) -> tuple[bool, str]:
        try:
            self._cliente.cancelar_reserva(codigo)
        except ErrorSaaS as exc:
            if exc.kind == "rechazado":
                return False, f"No se ha podido anular: {exc.mensaje}. Díselo al cliente."
            return False, ("No se ha podido anular (sin conexión con el sistema). No le digas que está anulada: ofrécele "
                           "pasar con una persona o llamar más tarde.")
        return True, "Reserva anulada. Díselo al cliente."

    def cambiar_reserva(self, codigo: str, cuando: datetime | None, personas: int | None) -> tuple[dict | None, str]:
        cambios = {}
        if cuando:
            cambios["reservedAt"] = cuando.replace(tzinfo=None).isoformat(timespec="seconds")
        if personas:
            cambios["partySize"] = personas
        try:
            r = self._cliente.cambiar_reserva(codigo, cambios)
        except ErrorSaaS as exc:
            if exc.kind == "rechazado":
                return None, (f"NO se ha cambiado: {exc.mensaje}. Su reserva sigue como estaba. Díselo y, si quiere, busca "
                              "otra hora con consultar_mesa.")
            return None, ("No se ha podido cambiar (sin conexión con el sistema). Su reserva sigue como estaba: ofrécele pasar "
                          "con una persona o llamar más tarde.")
        ahora = self._ahora()
        nueva = datetime.fromisoformat(r.get("reservedAt") or cambios.get("reservedAt"))
        texto = (f"Reserva cambiada: {texto_cuando(nueva, ahora.replace(tzinfo=None))}, {r.get('partySize') or personas} personas.")
        if r.get("status") == "PENDING":
            texto += " Queda pendiente de que el local la confirme: díselo."
        return {"codigo": codigo, "cuando": nueva.isoformat(timespec="minutes"), "personas": r.get("partySize"),
                "estado": r.get("status")}, texto

    def _dir(self, estado: str) -> str:
        base = config.SAAS_PEDIDOS_DIR
        if not os.path.isabs(base):
            base = os.path.join(os.path.dirname(os.path.abspath(__file__)), base)
        return os.path.join(base, estado + "s")

    def _guardar(self, estado: str, clave: str, cuerpo: dict, motivo: str) -> str:
        carpeta = self._dir(estado)
        os.makedirs(carpeta, exist_ok=True)
        ruta = os.path.join(carpeta, f"{clave}.json")
        with open(ruta, "w", encoding="utf-8") as f:
            json.dump({"clave": clave, "creado": time.strftime("%Y-%m-%d %H:%M:%S"), "motivo": motivo, "cuerpo": cuerpo},
                      f, ensure_ascii=False, indent=1)
        return ruta

    def _reintentar_pendientes(self):
        """Pedidos que no llegaron: se reenvían (con su misma clave) cuando el SaaS vuelve a contestar."""
        carpeta = self._dir("pendiente")
        if not os.path.isdir(carpeta):
            return
        for nombre in sorted(os.listdir(carpeta)):
            ruta = os.path.join(carpeta, nombre)
            try:
                with open(ruta, encoding="utf-8") as f:
                    p = json.load(f)
                self._cliente.crear_pedido(p["cuerpo"], p["clave"])
            except ErrorSaaS as exc:
                if exc.kind != "rechazado":
                    return   # sigue sin ir: otro rato
                self._guardar("revisar", p["clave"], p["cuerpo"], exc.mensaje)
                os.remove(ruta)
                print(f"[saas] ATENCIÓN: el pedido pendiente {nombre} fue rechazado al reenviarlo ({exc.mensaje}): "
                      f"revísalo a mano en {self._dir('revisar')}.")
            except (OSError, ValueError, KeyError):
                continue
            else:
                os.remove(ruta)
                print(f"[saas] Pedido pendiente {nombre} reenviado al SaaS.")


def cargar_carta_saas() -> CartaSaaS:
    if not config.SAAS_URL:
        raise ValueError("Con --local falta la dirección del SaaS: SAAS_URL en el .env o --saas-url.")
    if not config.SAAS_API_KEY:
        raise ValueError("Con --local falta la API key del local: SAAS_API_KEY (o SAAS_API_KEY_<NOMBRE>) en el .env. "
                         "El dueño la genera en el SaaS (POST /api/owner/api-key).")
    cliente = ClienteSaaS(config.SAAS_URL, config.SAAS_API_KEY, config.SAAS_TIMEOUT_S)
    try:
        carta = CartaSaaS(cliente)
    except ErrorSaaS as exc:
        raise SystemExit(f"No se pudo cargar el local de {config.SAAS_URL}: {exc.mensaje}")
    import carta as modulo_carta   # como carta.cargar_carta: queda disponible en carta.carta
    modulo_carta.carta = carta
    return carta
