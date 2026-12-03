import json
import re
import unicodedata
from datetime import datetime, time, timedelta
from difflib import SequenceMatcher
from zoneinfo import ZoneInfo

carta: "Carta | None" = None

_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]

# "sin carne" / "sin pescado": grupos de ingredientes (la carta los escribe de muchas formas)
_GRUPOS_INGREDIENTES = {
    "carne": ["ternera", "buey", "pollo", "bacon", "jamon", "york", "salchicha", "frankfurt", "peperoni",
              "pepperoni", "lomo", "kebab", "carne", "cerdo", "chorizo"],
    "pescado": ["atun", "anchoa", "gamba", "marisco", "salmon", "bacalao", "calamar"],
    "queso": ["queso", "mozzarella", "parmesano", "pecorino", "cheddar", "roquefort", "camembert", "philadelphia"],
    "picante": ["picante", "guindilla"],
}


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto.lower()) if unicodedata.category(c) != "Mn")


def _a_hora(texto: str) -> time:
    h, m = texto.strip().split(":")
    return time(int(h), int(m))


class Carta:
    # El recargo y el mínimo de domicilio dependen de la zona de la dirección (lo activa CartaSaaS)
    recargo_por_zona = False
    permite_programar = False   # pedidos para una hora concreta (también con el local cerrado ahora)
    tiempo_en_vivo = False      # tool tiempo_estimado con la cola real de cocina
    permite_reservar = False    # reservas de mesa (CartaSaaS: consultar_mesa, reservar_mesa, reservas_de, cancelar_reserva)
    antelacion_reserva = 0      # minutos mínimos de antelación de una reserva

    def __init__(self, origen: "str | dict"):
        """`origen`: ruta de un JSON de carta o el dict ya cargado (carta que viene del SaaS)."""
        if isinstance(origen, dict):
            datos = origen
        else:
            with open(origen, encoding="utf-8") as f:
                datos = json.load(f)
        self._cargar(datos)

    # ── Puntos de extensión (CartaSaaS los sobrescribe; con una carta JSON no hacen nada) ──

    def refrescar(self, forzar: bool = False) -> bool:
        """Vuelve a leer la carta de su fuente si ha cambiado. True si cambió."""
        return False

    def zona_entrega(self, direccion: str, codigo_postal: str = "") -> dict:
        """Condiciones de entrega a una dirección: {ok, aviso, recargo, minimo, gratis_desde}."""
        return {"ok": True, "aviso": None, "recargo": self.recargo_domicilio, "minimo": 0.0, "gratis_desde": None}

    def validar_tipo(self, items: list[dict], tipo: str) -> list[str]:
        """Problemas de pedir estos platos para 'recoger' o 'domicilio' (secciones que solo valen para un tipo)."""
        return []

    def tiempo_estimado(self, tipo: str | None = None) -> str:
        """Texto con lo que tarda ahora un pedido ('recoger' | 'domicilio' | None = los dos)."""
        r = self.restaurante
        partes = []
        if tipo in (None, "recoger") and r.get("tiempo_recoger"):
            partes.append(f"Para recoger en el local: {r['tiempo_recoger']}.")
        if tipo in (None, "domicilio") and r.get("servicio_domicilio"):
            partes.append(f"A domicilio: {r['tiempo_entrega']}.")
        return " ".join(partes) or "No hay un tiempo definido: no des ninguna cifra."

    def validar_programado(self, pedido: dict, cuando: datetime) -> dict:
        """¿Se puede dejar este pedido para esa hora? {ok, aviso}. Solo si permite_programar."""
        return {"ok": False, "aviso": "Este local no admite pedidos programados."}

    def _t_recoger(self) -> str | None:
        return self.restaurante.get("tiempo_recoger")

    def _t_entrega(self) -> str:
        return self.restaurante["tiempo_entrega"]

    def enviar_pedido(self, pedido: dict) -> dict | None:
        """Entrega el pedido confirmado a un sistema externo. None = no hay (se queda en el PDF y el email)."""
        return None

    def _cargar(self, datos: dict):
        self._validar(datos)
        self.restaurante: dict = datos["restaurante"]
        self.agente: dict = datos["agente"]
        self._categorias: list[dict] = datos["carta"]
        # Extras opcionales: [{"nombre", "precio" (str o {talla: str}), "categorias": [..] (opcional)}]
        self._extras: list[dict] = datos.get("extras") or []

        # Índice: nombre_lower → plato
        self._indice: dict[str, dict] = {}
        self._categoria_de: dict[str, str] = {}  # nombre_lower → categoría
        for cat in self._categorias:
            for plato in cat["platos"]:
                if plato.get("disponible", True):
                    self._indice[plato["nombre"].lower()] = plato
                    self._categoria_de[plato["nombre"].lower()] = cat["categoria"]

        # Búsqueda en todas las secciones: el cliente dice "una Detroit" por la "Hamburguesa Detroit".
        # Palabra de sección (singular) → categorías: "hamburguesa" → {Hamburguesas de Pollo, Hamburguesas de Ternera}
        self._secciones_de_palabra: dict[str, set[str]] = {}
        palabras_cat: dict[str, set[str]] = {}
        for cat in self._categorias:
            palabras = [_singular(p) for p in _palabras(cat["categoria"]) if p not in _PALABRAS_VACIAS_NOMBRE]
            palabras_cat[cat["categoria"]] = set(palabras)
            if palabras:
                cabeza = palabras[0]
                for clave in {cabeza} | {s for s, c in _SINONIMOS_SECCION.items() if c == cabeza}:
                    self._secciones_de_palabra.setdefault(clave, set()).add(cat["categoria"])
        # Nombre sin el prefijo de su sección ("hamburguesa detroit" → "detroit") → platos con ese nombre corto
        self._por_completo = {" ".join(_palabras(n)) for n in self._indice}
        self._nombre_corto: dict[str, str] = {}  # nombre_lower → nombre corto normalizado
        self._por_corto: dict[str, list[dict]] = {}
        for nombre_lower, plato in self._indice.items():
            prefijo = palabras_cat[self._categoria_de[nombre_lower]] | set(self._secciones_de_palabra)
            palabras = _palabras(plato["nombre"])
            while palabras and (palabras[0] in _PALABRAS_VACIAS_NOMBRE or _singular(palabras[0]) in prefijo
                                or _SINONIMOS_SECCION.get(_singular(palabras[0])) in prefijo):
                palabras.pop(0)
            corto = " ".join(palabras)
            if len(corto) >= 3 and corto != " ".join(_palabras(plato["nombre"])):
                self._nombre_corto[nombre_lower] = corto
                self._por_corto.setdefault(corto, []).append(plato)

        # Campos opcionales y estructurados (si faltan, el agente no afirma nada que no sepa)
        r = self.restaurante
        try:
            self.recargo_domicilio: float = _precio_a_float(r["recargo_domicilio"]) if r.get("recargo_domicilio") else 0.0
        except ValueError:
            # Texto no numérico (p. ej. "consultar con el local"): sin recargo calculable
            self.recargo_domicilio = 0.0
        # Formas de pago aceptadas a domicilio (el agente las pregunta); mitad y mitad solo si la carta lo permite
        self.formas_pago_domicilio: list[str] = [f.lower() for f in r.get("formas_pago_domicilio", ["efectivo", "tarjeta"])]
        self.mitad_y_mitad: bool = bool(r.get("mitad_y_mitad", False))
        self.recoger_activo: bool = bool(r.get("servicio_recoger", True))
        # Tipos de masa: {"opciones": ["normal", "fina"], "categorias": ["Pizzas"]}. La primera es la de por defecto
        # (si el cliente no dice nada). Sin "categorias", vale para todos los platos con varios tamaños.
        masas = r.get("masas") or {}
        self.masas: list[str] = [str(m).strip().lower() for m in masas.get("opciones") or [] if str(m).strip()]
        self._categorias_masa: set[str] = {_sin_acentos(c) for c in masas.get("categorias") or []}
        self._zona = ZoneInfo(r.get("zona_horaria", "Europe/Madrid"))
        # {0..6: [(abre, cierra), ...]}; None = carta sin horario estructurado
        self._horario: dict[int, list[tuple[time, time]]] | None = None
        if r.get("horario_semanal"):
            self._horario = {i: [] for i in range(7)}
            for dia, tramos in r["horario_semanal"].items():
                i = next(n for n, d in enumerate(_DIAS) if _sin_acentos(d) == _sin_acentos(dia))
                for tramo in tramos:
                    abre, cierra = tramo.split("-")
                    self._horario[i].append((_a_hora(abre), _a_hora(cierra)))

    def _validar(self, datos: dict):
        for campo in ("restaurante", "agente", "carta"):
            if campo not in datos:
                raise ValueError(f"El JSON de carta no contiene el campo obligatorio: '{campo}'")
        for campo in ("nombre", "telefono", "direccion", "horario", "servicio_domicilio", "minimo_domicilio", "tiempo_entrega"):
            if campo not in datos["restaurante"]:
                raise ValueError(f"Falta campo obligatorio en 'restaurante': '{campo}'")
        for campo in ("nombre", "voz_edge_tts", "voz_gemini", "idioma", "personalidad"):
            if campo not in datos["agente"]:
                raise ValueError(f"Falta campo obligatorio en 'agente': '{campo}'")

    def como_texto_compacto(self) -> str:
        partes = []
        for cat in self._categorias:
            nombre_cat = cat["categoria"].upper()
            platos_txt = []
            for p in cat["platos"]:
                if not p.get("disponible", True):
                    continue
                precios_str = ",".join(f"{k}:{v}" for k, v in p["precios"].items())
                ing_str = ",".join(p["ingredientes"]) if p["ingredientes"] else ""
                txt = f"{p['nombre']} ({precios_str})"
                if ing_str:
                    txt += f" [{ing_str}]"
                platos_txt.append(txt)
            if platos_txt:
                partes.append(f"{nombre_cat}: " + "; ".join(platos_txt))
        return "\n".join(partes)

    def como_indice_nombres(self) -> str:
        """Solo nombres por categoría, sin precios ni ingredientes.
        Permite al modelo saber qué existe sin memorizar datos que deben venir de tools."""
        partes = []
        for cat in self._categorias:
            nombres = [p["nombre"] for p in cat["platos"] if p.get("disponible", True)]
            if nombres:
                partes.append(f"{cat['categoria']}: {', '.join(nombres)}")
        return "\n".join(partes)

    # ── Tools ──────────────────────────────────────────────────────────────

    def listar_categorias(self) -> str:
        lineas = []
        for cat in self._categorias:
            nombres = [p["nombre"] for p in cat["platos"] if p.get("disponible", True)]
            lineas.append(f"{cat['categoria']}: {', '.join(nombres)}")
        return "\n".join(lineas)

    def consultar_categoria(self, categoria: str, con_ingredientes: bool = True) -> str:
        mejor_cat = None
        mejor_ratio = 0.0
        for cat in self._categorias:
            ratio = SequenceMatcher(None, categoria.lower(), cat["categoria"].lower()).ratio()
            if ratio > mejor_ratio:
                mejor_ratio = ratio
                mejor_cat = cat

        if not mejor_cat or mejor_ratio < 0.4:
            return (
                f"No encontré la categoría '{categoria}'. "
                f"Categorías disponibles: {', '.join(c['categoria'] for c in self._categorias)}"
            )

        lineas = [f"{mejor_cat['categoria']}:"]
        for p in mejor_cat["platos"]:
            if not p.get("disponible", True):
                continue
            precios_str = ", ".join(f"{k}: {v}" for k, v in p["precios"].items())
            if not con_ingredientes:
                lineas.append(f"  - {p['nombre']}: {precios_str}")
                continue
            ing_str = ", ".join(p["ingredientes"]) if p["ingredientes"] else "—"
            lineas.append(f"  - {p['nombre']}: {precios_str} | Ingredientes: {ing_str}")
        return "\n".join(lineas)

    def buscar_plato(self, nombre: str) -> str:
        b = self.busqueda(nombre)
        if b["plato"]:
            texto = self._formatear_plato(b["plato"])
            if b["tambien"]:
                texto += (f"\nOJO: con ese nombre también hay {self._con_seccion(b['tambien'])}. "
                          "Si el cliente no ha dicho de qué sección lo quiere, pregúntale cuál.")
            return texto
        return self._texto_no_encontrado(nombre, b)

    def palabras_seccion(self) -> set[str]:
        """Palabras (en singular) con las que el cliente nombra una sección: pizza, hamburguesa, burger, baguette..."""
        return set(self._secciones_de_palabra)

    def nombres_cortos(self) -> dict[str, list[dict]]:
        """Nombre sin prefijo de sección (normalizado) → platos: {"detroit": [Hamburguesa Detroit], ...}"""
        return self._por_corto

    def _con_seccion(self, platos: list[dict]) -> str:
        return _lista_natural([f"{p['nombre']} ({self._categoria_de[p['nombre'].lower()]})" for p in platos[:6]])

    def _texto_no_encontrado(self, nombre: str, b: dict) -> str:
        if b["categoria"]:
            nombres = [p["nombre"] for c in self._categorias if c["categoria"] == b["categoria"]
                       for p in c["platos"] if p.get("disponible", True)]
            return (f"'{nombre}' es una sección de la carta ({b['categoria']}), no un plato concreto: {', '.join(nombres)}. "
                    "Pregunta al cliente cuál quiere.")
        if b["ambiguos"]:
            return (f"Hay varios platos que encajan con '{nombre}' en distintas secciones: {self._con_seccion(b['ambiguos'])}. "
                    "Pregunta al cliente cuál quiere.")
        if b["fuera_seccion"]:
            return (f"En {', '.join(sorted(b['secciones']))} no hay '{nombre}', pero en otra sección sí hay "
                    f"{self._con_seccion(b['fuera_seccion'])}. Pregunta al cliente si se refiere a eso.")
        return f"No encontré '{nombre}' en ninguna sección de la carta."

    def _buscar_plato_obj(self, nombre: str, talla: str = "") -> dict | None:
        return self.busqueda(nombre, talla)["plato"]

    def busqueda(self, texto: str, talla: str = "") -> dict:
        """
        Busca un plato en TODAS las secciones, aunque el cliente no diga la sección ("una Detroit" → Hamburguesa
        Detroit). Si dice la sección ("ensalada frutos del mar"), solo vale un plato de esa sección.
        Devuelve {"plato": dict | None,      el elegido (único o nombre exacto)
                  "tambien": [plato],        otros con el mismo nombre en otras secciones (si se eligió uno)
                  "ambiguos": [plato],       varios igual de buenos y ninguno elegido: hay que preguntar
                  "fuera_seccion": [plato],  no está en la sección dicha pero sí en otra
                  "secciones": set[str]}     secciones que nombró el cliente
        `talla`: descarta los candidatos que no tienen ese tamaño ("barbacoa mediana" → la pizza, no la baguette).
        """
        vacio = {"plato": None, "tambien": [], "ambiguos": [], "fuera_seccion": [], "secciones": set(), "categoria": None}
        palabras = _palabras(texto)
        while palabras and palabras[0] in _PALABRAS_RELLENO:
            palabras.pop(0)
        consulta = " ".join(palabras)
        if not consulta:
            return vacio
        if consulta not in self._por_completo:
            # Nombre de una sección entera ("hamburguesa de pollo" → Hamburguesas de Pollo): no es un plato concreto
            for cat in self._categorias:
                if [_singular(p) for p in _palabras(cat["categoria"])] == [_singular(p) for p in palabras]:
                    return {**vacio, "categoria": cat["categoria"]}

        # Palabras de sección al principio: "pizza", "hamburguesa de", "baguette"...
        secciones, pistas, nucleo = set(), set(), list(palabras)
        while len(nucleo) > 1 and (nucleo[0] in _PALABRAS_VACIAS_NOMBRE
                                   or _singular(nucleo[0]) in self._secciones_de_palabra):
            palabra = nucleo.pop(0)
            if palabra not in _PALABRAS_VACIAS_NOMBRE:
                pistas.add(_SINONIMOS_SECCION.get(_singular(palabra), _singular(palabra)))
                secciones |= self._secciones_de_palabra[_singular(palabra)]
        nucleo = " ".join(nucleo)

        puntuados: list[tuple[float, dict]] = []
        for nombre_lower, plato in self._indice.items():
            completo = " ".join(_palabras(plato["nombre"]))
            corto = self._nombre_corto.get(nombre_lower)
            if completo in (consulta, nucleo):
                puntos = 1.0
            else:
                # Con sección dicha se compara solo el resto: "ensalada frutos del mar" no es la "Ensalada César"
                puntos = SequenceMatcher(None, nucleo, completo).ratio()
                if not secciones:
                    puntos = max(puntos, SequenceMatcher(None, consulta, completo).ratio())
                puntos = puntos if puntos > 0.6 else 0.0
                if corto:  # un poco por debajo del nombre completo: a igualdad gana el nombre exacto
                    r = SequenceMatcher(None, nucleo, corto).ratio()
                    if r >= 0.8:
                        puntos = max(puntos, r * 0.97)
                # Una parte del nombre: "smokey" → Hamburguesa Atracón Smokey
                if puntos < 0.85 and len(nucleo) >= 4 and set(nucleo.split()) <= set(corto.split() if corto else completo.split()):
                    puntos = 0.85
            if puntos:
                puntuados.append((puntos, plato))
        if talla:
            con_talla = [(s, p) for s, p in puntuados if _tiene_talla(p, talla)]
            puntuados = con_talla or puntuados
        if not puntuados:
            return vacio

        if secciones:
            def de_la_seccion(p: dict) -> bool:
                primera = _palabras(p["nombre"])[:1]
                return (self._categoria_de[p["nombre"].lower()] in secciones
                        or bool(primera) and _SINONIMOS_SECCION.get(_singular(primera[0]), _singular(primera[0])) in pistas)
            dentro = [(s, p) for s, p in puntuados if de_la_seccion(p)]
            if not dentro:
                fuera = [p for s, p in sorted(puntuados, key=lambda x: -x[0]) if s >= 0.9]
                return {**vacio, "fuera_seccion": fuera, "secciones": secciones}
            puntuados = dentro

        puntuados.sort(key=lambda x: -x[0])
        mejor = puntuados[0][0]
        empatados = [p for s, p in puntuados if s >= mejor - 0.03]
        if mejor >= 0.999 or len(empatados) == 1:
            elegido = puntuados[0][1]
            tambien = [p for s, p in puntuados[1:] if s >= 0.9]
            return {**vacio, "plato": elegido, "tambien": tambien, "secciones": secciones}
        return {**vacio, "ambiguos": empatados, "secciones": secciones}

    def _formatear_plato(self, plato: dict) -> str:
        precios_str = ", ".join(f"{k}: {v}" for k, v in plato["precios"].items())
        ing_str = ", ".join(plato["ingredientes"]) if plato["ingredientes"] else "—"
        desc = f" — {plato['descripcion']}" if plato.get("descripcion") else ""
        return f"{plato['nombre']}{desc}\nPrecios: {precios_str}\nIngredientes: {ing_str}"

    def tiene_extras(self) -> bool:
        return bool(self._extras)

    def consultar_extras(self, categoria: str = "") -> str:
        if not self._extras:
            return "Esta carta no tiene extras."
        cat_f = _sin_acentos(categoria or "")
        lineas = []
        for e in self._extras:
            cats = e.get("categorias") or []
            if cat_f and cats and not any(cat_f.rstrip("s") in _sin_acentos(c) for c in cats):
                continue
            precio = e["precio"] if isinstance(e["precio"], str) else ", ".join(f"{k}: {v}" for k, v in e["precio"].items())
            lineas.append(f"  - {e['nombre']}: {precio}")
        if not lineas:
            return f"No hay extras para '{categoria}'."
        return "Extras disponibles:\n" + "\n".join(lineas)

    def _buscar_extra(self, texto: str, categoria: str) -> dict | None:
        """Extra de la carta que mejor encaja con lo dicho ('extra de queso', 'queso extra') y aplicable a la categoría."""
        t = _sin_acentos(texto).strip()
        palabras_t = set(re.findall(r"[a-z0-9]+", t))
        mejor, mejor_score = None, 0.0
        for e in self._extras:
            cats = e.get("categorias") or []
            if cats and _sin_acentos(categoria) not in {_sin_acentos(c) for c in cats}:
                continue
            nombre = _sin_acentos(e["nombre"])
            score = SequenceMatcher(None, t, nombre).ratio()
            clave = set(re.findall(r"[a-z0-9]+", nombre)) - _PALABRAS_VACIAS_EXTRA
            if clave and clave <= palabras_t:
                score = max(score, 0.9)
            if score > mejor_score:
                mejor, mejor_score = e, score
        return mejor if mejor_score >= 0.75 else None

    def resolver_item(self, item: dict) -> tuple[dict | None, str | None]:
        """
        Valida un artículo contra la carta y devuelve (item_resuelto, error).
        item: {"nombre", "talla", "cantidad", "extras": [str], "sin": [str], "mitad": str}
        item_resuelto: {"nombre", "talla", "cantidad", "precio" (base), "extras": [{"nombre", "precio"}],
                        "sin": [str], "mitad": str | None} con datos reales de la carta.
        """
        nombre = item.get("nombre") or ""
        talla = (item.get("talla") or "").strip()
        try:
            cantidad = int(item.get("cantidad") or 1)
        except (TypeError, ValueError):
            return None, f"Cantidad no válida para '{nombre}'"
        if cantidad < 1:
            return None, f"Cantidad no válida para '{nombre}'"

        b = self.busqueda(nombre, talla)
        plato = b["plato"]
        if not plato:
            if b["ambiguos"] or b["fuera_seccion"] or b["categoria"]:
                return None, self._texto_no_encontrado(nombre, b)
            return None, f"Plato no encontrado: '{nombre}' (buscado en todas las secciones)"

        talla, precio_str, error = _resolver_talla(plato, talla)
        if error:
            return None, error

        # Mitad y mitad: se cobra la mitad más cara (misma talla en ambos platos)
        mitad = None
        pedida_mitad = (item.get("mitad") or "").strip()
        if pedida_mitad:
            if not self.mitad_y_mitad:
                return None, "Este local no hace mitad y mitad"
            b2 = self.busqueda(pedida_mitad, talla)
            misma_cat = [p for p in [b2["plato"], *b2["tambien"], *b2["ambiguos"]]
                         if p and self._categoria_de[p["nombre"].lower()] == self._categoria_de[plato["nombre"].lower()]]
            plato2 = misma_cat[0] if misma_cat else b2["plato"]
            if not plato2:
                return None, f"Plato no encontrado para la otra mitad: '{pedida_mitad}'"
            if self._categoria_de[plato2["nombre"].lower()] != self._categoria_de[plato["nombre"].lower()]:
                return None, "Las dos mitades tienen que ser de la misma categoría"
            talla2, precio2, error = _resolver_talla(plato2, talla)
            if error or talla2.lower() != talla.lower():
                return None, f"{plato2['nombre']} no existe en el tamaño {talla}"
            mitad = plato2["nombre"]
            if _precio_a_float(precio2) > _precio_a_float(precio_str):
                precio_str = precio2

        categoria = self._categoria_de.get(plato["nombre"].lower(), "")
        extras = []
        for texto in item.get("extras") or []:
            extra = self._buscar_extra(str(texto), categoria)
            if not extra:
                return None, (f"Extra no disponible: '{texto}' para {plato['nombre']}. "
                              + self.consultar_extras(categoria).replace("\n", " "))
            precio_extra = extra["precio"]
            if isinstance(precio_extra, dict):
                claves = {k.lower(): v for k, v in precio_extra.items()}
                if talla.lower() not in claves:
                    return None, f"El extra '{extra['nombre']}' no tiene precio para la talla {talla}"
                precio_extra = claves[talla.lower()]
            extras.append({"nombre": extra["nombre"], "precio": precio_extra})

        sin = [str(x).strip() for x in (item.get("sin") or []) if str(x).strip()]

        masa, error = self._resolver_masa(plato, item.get("masa"))
        if error:
            return None, error

        return {
            "nombre": plato["nombre"],
            "talla": talla,
            "cantidad": cantidad,
            "precio": precio_str,
            "extras": extras,
            "sin": sin,
            "mitad": mitad,
            "masa": masa,
        }, None

    def masas_de(self, plato: dict) -> list[str]:
        """Tipos de masa que admite el plato ([] si no tiene opción de masa)."""
        if not self.masas:
            return []
        categoria = _sin_acentos(self._categoria_de.get(plato["nombre"].lower(), ""))
        if self._categorias_masa:
            return self.masas if categoria in self._categorias_masa else []
        return self.masas if len(plato["precios"]) > 1 else []

    def _resolver_masa(self, plato: dict, pedida) -> tuple[str | None, str | None]:
        """(masa, error). La masa por defecto se guarda como None: en el ticket solo sale si no es la normal."""
        pedida = _sin_acentos(str(pedida or "")).replace("masa", "").strip()
        opciones = self.masas_de(plato)
        if not pedida or (opciones and pedida == _sin_acentos(opciones[0])) or pedida in ("normal", "por defecto", "de siempre"):
            return None, None
        if not opciones:
            return None, f"{plato['nombre']} no tiene opción de masa"
        for opcion in opciones[1:]:
            if pedida == _sin_acentos(opcion) or SequenceMatcher(None, pedida, _sin_acentos(opcion)).ratio() >= 0.8:
                return opcion, None
        return None, f"No hay masa '{pedida}'. Masas disponibles: {_lista_natural(opciones)} (por defecto {opciones[0]})"

    def totales(self, items: list[dict], tipo_pedido: str | None = None, recargo: float | None = None) -> dict:
        """
        Precios reales de la carta. Devuelve {lineas, errores, subtotal, recargo, total} (importes en float).
        El recargo de domicilio solo se suma si tipo_pedido == "domicilio". `recargo`: el de la zona de la
        dirección (si no se indica, el de la carta).
        """
        lineas, errores, subtotal = [], [], 0.0
        for item in items:
            resuelto, error = self.resolver_item(item)
            if error:
                errores.append(error)
                continue
            unitario = precio_unitario(resuelto)
            importe = unitario * resuelto["cantidad"]
            subtotal += importe
            lineas.append(
                f"{resuelto['cantidad']}x {descripcion_item(resuelto)}: "
                f"{_euros(unitario)} × {resuelto['cantidad']} = {_euros(importe)}"
            )
        if tipo_pedido != "domicilio":
            recargo = 0.0
        elif recargo is None:
            recargo = self.recargo_domicilio
        return {"lineas": lineas, "errores": errores, "subtotal": subtotal, "recargo": recargo,
                "total": subtotal + recargo}

    def calcular_total(self, items: list[dict], tipo_pedido: str | None = None) -> str:
        """
        items: [{"nombre": "Margarita", "talla": "M", "cantidad": 2}, ...]
        talla es opcional si el plato tiene precio único.
        """
        t = self.totales(items, tipo_pedido)
        resultado = "Desglose:\n" + "\n".join(f"  {l}" for l in t["lineas"]) if t["lineas"] else "Sin artículos calculados."
        if t["errores"]:
            resultado += "\nProblemas:\n" + "\n".join(f"  - {e}" for e in t["errores"])
        if t["recargo"]:
            resultado += f"\nRecargo de domicilio: {_euros(t['recargo'])}"
        return resultado + f"\nTOTAL: {_euros(t['total'])}"

    # ── Horario ────────────────────────────────────────────────────────────

    def _ahora(self) -> datetime:
        return datetime.now(self._zona)

    def _estado(self, ahora: datetime) -> tuple[bool | None, time | None]:
        """(abierto, hora de cierre del tramo actual). (None, None) si no hay horario estructurado."""
        if self._horario is None:
            return None, None
        hoy, hora = ahora.weekday(), ahora.time()
        for abre, cierra in self._horario[hoy]:
            dentro = (abre <= hora < cierra) if abre < cierra else (hora >= abre)  # cierra <= abre: pasa de medianoche
            if dentro:
                return True, cierra
        for abre, cierra in self._horario[(hoy - 1) % 7]:  # tramo de ayer que acaba pasada la medianoche
            if cierra <= abre and hora < cierra:
                return True, cierra
        return False, None

    def esta_abierto(self, ahora: datetime | None = None) -> bool | None:
        """True/False según el horario estructurado; None si la carta no lo tiene (no se puede afirmar nada)."""
        return self._estado(ahora or self._ahora())[0]

    def _proxima_apertura(self, ahora: datetime) -> str | None:
        for desplazamiento in range(0, 8):
            dia = (ahora.weekday() + desplazamiento) % 7
            for abre, _ in sorted(self._horario[dia]):
                if desplazamiento == 0 and abre <= ahora.time():
                    continue
                cuando = "hoy" if desplazamiento == 0 else "mañana" if desplazamiento == 1 else f"el {_DIAS[dia]}"
                return f"{cuando} a las {abre.strftime('%H:%M')}"
        return None

    def info_local(self, ahora: datetime | None = None) -> str:
        """Día y hora actuales, si el local está abierto y tiempos/recargos. Fuente única para no inventar datos."""
        r = self.restaurante
        ahora = ahora or self._ahora()
        lineas = [f"Ahora es {_DIAS[ahora.weekday()]} a las {ahora.strftime('%H:%M')} (hora local)."]

        abierto, cierre = self._estado(ahora)
        if abierto is None:
            lineas.append(f"No tengo el horario en formato exacto ({r['horario']['semana']}; {r['horario']['finde']}): "
                          "no afirmes si está abierto o cerrado ahora.")
        elif abierto:
            lineas.append(f"El local está ABIERTO ahora y cierra a las {cierre.strftime('%H:%M')}.")
        else:
            prox = self._proxima_apertura(ahora)
            lineas.append("El local está CERRADO ahora" + (f". Abre {prox}." if prox else "."))

        if r.get("servicio_domicilio"):
            dom = f"Domicilio: tiempo estimado {self._t_entrega()}"
            if self.recargo_domicilio:
                dom += f", recargo de {_euros(self.recargo_domicilio)}"
            if r.get("pedido_minimo_domicilio"):
                dom += f", pedido mínimo: {r['pedido_minimo_domicilio']}"
            lineas.append(dom + ".")
        else:
            lineas.append("No hay servicio a domicilio.")
        if self._t_recoger():
            lineas.append(f"Recoger en el local: tiempo estimado {self._t_recoger()}.")
        else:
            lineas.append("Recoger en el local: no hay un tiempo definido, no des ninguna cifra.")
        return "\n".join(lineas)

    # ── Búsqueda por ingrediente ───────────────────────────────────────────

    def buscar_por_ingrediente(self, con: str = "", sin: str = "", categoria: str = "") -> str:
        """Platos que llevan (con) y/o no llevan (sin) ciertos ingredientes. Acepta varios separados por coma/«y»."""
        def terminos(txt: str) -> list[list[str]]:
            grupos = []
            for t in re.split(r",|\by\b|\be\b|\bni\b", _sin_acentos(txt or "")):
                t = t.strip()
                if t:
                    grupos.append(_GRUPOS_INGREDIENTES.get(t, _GRUPOS_INGREDIENTES.get(t.rstrip("s"), [t])))
            return grupos

        con_g, sin_g = terminos(con), terminos(sin)
        if not con_g and not sin_g:
            return "Indica qué ingrediente buscar (con) o evitar (sin)."

        cat_f = _sin_acentos(categoria or "")
        encontrados, sin_datos = [], 0
        for cat in self._categorias:
            if cat_f and cat_f.rstrip("s") not in _sin_acentos(cat["categoria"]):
                continue
            for p in cat["platos"]:
                if not p.get("disponible", True):
                    continue
                ings = [_sin_acentos(i) for i in p.get("ingredientes", [])]
                if not ings or any("a elegir" in i for i in ings):  # "5 ingredientes a elegir": no son datos reales
                    sin_datos += 1
                    continue
                lleva = lambda grupo: any(palabra in i for i in ings for palabra in grupo)
                if all(lleva(g) for g in con_g) and not any(lleva(g) for g in sin_g):
                    encontrados.append(f"{p['nombre']} ({cat['categoria']})")

        if not encontrados:
            return "No hay ningún plato que cumpla eso según los ingredientes de la carta."
        texto = f"{len(encontrados)} platos: " + ", ".join(encontrados[:15]) + ("…" if len(encontrados) > 15 else "")
        if sin_datos:
            texto += f". (No se han podido comprobar {sin_datos} platos sin ingredientes en la carta.)"
        return texto + " Menciona solo 2 o 3. Esto NO es información de alérgenos."

    def info_restaurante(self) -> str:
        r = self.restaurante
        if not r.get("servicio_domicilio"):
            domicilio = "No"
        elif r.get("recargo_domicilio"):
            domicilio = (f"Sí. Recargo de domicilio: {r['recargo_domicilio']}. Tiempo estimado: {r['tiempo_entrega']}. "
                         f"Pedido mínimo: {r.get('pedido_minimo_domicilio', 'ninguno')}")
        else:
            domicilio = f"Sí (mínimo {r['minimo_domicilio']}, {r['tiempo_entrega']})"
        return (
            f"Restaurante: {r['nombre']}\n"
            f"Teléfono: {r['telefono']}\n"
            f"Dirección: {r['direccion']}\n"
            f"Horario L-J: {r['horario']['semana']}\n"
            f"Horario V-D: {r['horario']['finde']}\n"
            f"Domicilio: {domicilio}"
            + (f"\nPago a domicilio: {' o '.join(self.formas_pago_domicilio)}" if r.get("servicio_domicilio") else "")
        )

    # ── Tool declarations ──────────────────────────────────────────────────

    def tools_para_ollama(self, transferencia: bool = False) -> list[dict]:
        """Formato OpenAI-compatible que usa la API de Ollama. `transferencia`: incluye pasar_a_persona."""
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "listar_categorias",
                    "description": "Lista todas las categorías del menú y los platos disponibles en cada una. Úsala al inicio o cuando el cliente pregunte qué hay.",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "consultar_categoria",
                    "description": "Devuelve todos los platos de una categoría con precios e ingredientes.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "categoria": {
                                "type": "string",
                                "description": "Nombre de la categoría, ej: Pizzas, Bebidas, Postres",
                            }
                        },
                        "required": ["categoria"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "buscar_plato",
                    "description": "Busca un plato por nombre en TODAS las secciones de la carta (aunque el cliente no diga si es pizza, hamburguesa, baguette...) y devuelve precios e ingredientes. Úsala antes de decir que algo no está en la carta.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "nombre": {
                                "type": "string",
                                "description": "Nombre del plato, ej: Margarita, Coca-Cola",
                            }
                        },
                        "required": ["nombre"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "buscar_por_ingrediente",
                    "description": "Busca platos por ingrediente: los que llevan algo (con) o no lo llevan (sin). "
                                   "Ej: con='pollo'; sin='carne' (vegetarianas); con='atún', categoria='Pizzas'. NO da información de alérgenos.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "con": {"type": "string", "description": "Ingredientes que debe llevar, ej: pollo, bacon"},
                            "sin": {"type": "string", "description": "Ingredientes que no debe llevar, ej: carne, pescado, queso"},
                            "categoria": {"type": "string", "description": "Opcional: limitar a una categoría, ej: Pizzas"},
                        },
                        "required": [],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "info_local",
                    "description": "Día y hora actuales, si el local está abierto o cerrado, cuándo abre, tiempos de entrega y recargo de domicilio. "
                                   "Úsala cuando pregunten por horario, si están abiertos o cuánto tarda. No inventes estos datos.",
                    "parameters": {"type": "object", "properties": {}, "required": []},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "agregar_al_pedido",
                    "description": "Añade un plato al pedido del cliente. Llámala cada vez que el cliente pida algo (con su tamaño si el plato tiene varios).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "nombre": {"type": "string", "description": "Nombre del plato, ej: Barbacoa"},
                            "talla": {"type": "string", "description": "Tamaño, ej: pequeña, mediana, familiar. Omitir si el plato tiene precio único."},
                            "cantidad": {"type": "integer", "description": "Unidades (por defecto 1)"},
                            "extras": {"type": "array", "items": {"type": "string"},
                                       "description": "Extras que añade el cliente (ej: extra de queso). Solo los que devuelve consultar_extras."},
                            "sin": {"type": "array", "items": {"type": "string"},
                                    "description": "Ingredientes que NO quiere (ej: cebolla). No cuestan nada."},
                            "mitad_con": {"type": "string",
                                          "description": "Mitad y mitad: nombre del segundo plato (solo si el local lo hace)."},
                            **({"masa": {"type": "string", "enum": self.masas,
                                         "description": f"Tipo de masa. Omitir si el cliente no dice nada (es {self.masas[0]})."}}
                               if self.masas else {}),
                        },
                        "required": ["nombre"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "quitar_del_pedido",
                    "description": "Quita un plato del pedido (o unas unidades). Sin cantidad, se quita todo ese plato.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "nombre": {"type": "string", "description": "Nombre del plato a quitar"},
                            "talla": {"type": "string", "description": "Tamaño, si hay el mismo plato en varios tamaños"},
                            "cantidad": {"type": "integer", "description": "Unidades a quitar. Omitir para quitarlo todo."},
                        },
                        "required": ["nombre"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "ver_pedido",
                    "description": "Muestra el pedido actual con el total exacto. Llámala antes de confirmar y di el total al cliente. "
                                   "Pasa tipo_pedido si ya lo sabes: a domicilio se suma el recargo de envío.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "tipo_pedido": {"type": "string", "enum": ["domicilio", "recoger"],
                                            "description": "Si ya se sabe, para incluir o no el recargo de domicilio"},
                            "direccion": {"type": "string", "description": "A domicilio: la dirección que ha dicho el cliente. El recargo y el "
                                                                           "pedido mínimo dependen de la zona, así que pásala siempre."},
                            "codigo_postal": {"type": "string", "description": "Solo si el cliente lo ha dicho o la herramienta lo pide"},
                            **self._props_programado(),
                        },
                        "required": [],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "confirmar_pedido",
                    "description": "Registra el pedido definitivo (los platos son los del pedido guardado). Llámala SOLO cuando el cliente haya "
                                   "confirmado todo: platos, total, tipo de pedido, nombre y, si es a domicilio, dirección.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "tipo_pedido": {
                                "type": "string",
                                "enum": ["domicilio", "recoger"],
                                "description": "Si el cliente recoge en local o pide a domicilio",
                            },
                            "nombre_cliente": {"type": "string"},
                            "direccion": {"type": "string", "description": "Dirección de entrega. Solo si es a domicilio."},
                            "notas": {"type": "string", "description": "Observaciones del cliente (alergias, timbre...). Los 'sin' y extras van en agregar_al_pedido."},
                            "forma_pago": {"type": "string", "description": "Solo a domicilio: como pagará (efectivo, tarjeta). Pregúntalo, no lo supongas."},
                            "paga_con": {"type": "number", "description": "Solo si paga en efectivo: importe del billete con el que pagará, para llevar cambio."},
                            "codigo_postal": {"type": "string", "description": "Solo si el cliente lo ha dicho o la herramienta lo pide."},
                            "telefono": {"type": "string", "description": "Solo si la herramienta pide el teléfono: el que dicte el cliente."},
                            **self._props_programado(),
                        },
                        "required": ["tipo_pedido", "nombre_cliente"],
                    },
                },
            },
        ]
        if self._extras:
            tools.append({
                "type": "function",
                "function": {
                    "name": "consultar_extras",
                    "description": "Lista los extras que se pueden añadir a un plato, con su precio. Úsala si el cliente pide o pregunta por extras.",
                    "parameters": {
                        "type": "object",
                        "properties": {"categoria": {"type": "string", "description": "Opcional: categoría del plato, ej: Pizzas"}},
                        "required": [],
                    },
                },
            })
        if self.tiempo_en_vivo:
            tools.append({
                "type": "function",
                "function": {
                    "name": "tiempo_estimado",
                    "description": "Cuánto tarda AHORA un pedido (con la cola real de cocina): para recoger y a domicilio. "
                                   "Úsala siempre que vayas a decir cuánto tarda o cuándo estará listo. No inventes tiempos.",
                    "parameters": {"type": "object", "properties": {
                        "tipo_pedido": {"type": "string", "enum": ["domicilio", "recoger"],
                                        "description": "Opcional: si ya se sabe, solo ese tipo"}}, "required": []},
                },
            })
        if transferencia:
            tools.append({
                "type": "function",
                "function": {
                    "name": "pasar_a_persona",
                    "description": "Pasa la llamada a una persona del local. Úsala si el cliente pide hablar con alguien, si hay una queja, "
                                   "o si no consigues entenderle tras varios intentos.",
                    "parameters": {
                        "type": "object",
                        "properties": {"motivo": {"type": "string", "description": "Breve motivo de la transferencia"}},
                        "required": [],
                    },
                },
            })
        if self.permite_reservar:
            tools.extend(_TOOLS_RESERVA)
        return tools

    def _props_programado(self) -> dict:
        if not self.permite_programar:
            return {}
        return {
            "hora": {"type": "string", "description": "Solo si el cliente quiere el pedido para una hora concreta (no para ya): "
                                                      "hora en formato 24 h HH:MM, ej: 21:30. En confirmar_pedido, la misma que en ver_pedido."},
            "dia": {"type": "string", "description": "Con hora: hoy, mañana, pasado mañana, un día de la semana (viernes) o una fecha "
                                                     "AAAA-MM-DD. Si no se dice, hoy."},
        }

    def tools_para_gemini(self) -> list[dict]:
        """Formato Gemini API (usado por agent_live.py)."""
        return [
            {
                "name": "consultar_categoria",
                "description": "Consulta todos los platos de una categoría del menú con precios e ingredientes.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "categoria": {"type": "string", "description": "Nombre de la categoría (ej: Pizzas, Bebidas)"}
                    },
                    "required": ["categoria"],
                },
            },
            {
                "name": "buscar_plato",
                "description": "Busca un plato específico por nombre y devuelve precios e ingredientes.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "nombre": {"type": "string", "description": "Nombre del plato a buscar"}
                    },
                    "required": ["nombre"],
                },
            },
            {
                "name": "calcular_total",
                "description": "Calcula el total exacto del pedido con precios reales de la carta.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "nombre": {"type": "string"},
                                    "talla": {"type": "string"},
                                    "cantidad": {"type": "integer"},
                                },
                                "required": ["nombre", "cantidad"],
                            },
                        }
                    },
                    "required": ["items"],
                },
            },
            {
                "name": "confirmar_pedido",
                "description": "Registra el pedido final cuando el cliente ha confirmado todo.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tipo_pedido": {"type": "string", "enum": ["domicilio", "recoger"]},
                        "items": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "nombre": {"type": "string"},
                                    "talla": {"type": "string"},
                                    "cantidad": {"type": "integer"},
                                    "precio": {"type": "string"},
                                },
                            },
                        },
                        "nombre_cliente": {"type": "string"},
                        "direccion": {"type": "string"},
                        "notas": {"type": "string"},
                    },
                    "required": ["tipo_pedido", "items", "nombre_cliente"],
                },
            },
        ]

    def ejecutar_tool(self, nombre_tool: str, args: dict) -> str:
        """Dispatcher para todas las tools excepto confirmar_pedido (la gestiona el agente)."""
        if nombre_tool == "listar_categorias":
            return self.listar_categorias()
        elif nombre_tool == "consultar_categoria":
            return self.consultar_categoria(args.get("categoria", ""))
        elif nombre_tool == "buscar_plato":
            return self.buscar_plato(args.get("nombre", ""))
        elif nombre_tool == "calcular_total":
            return self.calcular_total(args.get("items", []), args.get("tipo_pedido"))
        elif nombre_tool == "buscar_por_ingrediente":
            return self.buscar_por_ingrediente(args.get("con", ""), args.get("sin", ""), args.get("categoria", ""))
        elif nombre_tool == "consultar_extras":
            return self.consultar_extras(args.get("categoria", ""))
        elif nombre_tool == "info_local":
            return self.info_local()
        elif nombre_tool == "tiempo_estimado":
            tipo = args.get("tipo_pedido")
            return self.tiempo_estimado(tipo if tipo in ("domicilio", "recoger") else None)
        else:
            return f"Tool desconocida: {nombre_tool}"


_DIA_HORA_RESERVA = {
    "dia": {"type": "string", "description": "hoy, mañana, pasado mañana, un día de la semana (viernes) o una fecha AAAA-MM-DD"},
    "hora": {"type": "string", "description": "Hora en formato 24 h HH:MM, ej: 21:30"},
    "personas": {"type": "integer", "description": "Número de personas"},
}
_TOOLS_RESERVA = [
    {"type": "function", "function": {
        "name": "consultar_mesa",
        "description": "Comprueba si hay mesa libre para reservar (tiene en cuenta las mesas ocupadas ahora y las ya reservadas). "
                       "Con hora: si hay mesa a esa hora y, si no, las horas libres más cercanas. Sin hora: las horas libres del día. "
                       "Úsala SIEMPRE antes de decir que hay mesa.",
        "parameters": {"type": "object", "properties": {
            "personas": _DIA_HORA_RESERVA["personas"], "dia": _DIA_HORA_RESERVA["dia"],
            "hora": {"type": "string", "description": "Opcional: hora en formato 24 h HH:MM"}},
            "required": ["personas", "dia"]}}},
    {"type": "function", "function": {
        "name": "reservar_mesa",
        "description": "Guarda la reserva de mesa. Solo después de consultar_mesa con estos mismos datos (que dijo que HAY MESA) "
                       "y de que el cliente haya dicho que sí.",
        "parameters": {"type": "object", "properties": {
            **_DIA_HORA_RESERVA,
            "nombre_cliente": {"type": "string"},
            "notas": {"type": "string", "description": "Opcional: trona, terraza, cumpleaños, alergias..."}},
            "required": ["personas", "dia", "hora", "nombre_cliente"]}}},
    {"type": "function", "function": {
        "name": "mis_reservas",
        "description": "Reservas futuras del cliente que llama (por su teléfono). Úsala si quiere consultar, cambiar o anular su reserva.",
        "parameters": {"type": "object", "properties": {}, "required": []}}},
    {"type": "function", "function": {
        "name": "cancelar_reserva",
        "description": "Anula una reserva del cliente. Solo después de mis_reservas y de que el cliente confirme cuál anula.",
        "parameters": {"type": "object", "properties": {
            "codigo": {"type": "string", "description": "Código de la reserva, tal como lo devolvió mis_reservas"}},
            "required": ["codigo"]}}},
    {"type": "function", "function": {
        "name": "cambiar_reserva",
        "description": "Cambia el día, la hora o las personas de una reserva del cliente (conserva su mesa si sigue libre). Solo después "
                       "de mis_reservas y de que el cliente confirme el cambio. Si la nueva hora no es posible, la reserva sigue igual.",
        "parameters": {"type": "object", "properties": {
            "codigo": {"type": "string", "description": "Código de la reserva, tal como lo devolvió mis_reservas"},
            "dia": {"type": "string", "description": "Nuevo día (con hora): hoy, mañana, viernes, AAAA-MM-DD. Si no cambia, el de la reserva"},
            "hora": {"type": "string", "description": "Nueva hora HH:MM (24 h). Omitir si no cambia"},
            "personas": {"type": "integer", "description": "Nuevo número de personas. Omitir si no cambia"}},
            "required": ["codigo"]}}},
]

_PALABRAS_VACIAS_EXTRA = {"extra", "de", "con", "doble", "un", "una", "el", "la"}

# Búsqueda de platos en todas las secciones
_PALABRAS_VACIAS_NOMBRE = {"de", "del", "la", "el", "los", "las", "con", "a", "al", "y", "e", "en"}
_PALABRAS_RELLENO = {"un", "una", "unos", "unas", "el", "la", "los", "las", "lo", "otro", "otra", "dos", "tres",
                     "cuatro", "cinco", "de", "del"}
# Cómo lo dice el cliente → palabra de sección de la carta (en singular)
_SINONIMOS_SECCION = {"burger": "hamburguesa", "burguer": "hamburguesa", "hamburgesa": "hamburguesa",
                      "baguete": "baguette", "bagette": "baguette", "baget": "baguette"}


def _palabras(texto: str) -> list[str]:
    return re.findall(r"[a-z0-9ñ]+", _sin_acentos(texto))


def _singular(palabra: str) -> str:
    return palabra[:-1] if len(palabra) > 3 and palabra.endswith("s") else palabra


def _tiene_talla(plato: dict, talla: str) -> bool:
    t = talla.strip().lower()
    return _sin_acentos(t) in {_sin_acentos(k) for k in plato["precios"]}


def _resolver_talla(plato: dict, talla: str) -> tuple[str, str, str | None]:
    """(talla real, precio, error) para un plato y la talla pedida."""
    precios = plato["precios"]
    claves_lower = {k.lower(): k for k in precios}
    if talla and talla.lower() in claves_lower:
        real = claves_lower[talla.lower()]
        return real, precios[real], None
    if "unico" in precios:
        return "único", precios["unico"], None
    if len(precios) == 1:
        real, precio = next(iter(precios.items()))
        return real, precio, None
    tamanos = _lista_natural(list(precios.keys()))
    if not talla:
        return talla, "", (f"Falta el tamaño de {plato['nombre']}. Pregunta al cliente: "
                           f"\"¿La quiere {tamanos}?\" Tamaños disponibles: {', '.join(precios.keys())}")
    return talla, "", (f"El tamaño '{talla}' no existe para {plato['nombre']}. "
                       f"Tamaños disponibles: {', '.join(precios.keys())}")


def _lista_natural(opciones: list[str]) -> str:
    """['pequeña', 'mediana', 'grande'] → 'pequeña, mediana o grande' (para decirlo en voz alta)."""
    return opciones[0] if len(opciones) == 1 else f"{', '.join(opciones[:-1])} o {opciones[-1]}"


def precio_unitario(item: dict) -> float:
    """Precio de una unidad: base + extras."""
    return _precio_a_float(item["precio"]) + sum(_precio_a_float(e["precio"]) for e in item.get("extras") or [])


def descripcion_item(item: dict) -> str:
    """'Barbacoa (mediana) mitad con Hawaiana, extra: Queso, sin: cebolla' (ticket, resumen y cocina)."""
    texto = item["nombre"]
    if item.get("talla") and item["talla"].lower() not in ("único", "unico"):
        texto += f" ({item['talla']})"
    if item.get("mitad"):
        texto += f" mitad con {item['mitad']}"
    if item.get("masa"):
        texto += f", masa {item['masa']}"
    if item.get("extras"):
        texto += ", extra: " + ", ".join(e["nombre"] for e in item["extras"])
    if item.get("sin"):
        texto += ", sin: " + ", ".join(item["sin"])
    return texto


def texto_cuando(cuando: datetime, ahora: datetime) -> str:
    """'hoy a las 21:30', 'mañana a las 13:00', 'el viernes 4 a las 21:00' (para decirlo en voz alta)."""
    delta = (cuando.date() - ahora.date()).days
    dia = ("hoy" if delta == 0 else "mañana" if delta == 1
           else f"el {['lunes', 'martes', 'miércoles', 'jueves', 'viernes', 'sábado', 'domingo'][cuando.weekday()]} {cuando.day}")
    return f"{dia} a las {cuando.strftime('%H:%M')}"


def _precio_a_float(precio_str: str) -> float:
    return float(precio_str.replace("€", "").replace(",", ".").strip())


def _euros(importe: float) -> str:
    return f"{importe:.2f}".replace(".", ",") + "€"


def cargar_carta(ruta: str) -> Carta:
    global carta
    carta = Carta(ruta)
    return carta
