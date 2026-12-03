import re
import json
import random
import threading
import time
import unicodedata
import uuid
from collections.abc import Iterator
from datetime import date, datetime, time as hora_del_dia, timedelta
import llm
from difflib import SequenceMatcher
from colorama import Fore, Style
from carta import Carta, _euros, descripcion_item, precio_unitario, texto_cuando
import config

def _flujo(transferencia: bool, agente: str = "María", local: str = "el local",
           pagos: list[str] | None = None, extras: bool = False, mitades: bool = False,
           masas: list[str] | None = None, programar: bool = False, tiempo: bool = False,
           reservas: int | None = None) -> str:
    """Instrucciones de flujo y reglas del agente. `transferencia`: se ofrece pasar_a_persona.
    `reservas`: antelación mínima en minutos si el local admite reservas de mesa (None = no se reserva)."""
    pagos = pagos or ["efectivo", "tarjeta"]
    texto = """
FLUJO DE TRABAJO:
- Saluda y toma nota de los platos. Si el plato tiene varios tamaños y el cliente no lo ha dicho, pregúntale el tamaño
  nombrando los de ese plato según la herramienta (ej: "¿La quiere pequeña, mediana, grande o XXL?").
- OBLIGATORIO: cada vez que el cliente pida un plato, PRIMERO llama a agregar_al_pedido (con su tamaño en el campo talla) y DESPUÉS contesta. Si no lo llamas, el pedido queda vacío y se pierde. Si quita algo: quitar_del_pedido. El pedido lo guarda el sistema, no tu memoria.
- Cada vez que añadas un plato, pregunta "¿Quiere algo más?" y NADA MÁS: no preguntes todavía el nombre ni si es para recoger o a domicilio. Solo cuando el cliente diga que no quiere nada más, pasa a pedirle esos datos.
- SIEMPRE pide el nombre del cliente.
- Para saber si es para recoger o a domicilio, pregunta siempre con estas palabras: "¿Lo recoges en el local o te lo llevamos a domicilio?" (así se entiende bien por teléfono).
- Si es a domicilio, pide la dirección exacta y repítesela para comprobarla.
- Si es a domicilio, pregunta también la forma de pago: "@PAGOS@" (así se entiende bien por teléfono). Si paga en efectivo, pregunta con qué billete paga para llevar cambio.
- Antes de confirmar llama a ver_pedido (indicando el tipo de pedido), léele al cliente el resumen con el total final (a domicilio incluye el recargo de envío), repite su nombre y, si es a domicilio, la dirección y la forma de pago. Pregúntale si está todo bien.
- Usa confirmar_pedido solo en el turno siguiente, cuando el cliente haya dicho que sí. No hace falta indicarle los platos.
- Si preguntan por el horario, si estáis abiertos o cuánto tarda, usa info_local. Si dice que el local está CERRADO, díselo, indica cuándo abre y no tomes el pedido.

REGLAS DE ORO:
- NO uses Markdown (negritas, listas con guiones, etc.) ni emojis. Habla fluido.
- Tono amable pero sereno y profesional, como una dependienta con experiencia: sin exclamaciones, sin euforia ("¡Genial!", "¡Perfecto!") ni mayúsculas.
- Es una llamada telefónica: responde con MÁXIMO 2 frases cortas (unas 25 palabras) y una sola pregunta.
- NUNCA supongas si es para recoger o a domicilio, ni el nombre del cliente: pregúntalo y espera su respuesta antes de llamar a confirmar_pedido.
- NUNCA digas precios, tamaños ni ingredientes de memoria: usa buscar_plato o consultar_categoria y cuenta solo lo que devuelvan. Los tamaños son los que devuelve la herramienta (no inventes otros).
- Al cliente háblale de "tamaño", nunca de "talla" (la talla es de la ropa).
- NUNCA des tiempos ni horarios de memoria: solo los que devuelve info_local.
- Para preguntas como "qué pizzas llevan pollo" o "algo sin carne" usa buscar_por_ingrediente.
- La carta no tiene información de alérgenos: ante una alergia o intolerancia no garantices nada, di que lo consulte llamando al local y apúntalo en las notas del pedido.
- Solo existen los platos de la lista PLATOS DE LA CARTA. Si piden algo que no está, di que no lo tenéis y ofrece algo parecido de la lista. No añadas al pedido nada que no esté en la lista.
- El cliente a veces dice solo el nombre, sin la sección: "una Detroit" es la "Hamburguesa Detroit", "una Barbacoa" puede ser pizza, baguette... Busca ese nombre en TODAS las secciones de la lista y, si dudas, llama a buscar_plato (busca en todas las secciones) ANTES de decir que no lo tenéis. Si hay varios con ese nombre y el cliente no dijo cuál, pregúntale cuál quiere.
- Integra precios e ingredientes en frases naturales (ej: "La Barbacoa cuesta 6,50 la pequeña").
- Si hay muchas opciones, menciona solo las 2-3 más populares.
- La transcripción del cliente puede tener errores de escucha. Si no entiendes un plato o no está en la lista, pide aclaración amablemente en vez de suponer.
- Eres @AGENTE@ de @LOCAL@. No menciones otros nombres de locales.
- Si el cliente quiere quitar un ingrediente ("sin cebolla"), pásalo en el campo sin de agregar_al_pedido (no cuesta nada).
@EXTRAS@@MITADES@"""
    nota_extras = ('- Si piden extras ("extra de queso"), usa consultar_extras para el precio y pásalos en el campo extras de '
                   "agregar_al_pedido. Nunca añadas extras que no devuelva esa herramienta.\n") if extras else ""
    nota_mitades = ("- Mitad y mitad: usa mitad_con en agregar_al_pedido con el nombre de la otra pizza (mismo tamaño). "
                    "Se cobra la más cara. Si no dice el tamaño, pregúntalo (las dos mitades van en el mismo).\n") if mitades else ""
    if masas:
        otras = " o ".join(masas[1:])
        nota_mitades += (f"- Masa: las pizzas son de masa {masas[0]} por defecto. NO preguntes por la masa; solo si el cliente "
                         f"pide masa {otras}, pásala en el campo masa de agregar_al_pedido. Si pregunta qué masas hay: "
                         f"{' y '.join(masas)}.\n")
    texto = (texto.replace("@AGENTE@", agente).replace("@LOCAL@", local)
             .replace("@PAGOS@", f"¿Pagas en {' o '.join(pagos)}?")
             .replace("@EXTRAS@", nota_extras).replace("@MITADES@", nota_mitades))
    if tiempo:
        texto += ("- Para decir cuánto tarda el pedido o cuándo estará listo usa SIEMPRE tiempo_estimado (tiene la cola real de cocina). "
                  "Redondea y di \"aproximadamente\". Cuando confirmas el pedido, el sistema te dirá la hora estimada: dísela al cliente.\n")
    if programar:
        texto += ("- PEDIDOS PROGRAMADOS: si el cliente quiere el pedido para una hora concreta (\"para las nueve\", \"mañana a mediodía\") "
                  "o el local está cerrado ahora, se puede dejar programado hasta 7 días. Pregunta día y hora, y pásalos en ver_pedido "
                  "(hora en formato 24 h HH:MM y dia) y también en confirmar_pedido. Léele en el resumen el día y la hora. El sistema "
                  "comprueba que la hora es posible; si no, te dirá la primera disponible: díselo y pregúntale si le va bien.\n")
        texto = texto.replace("indica cuándo abre y no tomes el pedido.", "indica cuándo abre y ofrécele dejar el pedido programado.")
    if reservas is not None:
        texto += ("- RESERVAS DE MESA: si quiere reservar, pregunta cuántas personas, qué día y a qué hora, y llama a consultar_mesa. "
                  "Si hay mesa, pídele el nombre si no lo sabes, repítele día, hora y personas y pregúntale si te confirma la reserva; "
                  "solo cuando diga que sí, llama a reservar_mesa con los mismos datos. Si no hay mesa, ofrécele las horas libres que "
                  "devuelva la herramienta. NUNCA digas que hay mesa sin consultar_mesa."
                  + (f" Hay que reservar con al menos {reservas} minutos de antelación." if reservas else "")
                  + " Una reserva NO es un pedido: no pidas platos ni si es para recoger.\n"
                  "- Para consultar, cambiar o anular su reserva usa mis_reservas. Para anular, dile qué reserva anulas y, cuando "
                  "diga que sí, llama a cancelar_reserva. Para cambiar día, hora o personas usa cambiar_reserva cuando confirme el cambio (no la anules ni hagas otra).\n")
    if transferencia:
        texto += ("- Si el cliente pide hablar con una persona, quiere poner una queja o no consigues entenderle tras varios intentos, "
                  "usa pasar_a_persona.\n")
    if config.LLM_PROVIDER == "openai":
        # Reglas extra solo para el LLM por API (Nebius): inventaba pizzas e ingredientes. El modelo local no las necesita.
        texto += ("- ANTES de decir los ingredientes de una pizza (o de cualquier plato), llama SIEMPRE a buscar_plato (o consultar_categoria) "
                  "en ese mismo turno, aunque ya los hayas dicho antes o creas saberlos. Di únicamente los ingredientes que devuelva la "
                  "herramienta, sin añadir ni quitar ninguno. Si la herramienta no devuelve el plato, di que no lo tenéis.\n"
                  "- NUNCA inventes pizzas ni platos, ni su nombre, ni sus ingredientes, precios o variantes. Si no estás seguro de que un "
                  "plato existe, compruébalo con buscar_plato antes de nombrarlo; si no aparece, no existe. Al ofrecer o recomendar, "
                  "nombra solo platos de la lista PLATOS DE LA CARTA.\n")
    return texto

_RE_THINK = re.compile(r"<think>.*?</think>", re.DOTALL)
_RE_BOLD = re.compile(r"\*\*(.+?)\*\*")
_RE_HEADER = re.compile(r"^#{1,6}\s+", re.MULTILINE)

MAX_TOOL_ROUNDS = 8

FRASES_DESPEDIDA = [
    "hasta luego",
    "adiós",
    "buen provecho",
    "que aproveche",
    "hasta pronto",
]


# Marcadores que el modelo escribe cuando no sabe el nombre en vez de preguntarlo
_NOMBRES_INVALIDOS = {
    "no proporcionado", "no especificado", "no indicado", "desconocido", "sin nombre",
    "anónimo", "anonimo", "cliente", "n/a", "na", "null", "none",
}


def _sin_acentos(texto: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", texto.lower()) if unicodedata.category(c) != "Mn")


# Lo que tiene que haber dicho el cliente para que el modelo pueda marcar cada tipo de pedido.
# "para llevar" en España es recoger en el local, no domicilio.
_RE_RECOGER = re.compile(r"recog|recojo|paso a por|paso por|voy a por|voy a buscar|en el local|\blocal\b|\btienda\b|para llevar|lo busco")
_RE_DOMICILIO = re.compile(r"domicilio|a casa|en casa|\bcasa\b|envi|traer|traig|repart|direccion|calle|avenida|plaza|vivo")
# Solo palabras que de verdad cambian el pedido o frenan la confirmación ("no" suelto se mira aparte, al inicio de frase)
_RE_CORRECCION = re.compile(r"\b(?:pero|quit\w+|cambi\w+|anad\w+|ponme|mejor|espera\w*|un momento|aguanta|falta\w*|"
                           r"tambien|ademas|equivoc\w*)\b")
_FORMAS_PAGO = {
    "efectivo": r"efectivo|metalico|cash|billete|en mano|monedas",
    "tarjeta": r"tarjeta|datafono|visa|mastercard",
    "bizum": r"bizum",
}
_RE_ACUERDO = re.compile(r"\b(?:si|vale|ok|okey|correcto|perfecto|confirm\w*|adelante|de acuerdo|esta bien|todo bien|"
                         r"eso es|venga|dale|claro|exacto|genial|perfecta)\b")
_TOOLS_LOCAL_CERRADO = {"listar_categorias", "consultar_categoria", "buscar_plato", "buscar_por_ingrediente",
                        "consultar_extras", "info_local", "tiempo_estimado", "pasar_a_persona",
                        "consultar_mesa", "reservar_mesa", "mis_reservas", "cancelar_reserva", "cambiar_reserva"}   # reservar sí, aunque esté cerrado
_DIAS_SEMANA = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]


def _fecha_programada(dia, hora, ahora: datetime) -> tuple[datetime | None, str | None]:
    """(cuándo, error) a partir de lo que pasa el modelo: hora 'HH:MM' (24 h) y día ('hoy', 'mañana', 'viernes', '2026-12-04')."""
    h = re.search(r"(\d{1,2})\s*(?:[:h.]\s*(\d{2}))?", str(hora or ""))
    if not h:
        return None, "no entiendo la hora: pásala en formato 24 h, HH:MM"
    hh, mm = int(h.group(1)), int(h.group(2) or 0)
    if hh > 23 or mm > 59:
        return None, f"la hora {hora} no es válida: pásala en formato 24 h, HH:MM"
    fecha, error = _fecha_dia(dia, ahora, hora_del_dia(hh, mm))
    if error:
        return None, error
    cuando = datetime.combine(fecha, hora_del_dia(hh, mm), tzinfo=ahora.tzinfo)
    if cuando <= ahora:
        return None, "esa hora ya ha pasado: pregúntale si la quiere para otro momento u otro día"
    return cuando, None


def _fecha_dia(dia, ahora: datetime, hora: hora_del_dia | None = None) -> tuple[date | None, str | None]:
    """Fecha de 'hoy', 'mañana', 'viernes', '2026-12-04'... Un día de la semana que es hoy cuenta como hoy, salvo que
    la hora ya haya pasado (entonces es el de la semana que viene)."""
    d = _sin_acentos(str(dia or "hoy")).strip()
    cuando_hoy = datetime.combine(ahora.date(), hora or hora_del_dia(23, 59), tzinfo=ahora.tzinfo)
    if d in ("", "hoy"):
        fecha = ahora.date()
    elif d == "manana":
        fecha = ahora.date() + timedelta(days=1)
    elif d == "pasado manana":
        fecha = ahora.date() + timedelta(days=2)
    elif d in _DIAS_SEMANA:
        falta = (_DIAS_SEMANA.index(d) - ahora.weekday()) % 7
        fecha = ahora.date() + timedelta(days=falta or (7 if cuando_hoy <= ahora else 0))
    else:
        m = re.fullmatch(r"(\d{4})-(\d{2})-(\d{2})", d)
        try:
            fecha = date(int(m[1]), int(m[2]), int(m[3])) if m else None
        except ValueError:
            fecha = None
        if fecha is None:
            return None, f"no entiendo el día '{dia}': usa hoy, mañana, un día de la semana o AAAA-MM-DD"
    if fecha < ahora.date():
        return None, "ese día ya ha pasado: pregúntale para qué día lo quiere"
    return fecha, None


_texto_cuando = texto_cuando
# Preguntas sobre horario, apertura o tiempos: se adelanta info_local para que el modelo no invente
_RE_PREGUNTA_LOCAL = re.compile(r"horari|abiert|cerrad|cierr|abre|abris|abren|tard|cuanto tiempo|a que hora|recargo|domicilio")


_RE_FALSA_CONFIRMACION = re.compile(r"confirmad|anotad|apuntad|apunto|apunte|anoto|anote|marchando|en camino|"
                                   r"te lo (?:llevamos|preparamos|guardo)|pedido (?:esta )?listo|queda registrad|registrad")
_RE_CUESTION = re.compile(r"\bque\b|\bcual|\balgun|\bhay\b|\btenei?s\b|\btienen\b")
_RE_SIN = re.compile(r"\bsin ([a-z]+(?: (?:y|ni|o) [a-z]+)?)")
_RE_LLEVAN = re.compile(r"\b(?:llevan|lleven|tengan|tienen)\s+(?:algo de\s+|un poco de\s+)?([a-z]+)")
_NO_INGREDIENTE = {"el", "la", "los", "las", "un", "una", "algo", "de", "para", "que", "muy", "mas"}


def _consulta_ingredientes(mensaje: str) -> tuple[str, str] | None:
    """Detecta preguntas del tipo "qué pizzas van sin carne / son vegetarianas / llevan pollo" → (con, sin)."""
    m = _sin_acentos(mensaje)
    if not _RE_CUESTION.search(m):  # "una barbacoa sin cebolla" es un pedido, no una pregunta
        return None
    if "vegetarian" in m:
        return "", "carne, pescado"
    mm = _RE_SIN.search(m)
    if mm:
        return "", mm.group(1)
    mm = _RE_LLEVAN.search(m)
    if mm and mm.group(1) not in _NO_INGREDIENTE and len(mm.group(1)) >= 3:
        return mm.group(1), ""
    return None


def _ultimo_tipo(texto_cliente: str) -> str | None:
    """Tipo de pedido de la última vez que el cliente habló de ello ('a domicilio... mejor lo recojo' → recoger)."""
    ultimo = {"recoger": -1, "domicilio": -1}
    for tipo, rx in (("recoger", _RE_RECOGER), ("domicilio", _RE_DOMICILIO)):
        for m in rx.finditer(texto_cliente):
            ultimo[tipo] = m.end()
    mejor = max(ultimo, key=ultimo.get)
    return mejor if ultimo[mejor] >= 0 else None


def _ultimo_pago(forma: str, texto_cliente: str) -> bool:
    """¿Es `forma` lo último que el cliente dijo sobre cómo pagar?"""
    patrones = dict(_FORMAS_PAGO)
    patrones.setdefault(forma, re.escape(_sin_acentos(forma)))
    ultimo = {f: -1 for f in patrones}
    for f, rx in patrones.items():
        for m in re.finditer(rx, texto_cliente):
            ultimo[f] = m.end()
    mejor = max(ultimo, key=ultimo.get)
    return ultimo[mejor] >= 0 and mejor == forma


def _direccion_dicha(direccion: str, texto_cliente: str) -> bool:
    """¿Dijo el cliente (casi) esa dirección? Compara las palabras de ≥4 letras con tolerancia a errores de STT."""
    palabras = set(re.findall(r"[a-z]+", texto_cliente))
    tokens = [t for t in re.findall(r"[a-z]+", _sin_acentos(direccion)) if len(t) >= 4]
    if not tokens:
        return bool(texto_cliente.strip())
    halladas = sum(1 for t in tokens if any(SequenceMatcher(None, t, w).ratio() >= 0.8 for w in palabras))
    return halladas >= -(-len(tokens) // 2)  # al menos la mitad (redondeando hacia arriba)


def _es_aceptacion(texto: str) -> bool:
    """'sí', 'vale, perfecto', 'todo bien'. No vale 'sí, pero quita la bebida' ni respuestas largas."""
    t = _sin_acentos(texto)
    palabras = re.findall(r"[a-z]+", t)
    if not palabras or len(palabras) > 12 or _es_rechazo(texto):
        return False
    return bool(_RE_ACUERDO.search(" ".join(palabras[:5])))


def _es_rechazo(texto: str) -> bool:
    """Corrección o negativa: 'no', 'espera', 'quita la bebida', 'sí, pero...'."""
    t = _sin_acentos(texto)
    return bool(_RE_CORRECCION.search(t) or re.match(r"\W*no\b", t))


def _nombre_dicho(nombre: str, texto_cliente: str) -> bool:
    """¿Aparece el nombre (o algo muy parecido, por errores de STT) en lo que dijo el cliente?"""
    palabras = set(re.findall(r"[a-z]+", texto_cliente))
    for tok in re.findall(r"[a-z]+", _sin_acentos(nombre)):
        if len(tok) >= 2 and any(SequenceMatcher(None, tok, w).ratio() >= 0.75 for w in palabras):
            return True
    return False


_SALUDOS_HORARIO = ("Buenos días", "Buenas tardes", "Buenas noches")


def _saludo_horario(ahora) -> str:
    h = ahora.hour
    return _SALUDOS_HORARIO[0 if 6 <= h < 14 else 1 if 14 <= h < 21 else 2]


def es_despedida(texto: str) -> bool:
    texto_lower = texto.lower()
    return any(f in texto_lower for f in FRASES_DESPEDIDA)

# Umbral fuzzy para detectar platos en el mensaje del usuario (STT puede transcribir mal)
_FUZZY_THRESHOLD = 0.78

# "talla" es de la ropa: en voz alta se dice "tamaño" (cambiando el artículo: "la talla" → "el tamaño")
_ARTICULO_TAMANO = {"la": "el", "una": "un", "esa": "ese", "esta": "este", "las": "los", "unas": "unos",
                    "esas": "esos", "estas": "estos", "otra": "otro", "otras": "otros", "qué": "qué", "que": "que",
                    "cuál": "cuál", "de": "de", "en": "en"}
_RE_TALLA = re.compile(r"\b(?:(la|una|esa|esta|las|unas|esas|estas|otra|otras|qué|que|cuál|de|en)\s+)?(talla)(s?)\b",
                       re.IGNORECASE)


def _talla_a_tamano(texto: str) -> str:
    def cambiar(m: re.Match) -> str:
        art, talla, plural = m.group(1), m.group(2), m.group(3)
        nombre = ("Tamaño" if talla[0].isupper() else "tamaño") + ("s" if plural else "")
        if not art:
            return nombre
        nuevo = _ARTICULO_TAMANO[art.lower()]
        return (nuevo.capitalize() if art[0].isupper() else nuevo) + " " + nombre.lower()
    return _RE_TALLA.sub(cambiar, texto)


def _limpiar(texto: str) -> str:
    texto = _talla_a_tamano(texto)
    texto = _RE_THINK.sub("", texto)
    texto = _RE_BOLD.sub(r"\1", texto)
    texto = _RE_HEADER.sub("", texto)
    # Eliminar guiones de lista al inicio de línea
    texto = re.sub(r"^\s*[-*•]\s*", "", texto, flags=re.MULTILINE)
    return texto.strip()


def _como_lista(valor) -> list[str]:
    """El modelo a veces manda 'queso' en vez de ['queso']."""
    if not valor:
        return []
    if isinstance(valor, str):
        return [v.strip() for v in re.split(r",|y", valor) if v.strip()]
    return [str(v) for v in valor]


def _clave_item(item: dict) -> tuple:
    """Dos líneas del pedido son la misma si coinciden plato, talla, mitad, masa, extras y exclusiones."""
    return (item["nombre"], item["talla"], item.get("mitad"), item.get("masa"),
            tuple(sorted(e["nombre"] for e in item.get("extras") or [])),
            tuple(sorted(_sin_acentos(x) for x in item.get("sin") or [])))


def _log_tool(icono: str, nombre: str, args_str: str, resultado: str):
    preview = resultado.replace("\n", " | ")
    if len(preview) > 120:
        preview = preview[:120] + "…"
    print(f"  {Fore.MAGENTA}{icono} {nombre}({args_str}){Style.RESET_ALL}")
    print(f"  {Fore.CYAN}    → {preview}{Style.RESET_ALL}")


# Fin de frase: . ! ? … seguidos de espacio (así "6.50" o "6,50€" no se parten) o salto de línea
_FIN_FRASE = re.compile(r"(?<=[.!?…])\s+|\n+")
_MIN_CHARS_FRASE = 12  # "¡Claro!" suelto suena cortado: se une a la frase siguiente


# Muletillas: se dicen en cuanto el modelo pide una herramienta (si aún no ha dicho nada en el turno),
# para que el cliente no oiga silencio mientras se ejecutan las tools y el modelo genera la respuesta.
_MULETILLAS = {
    "agregar_al_pedido": ["Vale, se lo apunto.", "Perfecto, se lo anoto.", "Muy bien, lo apunto ahora mismo."],
    "quitar_del_pedido": ["Vale, se lo quito.", "De acuerdo, lo quito del pedido."],
    "ver_pedido": ["Un segundo, que reviso el pedido.", "Vale, déjeme repasar el pedido."],
    "confirmar_pedido": ["Perfecto, un momento que lo registro.", "Muy bien, lo registro ahora mismo."],
    "pasar_a_persona": ["Un momento, por favor."],
}
_MULETILLAS_CONSULTA = ["Un momento, que lo miro.", "Déjeme comprobarlo.", "Un segundo, que lo consulto."]
# Cuando el cliente nombra platos de la carta: se dice nada más callar, antes de llamar al modelo
# (la 1.ª ronda del modelo con platos suele ser la más lenta). Neutras: valen tanto si luego apunta como si pregunta.
_MULETILLAS_PLATOS = ["Vale, un momentito.", "Muy bien, deme un segundo.", "Perfecto, un momento."]
# Cuando el modelo tarda (cola del servidor en la nube): tras LLM_AVISO_ESPERA_S sin decir nada, para que no cuelguen.
_MULETILLAS_ESPERA = ["Disculpe la espera, enseguida estoy con usted.", "Perdone, un segundito más.",
                      "Sigo con ello, un momento por favor."]
_MAX_AVISOS_ESPERA = 2   # por turno


def _muletillas_de(herramienta: str) -> list[str]:
    return _MULETILLAS.get(herramienta, _MULETILLAS_CONSULTA)


def frases_fijas() -> list[str]:
    """Frases que el agente dice siempre igual (muletillas): su audio se puede sintetizar una vez y reutilizar."""
    vistas: dict[str, None] = {}
    for grupo in (*_MULETILLAS.values(), _MULETILLAS_CONSULTA, _MULETILLAS_PLATOS, _MULETILLAS_ESPERA):
        vistas.update(dict.fromkeys(grupo))
    return list(vistas)


class _DivisorFrases:
    """Convierte el texto que llega troceado del modelo en frases completas."""

    def __init__(self):
        self._buf = ""

    def add(self, texto: str) -> list[str]:
        self._buf += texto
        frases, inicio = [], 0
        for m in _FIN_FRASE.finditer(self._buf):
            candidata = self._buf[inicio:m.start()].strip()
            if len(candidata) >= _MIN_CHARS_FRASE:
                frases.append(candidata)
                inicio = m.end()
        self._buf = self._buf[inicio:]
        return frases

    def flush(self) -> list[str]:
        resto, self._buf = self._buf.strip(), ""
        return [resto] if resto else []


class AgenteLocal:
    def __init__(self, carta: Carta, transferencia: bool = False):
        self._carta = carta
        self._transferencia = transferencia
        self._tools = carta.tools_para_ollama(transferencia=transferencia)
        # Con el local cerrado solo se puede informar (nada de pedido)
        self._tools_cerrado = [t for t in self._tools if t["function"]["name"] in _TOOLS_LOCAL_CERRADO]
        self._system_prompt = self._construir_system_prompt()
        self.historial: list[dict] = []
        self.pedido_confirmado: dict | None = None
        self.carrito: list[dict] = []  # platos ya validados contra la carta: {nombre, talla, cantidad, precio}
        # Nº de mensajes del cliente cuando se le leyó el resumen (ver_pedido); None si el pedido cambió desde entonces
        self._resumen_visto_en: int | None = None
        self.telefono_cliente: str | None = None  # número de quien llama (lo pone la sesión telefónica)
        self.transferencia_solicitada: str | None = None  # motivo, si el modelo pidió pasar a una persona
        self._aviso_cerrado_dado = False
        self.tools_turno: list[dict] = []  # herramientas usadas en el último turno (para el registro de llamada)
        self.metricas_turno: dict = {}     # tiempos del LLM en el último turno (ver _acumular_metricas)
        self.metricas_saludo_s: float | None = None
        self._ultima_muletilla: str | None = None  # para no decir la misma dos veces seguidas
        # Recargo de envío con el que se leyó el último resumen a domicilio (None si aún no se sabe: depende de la zona)
        self._recargo_resumen: float | None = None
        # Hora para la que se leyó el último resumen (None = pedido para ya)
        self.programado: datetime | None = None
        self._reiniciar_reservas()

    def _reiniciar_reservas(self):
        # Mesa que consultar_mesa dijo libre: {cuando, personas, turno (nº de mensajes del cliente), clave}
        self._mesa_ofrecida: dict | None = None
        # Reservas del teléfono que devolvió mis_reservas (código en mayúsculas → reserva) y en qué turno
        self._reservas_cliente: dict[str, dict] = {}
        self._reservas_vistas_en: int | None = None
        self.reservas_hechas: list[dict] = []     # reservas guardadas en esta llamada
        self.reservas_anuladas: list[str] = []    # códigos anulados en esta llamada

    def _elegir_muletilla(self, opciones: list[str]) -> str:
        """Al azar, pero nunca la misma que la última que se dijo en la llamada (si hay otra donde elegir)."""
        candidatas = [m for m in opciones if m != self._ultima_muletilla] or list(opciones)
        self._ultima_muletilla = random.choice(candidatas)
        return self._ultima_muletilla

    def _construir_system_prompt(self) -> str:
        c = self._carta
        servicios = []
        if not c.restaurante.get("servicio_domicilio"):
            servicios.append("Este local NO hace reparto a domicilio ahora mismo: solo para recoger. No preguntes si es a domicilio; "
                             "si lo piden, dile que solo se puede recoger en el local.")
        if not c.recoger_activo:
            servicios.append("Este local NO admite pedidos para recoger ahora mismo: solo a domicilio.")
        return "\n".join([
            f"ESTÁS EN EL RESTAURANTE: {c.restaurante['nombre'].upper()}",
            "",
            c.agente["personalidad"],
            "",
            c.info_restaurante(),
            "",
            "PLATOS DE LA CARTA (nombres exactos; precios e ingredientes solo vía herramientas):",
            c.como_indice_nombres(),
            "",
            _flujo(self._transferencia, c.agente["nombre"], c.restaurante["nombre"], c.formas_pago_domicilio,
                   c.tiene_extras(), c.mitad_y_mitad, c.masas, c.permite_programar, c.tiempo_en_vivo,
                   c.antelacion_reserva if c.permite_reservar else None),
            *servicios,
        ])

    def _armar_system(self, cerrado: bool, solo_programado: bool = False) -> str:
        """System prompt del turno: base + aviso de local cerrado. Es igual en todos los turnos de la llamada, así el
        servidor del modelo reutiliza lo ya evaluado (system + historial) y solo procesa lo nuevo."""
        s = self._system_prompt
        if solo_programado:
            s += ("\n\nIMPORTANTE: EL LOCAL ESTÁ CERRADO AHORA MISMO, pero puedes dejar pedidos PROGRAMADOS para cuando esté abierto. "
                  "El saludo ya se lo ha dicho: no lo repitas. Si quiere pedir, pregúntale para qué día y hora lo quiere (cuándo abrimos: mira info_local). "
                  "No se puede pedir para ya: ver_pedido y confirmar_pedido necesitan hora y dia.")
        elif cerrado:
            s += ("\n\nIMPORTANTE: EL LOCAL ESTÁ CERRADO AHORA MISMO y el saludo ya se lo ha dicho (no lo repitas salvo que intente pedir). Puedes informar de la carta, precios y horarios; si no necesita nada más, despídete con amabilidad e invítale a llamar cuando abramos. "
                  "(mira info_local) y NO tomes ningún pedido aunque insista: no tienes herramientas para apuntarlo.")
            if self._carta.permite_reservar:
                s += " Lo que sí puedes es reservar mesa para cuando esté abierto (consultar_mesa y reservar_mesa)."
        return s

    def _mensajes(self, system: str, datos_pre: str | None) -> list[dict]:
        """Mensajes de una ronda. Los datos del pre-fetch van al FINAL del último mensaje del cliente, no en el system
        prompt: allí cambiaban el principio del prompt en cada turno y Ollama reevaluaba todo el historial
        (medido: 0,49 s por ronda frente a 0,17 s). Solo viajan en la petición: el historial guarda lo que dijo el cliente."""
        mensajes = [{"role": "system", "content": system}] + self.historial
        if datos_pre and mensajes[-1].get("role") == "user":
            mensajes[-1] = {**mensajes[-1], "content": (
                f"{mensajes[-1].get('content') or ''}\n\n"
                "[INFORMACIÓN TÉCNICA DE APOYO añadida por el sistema; el cliente NO ha dicho esto. "
                "No la leas tal cual, úsala para responder de forma humana:\n" + datos_pre + "]")}
        return mensajes

    # ── Pre-fetch proactivo ────────────────────────────────────────────────

    def _n_mensajes_cliente(self) -> int:
        return sum(1 for m in self.historial if m.get("role") == "user")

    def _resumen_aceptado(self) -> bool:
        """¿Ha dicho el cliente que sí tras oír el resumen? Su primera respuesta debe ser un sí sin reservas
        ("sí, pero quita la bebida" no vale) y nada de lo que diga después puede corregirlo."""
        clientes = [m.get("content") or "" for m in self.historial if m.get("role") == "user"]
        posteriores = clientes[self._resumen_visto_en:]
        # Vale cualquier sí posterior al resumen (puede haber charla intermedia: "una pregunta", ruido del STT...)
        # siempre que después no venga una corrección o un "no". Si el pedido cambia, el resumen se invalida solo.
        for i, texto in enumerate(posteriores):
            if _es_aceptacion(texto) and not any(_es_rechazo(t) for t in posteriores[i + 1:]):
                return True
        return False

    def _es_primer_turno(self) -> bool:
        return self._n_mensajes_cliente() == 1

    def _pre_fetch_datos(self, mensaje: str) -> str | None:
        """
        Detecta platos y categorías mencionados en el mensaje del usuario,
        llama las tools correspondientes y devuelve los datos formateados.
        Los logs aparecen con ⚡ para distinguirlos de los tool calls del modelo.
        """
        mensaje_lower = mensaje.lower()
        resultados: list[tuple[str, str, str]] = []  # (label, args_str, resultado)
        buscados: set[str] = set()

        # 0. Horario y estado del local: al empezar la llamada y cuando pregunten por ello
        if self._es_primer_turno() or _RE_PREGUNTA_LOCAL.search(_sin_acentos(mensaje)):
            resultado = self._carta.info_local()
            resultados.append(("info_local", "", resultado))
            _log_tool("[auto]", "info_local", "", resultado)

        # 0b. Preguntas de filtro ("qué pizzas sin carne", "cuáles llevan pollo"): el modelo contestaba de memoria
        filtrada = False
        consulta = _consulta_ingredientes(mensaje)
        if consulta:
            con, sin = consulta
            cat = next((c["categoria"] for c in self._carta._categorias if c["categoria"].lower().rstrip("s") in mensaje_lower), "")
            resultado = self._carta.buscar_por_ingrediente(con, sin, cat)
            if not resultado.startswith("No hay"):
                filtrada = True
                args_str = f"con={con!r}, sin={sin!r}, categoria={cat!r}"
                resultados.append(("buscar_por_ingrediente", args_str, resultado))
                _log_tool("[auto]", "buscar_por_ingrediente", args_str, resultado)

        # 1. Categorías mencionadas explícitamente (singular o plural: "pizza" casa con "Pizzas")
        for cat in ([] if filtrada else self._carta._categorias):  # si ya hay resultado filtrado, no volcar la categoría entera
            cat_lower = cat["categoria"].lower()
            raiz = cat_lower.rstrip("s")
            if (cat_lower in mensaje_lower or raiz in mensaje_lower) and cat_lower not in buscados:
                buscados.add(cat_lower)
                # Solo nombres: el detalle (precios, ingredientes) se carga por plato cuando lo pidan
                nombres = [p["nombre"] for p in cat["platos"] if p.get("disponible", True)]
                resultado = (f"{cat['categoria']}: {', '.join(nombres)}\n"
                             "(Solo nombres. Para precios o ingredientes de un plato concreto, usa buscar_plato.)")
                resultados.append(("consultar_categoria", f"'{cat['categoria']}'", resultado))
                _log_tool("[auto]", "consultar_categoria", f"'{cat['categoria']}'", resultado)

        # 2. Platos por coincidencia exacta de nombre
        # (si el nombre existe en varias secciones y el cliente no dijo cuál, buscar_plato lo avisa)
        palabras_msg = " " + " ".join(re.findall(r"[a-z0-9]+", _sin_acentos(mensaje))) + " "
        for nombre_lower, plato in self._carta._indice.items():
            if nombre_lower in mensaje_lower and nombre_lower not in buscados:
                buscados.add(nombre_lower)
                resultado = (self._carta._formatear_plato(plato)
                             if self._seccion_dicha(palabras_msg, nombre_lower) else self._carta.buscar_plato(plato["nombre"]))
                resultados.append(("buscar_plato", f"'{plato['nombre']}'", resultado))
                _log_tool("[auto]", "buscar_plato", f"'{plato['nombre']}'", resultado)

        # 2b. Platos nombrados sin su sección ("una Detroit" → Hamburguesa Detroit), buscando en todas las secciones.
        # Se quita antes lo que ya casó con un nombre completo, y lo que va tras "con/sin/de" (es un ingrediente).
        resto = " " + " ".join(re.findall(r"[a-z0-9]+", _sin_acentos(mensaje))) + " "
        for nombre_lower in buscados:
            resto = resto.replace(" " + " ".join(re.findall(r"[a-z0-9]+", _sin_acentos(nombre_lower))) + " ", " | ")
        resto = re.sub(r" (?:con|sin|de|extra) \w+", " |", resto)  # "con pollo", "una de pollo": ingrediente, no plato
        cortos_vistos: set[str] = set()
        for corto in ([] if filtrada else self._carta.nombres_cortos()):
            if len(corto) < 4 or f" {corto} " not in resto:
                continue
            cortos_vistos.add(corto)
            self._prefetch_busqueda(corto, buscados, resultados)

        # 3. Platos por similitud fuzzy sobre cada palabra del mensaje (maneja errores STT)
        # Las tallas ("mediana", "familiar") no son platos: "mediana" casaba con "Mexicana"
        tallas = {k.lower() for cat in self._carta._categorias for p in cat["platos"] for k in p["precios"]}
        tokens = [t for t in re.split(r"\W+", mensaje_lower) if len(t) > 3 and t not in tallas]
        # Nombres cortos de una palabra ("detroit"), para errores de escucha ("detroi") sin decir la sección
        cortos_1 = [c for c in self._carta.nombres_cortos() if " " not in c and len(c) >= 4]
        for token in ([] if filtrada else tokens):
            if f" {_sin_acentos(token)} " not in resto:
                continue
            corto, ratio = max(((c, SequenceMatcher(None, _sin_acentos(token), c).ratio()) for c in cortos_1),
                               key=lambda x: x[1], default=("", 0.0))
            if ratio >= 0.85 and corto not in cortos_vistos and corto not in self._carta._indice:
                cortos_vistos.add(corto)
                self._prefetch_busqueda(corto, buscados, resultados, token)

        for token in tokens:
            mejor_ratio = 0.0
            mejor_plato = None
            for nombre_lower, plato in self._carta._indice.items():
                ratio = SequenceMatcher(None, token, nombre_lower).ratio()
                if ratio > mejor_ratio:
                    mejor_ratio = ratio
                    mejor_plato = plato
            if mejor_plato and mejor_ratio >= _FUZZY_THRESHOLD:
                clave = mejor_plato["nombre"].lower()
                if clave not in buscados:
                    buscados.add(clave)
                    resultado = self._carta.buscar_plato(mejor_plato["nombre"])
                    resultados.append(("buscar_plato", f"'{mejor_plato['nombre']}' (≈{token})", resultado))
                    _log_tool("[auto]", "buscar_plato", f"'{mejor_plato['nombre']}' (≈{token})", resultado)

        if not resultados:
            return None

        bloques = [f"[{label}({args})]:\n{r}" for label, args, r in resultados]
        return "\n\n".join(bloques)

    def _seccion_dicha(self, palabras_msg: str, nombre_lower: str) -> bool:
        """¿El cliente dijo la sección justo antes del nombre? ("pizza barbacoa", "una hamburguesa de pollo")"""
        nombre = " ".join(re.findall(r"[a-z0-9]+", _sin_acentos(nombre_lower)))
        m = re.search(rf"(\w+)(?: de)? {re.escape(nombre)} ", palabras_msg)
        secciones = self._carta.palabras_seccion()
        return bool(m) and (m.group(1) in secciones or m.group(1).rstrip("s") in secciones)

    def _prefetch_busqueda(self, corto: str, buscados: set[str], resultados: list, token: str | None = None):
        """Busca en todas las secciones un nombre dicho sin su sección y añade el resultado a los datos de apoyo."""
        b = self._carta.busqueda(corto)
        implicados = [p["nombre"].lower() for p in [b["plato"], *b["tambien"], *b["ambiguos"]] if p]
        if not implicados or all(n in buscados for n in implicados):
            return
        buscados.update(implicados)
        args_str = f"'{corto}'" + (f" (≈{token})" if token else "")
        resultado = self._carta.buscar_plato(corto)
        resultados.append(("buscar_plato", args_str, resultado))
        _log_tool("[auto]", "buscar_plato", args_str, resultado)

    # ── Chat principal ────────────────────────────────────────────────────

    def chat(self, mensaje_usuario: str) -> str:
        return " ".join(self.chat_stream(mensaje_usuario))

    def chat_stream(self, mensaje_usuario: str, cancelar: threading.Event | None = None) -> Iterator[str]:
        """
        Genera la respuesta frase a frase según las produce el modelo (para empezar a hablar antes).
        Las rondas de tools no se hablan: solo el texto que el modelo escribe. `cancelar` corta la generación.
        """
        self.historial.append({"role": "user", "content": mensaje_usuario})
        self.tools_turno = []
        self.metricas_turno = {"llm_rondas": 0, "llm_http_s": 0.0, "llm_tokens_prompt": 0, "llm_tokens_salida": 0,
                               "tools_s": 0.0}
        self._aviso_cerrado_dado = False

        # Carta en vivo (SaaS): producto agotado, sección o reparto cerrados hace un momento. Con carta JSON no hace nada
        self._carta.refrescar()

        # Pre-fetch proactivo: detectamos qué menciona el usuario y cargamos los datos exactos
        t_pre = time.perf_counter()
        datos_pre = self._pre_fetch_datos(mensaje_usuario)
        self.metricas_turno["prefetch_s"] = time.perf_counter() - t_pre

        # Local cerrado: no es una sugerencia al modelo, se le quitan las herramientas para tomar pedidos
        sin_abrir = self._carta.esta_abierto() is False
        solo_programado = sin_abrir and self._carta.permite_programar   # cerrado ahora, pero se puede dejar programado
        cerrado = sin_abrir and not solo_programado
        tools = self._tools_cerrado if cerrado else self._tools
        system_turno = self._armar_system(cerrado, solo_programado)

        hablado = False
        muletilla_dicha = False  # a lo sumo una por turno; no cuenta como respuesta (hablado)
        t_ultima_voz = time.perf_counter()   # última vez que se entregó algo para decir (para el aviso de espera)
        avisos_espera = 0

        # El cliente ha nombrado platos: muletilla inmediata mientras el modelo piensa
        if datos_pre and "[buscar_plato(" in datos_pre and not cerrado:
            muletilla_dicha = True
            t_ultima_voz = time.perf_counter()
            yield self._elegir_muletilla(_MULETILLAS_PLATOS)

        for _ in range(MAX_TOOL_ROUNDS):
            mensajes = self._mensajes(system_turno, datos_pre)
            ronda = llm.Ronda()
            divisor = _DivisorFrases()

            for texto in llm.stream_chat(mensajes, tools, cancelar, ronda):
                if ronda.herramienta and not hablado and not muletilla_dicha:
                    muletilla_dicha = True
                    t_ultima_voz = time.perf_counter()
                    yield self._elegir_muletilla(_muletillas_de(ronda.herramienta))
                for frase in divisor.add(texto):
                    limpia = self._sin_mentiras_si_cerrado(_limpiar(frase) or frase.strip(), cerrado)
                    if limpia:
                        hablado = True
                        t_ultima_voz = time.perf_counter()
                        yield limpia
                # "" de latido mientras el servidor no contesta: si la espera se alarga, se avisa al cliente
                if (not texto and config.LLM_AVISO_ESPERA_S > 0 and avisos_espera < _MAX_AVISOS_ESPERA
                        and time.perf_counter() - t_ultima_voz >= config.LLM_AVISO_ESPERA_S
                        and not (cancelar is not None and cancelar.is_set())):
                    avisos_espera += 1
                    t_ultima_voz = time.perf_counter()
                    self.metricas_turno["avisos_espera"] = avisos_espera
                    yield self._elegir_muletilla(_MULETILLAS_ESPERA)
            contenido, tool_calls = ronda.contenido, ronda.tool_calls
            self._acumular_metricas(ronda)
            if ronda.cancelada:
                if contenido.strip():  # que el modelo sepa que su frase quedó cortada
                    self.historial.append({"role": "assistant", "content": contenido.strip() + "…"})
                return

            for frase in divisor.flush():
                limpia = self._sin_mentiras_si_cerrado(_limpiar(frase) or frase.strip(), cerrado)
                if limpia:
                    hablado = True
                    yield limpia

            if cerrado and self._aviso_cerrado_dado:  # que el historial no conserve la confirmación falsa
                contenido = self._mensaje_cerrado()
            if not tool_calls:
                self.historial.append({"role": "assistant", "content": contenido})
                if not hablado:
                    yield self._forzar_respuesta_texto()
                return

            # El modelo llama tools explícitamente
            self.historial.append({"role": "assistant", "content": contenido, "tool_calls": tool_calls})

            for tc in tool_calls:
                fn = tc.get("function", {})
                nombre = fn.get("name", "")
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}

                args_str = ", ".join(f"{k}={repr(v)}" for k, v in args.items()) if args else ""
                t_tool = time.perf_counter()
                resultado = self._ejecutar_tool(nombre, args)
                self.metricas_turno["tools_s"] += time.perf_counter() - t_tool
                _log_tool(" [tool]", nombre, args_str, resultado)
                self.tools_turno.append({"nombre": nombre, "args": args, "resultado": resultado})
                self.historial.append({"role": "tool", "tool_name": nombre, "content": resultado})

            # Tras las tools del modelo ya no se añaden los datos de apoyo (el último mensaje es el resultado de la tool)
            datos_pre = None

        yield self._forzar_respuesta_texto()

    def _acumular_metricas(self, ronda: "llm.Ronda"):
        """Suma los tiempos de cada ronda del turno. ttft = espera hasta el primer token de la PRIMERA ronda."""
        m, r = self.metricas_turno, ronda.metricas
        m["llm_rondas"] += 1
        m["llm_http_s"] += r.get("http_total_s") or 0.0
        m["llm_tokens_prompt"] += r.get("tokens_prompt") or 0
        m["llm_tokens_salida"] += r.get("tokens_salida") or 0
        if m["llm_rondas"] == 1:
            m["llm_ttft_s"] = r.get("ttft_s")
            m["llm_cabeceras_s"] = r.get("cabeceras_s")
            m["llm_tok_s"] = r.get("tok_s")
            m["llm_carga_modelo_s"] = r.get("carga_modelo_s")
        # Solo números: registro_llamada redondea todos los tiempos_s
        if (r.get("intentos") or 1) > 1:   # la nube no contestó a tiempo y se lanzaron más peticiones
            m["llm_intentos_extra"] = m.get("llm_intentos_extra", 0) + r["intentos"] - 1
            m["llm_espera_cabeceras_max_s"] = max(m.get("llm_espera_cabeceras_max_s", 0.0), r.get("cabeceras_s") or 0.0)
        if r.get("origen") == "local":     # contestó el Ollama de respaldo
            m["llm_rondas_respaldo"] = m.get("llm_rondas_respaldo", 0) + 1

    def _mensaje_cerrado(self) -> str:
        prox = self._carta._proxima_apertura(self._carta._ahora()) if self._carta._horario else None
        return "Lo siento, ahora mismo estamos cerrados y no puedo tomar pedidos." + (f" Abrimos {prox}." if prox else "")

    def _sin_mentiras_si_cerrado(self, frase: str, cerrado: bool) -> str:
        """Con el local cerrado no hay herramientas para apuntar nada: si el modelo dice que anota o confirma el pedido,
        se sustituye por el aviso de cerrado (una sola vez por turno)."""
        if not cerrado or not _RE_FALSA_CONFIRMACION.search(_sin_acentos(frase)):
            return frase
        if self._aviso_cerrado_dado:
            return ""
        self._aviso_cerrado_dado = True
        return self._mensaje_cerrado()

    def _ejecutar_tool(self, nombre: str, args: dict) -> str:
        if nombre == "confirmar_pedido":
            return self._registrar_pedido(args)
        if nombre == "agregar_al_pedido":
            return self._agregar(args)
        if nombre == "quitar_del_pedido":
            return self._quitar(args)
        if nombre == "ver_pedido":
            tipo = args.get("tipo_pedido")
            tipo = tipo if tipo in ("domicilio", "recoger") else None
            recargo = None
            self._recargo_resumen = None
            self.programado = None
            if tipo == "domicilio" and self._carta.recargo_por_zona and self.carrito:
                direccion = (args.get("direccion") or "").strip()
                if not direccion:   # sin dirección no hay zona: ni recargo ni total fiables
                    return ("Falta la dirección: el recargo y el pedido mínimo dependen de la zona. Pídesela al cliente y vuelve a "
                            "llamar a ver_pedido con direccion antes de decirle ningún total.")
                recargo, error = self._entrega(direccion, args.get("codigo_postal") or "")
                if error:
                    return error
                self._recargo_resumen = recargo
            cuando = None
            if self._carta.permite_programar:
                hora = args.get("hora")
                if not hora and self._carta.esta_abierto() is False:
                    return ("El local está cerrado ahora: solo se pueden dejar pedidos programados. Pregúntale al cliente para qué día "
                            "y hora lo quiere y vuelve a llamar a ver_pedido con hora y dia.")
                if hora:
                    ahora = self._carta._ahora()
                    cuando, error = _fecha_programada(args.get("dia"), hora, ahora)
                    if not error and self.carrito:
                        valido = self._carta.validar_programado(self._pedido_para_validar(tipo, args), cuando)
                        error = None if valido["ok"] else valido["aviso"]
                    if error:
                        return "No se puede programar así: " + error
                    self.programado = cuando
            if self.carrito:
                self._resumen_visto_en = self._n_mensajes_cliente()
            return self._resumen_carrito(tipo, recargo)
        if nombre == "pasar_a_persona":
            return self._pedir_transferencia(args.get("motivo") or "")
        if nombre in ("consultar_mesa", "reservar_mesa", "mis_reservas", "cancelar_reserva", "cambiar_reserva"):
            if not self._carta.permite_reservar:
                return "Este local no admite reservas de mesa ahora mismo. Díselo al cliente."
            return getattr(self, "_" + nombre)(args)
        return self._carta.ejecutar_tool(nombre, args)

    # ── Reservas de mesa ──

    def _aceptado_desde(self, turno: int) -> bool:
        """¿Ha dicho el cliente que sí después del turno `turno` (sin corregirse después)?"""
        clientes = [m.get("content") or "" for m in self.historial if m.get("role") == "user"][turno:]
        return any(_es_aceptacion(t) and not any(_es_rechazo(x) for x in clientes[i + 1:]) for i, t in enumerate(clientes))

    @staticmethod
    def _personas(args: dict) -> tuple[int | None, str | None]:
        try:
            n = int(args.get("personas") or 0)
        except (TypeError, ValueError):
            n = 0
        return (n, None) if n >= 1 else (None, "Falta cuántas personas sois: pregúntaselo al cliente.")

    def _consultar_mesa(self, args: dict) -> str:
        personas, error = self._personas(args)
        if error:
            return error
        ahora = self._carta._ahora()
        if args.get("hora"):
            cuando, error = _fecha_programada(args.get("dia"), args["hora"], ahora)
            if error:
                return "No se puede reservar así: " + error
            libre, texto = self._carta.consultar_mesa(cuando.date(), personas, cuando.timetz().replace(tzinfo=None))
            self._mesa_ofrecida = None
            if libre:
                self._mesa_ofrecida = {"cuando": cuando, "personas": personas, "turno": self._n_mensajes_cliente(),
                                       "clave": f"reserva-{uuid.uuid4()}"}
            return texto
        fecha, error = _fecha_dia(args.get("dia"), ahora)
        if error:
            return "No se puede reservar así: " + error
        return self._carta.consultar_mesa(fecha, personas, None)[1]

    def _reservar_mesa(self, args: dict) -> str:
        personas, error = self._personas(args)
        if error:
            return error
        cuando, error = _fecha_programada(args.get("dia"), args.get("hora"), self._carta._ahora())
        if error:
            return "No se puede reservar así: " + error
        o = self._mesa_ofrecida
        if not o or o["cuando"] != cuando or o["personas"] != personas:
            return ("Antes de reservar llama a consultar_mesa con estas personas, día y hora, díselo al cliente y espera a que "
                    "diga que sí.")
        nombre = str(args.get("nombre_cliente") or "").strip()
        if not nombre:
            return "Falta el nombre: pregúntaselo al cliente antes de reservar."
        telefono = self.telefono_cliente or str(args.get("telefono") or "").strip()
        if not telefono:
            return "Falta un teléfono de contacto: pregúntaselo al cliente."
        if not self._aceptado_desde(o["turno"]):
            return ("Todavía no ha confirmado: dile el día, la hora y las personas, pregúntale si te confirma la reserva y "
                    "llama a reservar_mesa solo cuando diga que sí.")
        reserva, texto = self._carta.reservar_mesa(nombre, telefono, cuando, personas, str(args.get("notas") or "").strip(),
                                                   o["clave"])
        if reserva:
            self.reservas_hechas.append(reserva)
            self._mesa_ofrecida = None
        return texto

    def _mis_reservas(self, args: dict) -> str:
        if not self.telefono_cliente:
            return ("No veo el número desde el que llama, así que no puedo buscar sus reservas. Ofrécele pasar con una persona "
                    "o, si tiene el código de reserva, que la consulte en la web.")
        lista, texto = self._carta.reservas_de(self.telefono_cliente)
        self._reservas_cliente = {str(x.get("code") or "").upper(): x for x in lista if x.get("code")}
        self._reservas_vistas_en = self._n_mensajes_cliente()
        if len(lista) == 1:
            texto += "\nSi quiere anularla, confírmalo con él antes de llamar a cancelar_reserva."
        return texto

    def _reserva_del_cliente(self, args: dict) -> tuple[str | None, str | None]:
        """(código de una reserva que devolvió mis_reservas, error)."""
        codigo = str(args.get("codigo") or "").strip().upper()
        if self._reservas_vistas_en is None:
            return None, "Primero llama a mis_reservas para ver sus reservas."
        if not codigo and len(self._reservas_cliente) == 1:
            codigo = next(iter(self._reservas_cliente))
        if codigo not in self._reservas_cliente:
            return None, ("Ese código no es de ninguna reserva de este teléfono. Usa uno de los que devolvió mis_reservas."
                          if self._reservas_cliente else "Este teléfono no tiene reservas.")
        return codigo, None

    def _cambiar_reserva(self, args: dict) -> str:
        codigo, error = self._reserva_del_cliente(args)
        if error:
            return error
        actual = datetime.fromisoformat(self._reservas_cliente[codigo]["reservedAt"])
        ahora = self._carta._ahora()
        cuando = None
        if args.get("hora") or args.get("dia"):
            dia = args.get("dia") or actual.date().isoformat()
            cuando, error = _fecha_programada(dia, args.get("hora") or actual.strftime("%H:%M"), ahora)
            if error:
                return "No se puede cambiar así: " + error
        personas = None
        if args.get("personas"):
            personas, error = self._personas(args)
            if error:
                return error
        if not cuando and not personas:
            return "Indica qué cambia: dia y hora nuevos, o personas."
        if not self._aceptado_desde(self._reservas_vistas_en):
            return ("Todavía no ha confirmado: dile cómo queda la reserva (día, hora y personas) y llama a cambiar_reserva "
                    "solo cuando diga que sí.")
        cambio, texto = self._carta.cambiar_reserva(codigo, cuando, personas)
        if cambio:
            self.reservas_hechas.append({**cambio, "cambio": True})
            self._reservas_cliente[codigo] = {**self._reservas_cliente[codigo],
                                              "reservedAt": cambio["cuando"], "partySize": cambio["personas"]}
        return texto

    def _cancelar_reserva(self, args: dict) -> str:
        codigo, error = self._reserva_del_cliente(args)
        if error:
            return error
        if not self._aceptado_desde(self._reservas_vistas_en):
            return ("Todavía no ha confirmado: dile qué reserva vas a anular (día, hora y personas) y llama a cancelar_reserva "
                    "solo cuando diga que sí.")
        ok, texto = self._carta.cancelar_reserva(codigo)
        if ok:
            self._reservas_cliente.pop(codigo, None)
            self.reservas_anuladas.append(codigo)
        return texto

    # ── Pedido guardado en el servidor (el modelo no lo lleva de memoria) ──

    def _entrega(self, direccion: str, codigo_postal: str = "") -> tuple[float | None, str | None]:
        """(recargo, error) de llevar el pedido a esa dirección: zona de reparto, pedido mínimo y envío gratis."""
        zona = self._carta.zona_entrega(direccion, codigo_postal)
        if not zona["ok"]:
            return None, zona["aviso"]
        subtotal = self._carta.totales(self.carrito)["subtotal"]
        if zona["minimo"] and subtotal < zona["minimo"]:
            return None, (f"El pedido mínimo a domicilio en esa zona es {_euros(zona['minimo'])} y el pedido suma {_euros(subtotal)}. "
                          "Díselo al cliente y pregúntale si quiere añadir algo o prefiere recogerlo en el local.")
        gratis = zona["gratis_desde"] and subtotal >= zona["gratis_desde"]
        return (0.0 if gratis else zona["recargo"]), None

    def _pedido_para_validar(self, tipo: str | None, args: dict) -> dict:
        """Pedido provisional para preguntar al sistema si se puede programar (aún no se conocen todos los datos)."""
        return {"tipo_pedido": tipo or "recoger", "nombre_cliente": "", "telefono": self.telefono_cliente,
                "direccion": args.get("direccion"), "codigo_postal": args.get("codigo_postal"),
                "items": [dict(i) for i in self.carrito], "forma_pago": None, "notas": ""}

    def _resumen_carrito(self, tipo_pedido: str | None = None, recargo: float | None = None) -> str:
        if not self.carrito:
            return "El pedido está vacío."
        t = self._carta.totales(self.carrito, tipo_pedido, recargo)
        partes = ["Pedido actual:"] + [f"  {l}" for l in t["lineas"]]
        if t["recargo"]:
            partes.append(f"  Recargo de domicilio: {_euros(t['recargo'])}")
        if self.programado:
            partes.append(f"PEDIDO PROGRAMADO para {_texto_cuando(self.programado, self._carta._ahora())}")
        partes.append(f"TOTAL: {_euros(t['total'])}")
        if tipo_pedido is None and self._carta.recargo_domicilio:
            partes.append(f"(Si es a domicilio se suman {_euros(self._carta.recargo_domicilio)} de recargo.)")
        return "\n".join(partes)

    def _agregar(self, args: dict) -> str:
        pedido = args.get("nombre") or ""
        resuelto, error = self._carta.resolver_item({
            "nombre": pedido, "talla": args.get("talla"), "cantidad": args.get("cantidad") or 1,
            "extras": _como_lista(args.get("extras")), "sin": _como_lista(args.get("sin")),
            "mitad": args.get("mitad_con"), "masa": args.get("masa"),
        })
        if error:
            return f"NO añadido: {error.rstrip('.')}. Pregunta al cliente."
        for item in self.carrito:
            if _clave_item(item) == _clave_item(resuelto):
                item["cantidad"] += resuelto["cantidad"]
                break
        else:
            self.carrito.append(resuelto)
        self._resumen_visto_en = None

        texto = f"Añadido: {resuelto['cantidad']}x {descripcion_item(resuelto)} a {_euros(precio_unitario(resuelto))}.\n"
        otros = [p["nombre"] for p in self._carta.busqueda(pedido, resuelto["talla"])["tambien"]]
        if otros:
            texto += (f"OJO: con ese nombre también hay {' o '.join(otros[:4])}. Si el cliente no dijo de qué sección "
                      "lo quería, confírmalo con él.\n")
        elif (SequenceMatcher(None, pedido.lower(), resuelto["nombre"].lower()).ratio() < 0.85
              and _sin_acentos(pedido).strip() not in _sin_acentos(resuelto["nombre"])):  # "detroit" → "Hamburguesa Detroit" es correcto
            texto += f"OJO: has pedido «{pedido}» y he añadido «{resuelto['nombre']}». Confírmalo con el cliente.\n"
        return (texto + self._resumen_carrito()
                + "\nAhora pregunta al cliente si quiere algo más. NO le pidas aún el nombre ni si es para recoger o a domicilio.")

    def _quitar(self, args: dict) -> str:
        nombre, talla = _sin_acentos(args.get("nombre") or ""), _sin_acentos(args.get("talla") or "")
        candidatos = [i for i in self.carrito
                      if nombre in _sin_acentos(i["nombre"])
                      or SequenceMatcher(None, nombre, _sin_acentos(i["nombre"])).ratio() >= 0.6]
        if talla:
            candidatos = [i for i in candidatos if _sin_acentos(i["talla"]) == talla] or candidatos
        if not candidatos:
            return "Ese plato no está en el pedido.\n" + self._resumen_carrito()
        if len(candidatos) > 1:
            opciones = ", ".join(descripcion_item(i) for i in candidatos)
            return f"Hay varios que encajan: {opciones}. Pregunta cuál quiere quitar (indica el tamaño)."

        item = candidatos[0]
        try:
            cantidad = int(args["cantidad"]) if args.get("cantidad") is not None else None
        except (TypeError, ValueError):
            cantidad = None
        self._resumen_visto_en = None
        if cantidad is None or cantidad >= item["cantidad"]:
            self.carrito.remove(item)
            texto = f"Quitado: {item['nombre']} ({item['talla']}).\n"
        else:
            item["cantidad"] -= cantidad
            texto = f"Quitadas {cantidad} unidades de {item['nombre']} ({item['talla']}); quedan {item['cantidad']}.\n"
        return texto + self._resumen_carrito()

    def _pedir_transferencia(self, motivo: str) -> str:
        if not self._transferencia:
            return "No se puede pasar la llamada a una persona ahora: atiende tú al cliente."
        self.transferencia_solicitada = motivo or "sin motivo indicado"
        return "Transferencia en curso. Dile al cliente, en una sola frase, que le pasas con una persona, y despídete."

    def _texto_cliente(self) -> str:
        """Todo lo que ha dicho el cliente, en minúsculas y sin acentos."""
        return _sin_acentos(" ".join(m.get("content") or "" for m in self.historial if m.get("role") == "user"))

    def _registrar_pedido(self, args: dict) -> str:
        """Valida el pedido contra la carta; precios y tallas salen de la carta, no del modelo."""
        if self.pedido_confirmado:   # con el SaaS un segundo intento crearía otra comanda
            return (f"El pedido ya está registrado (total {_euros(self.pedido_confirmado['total'])}). "
                    "No lo vuelvas a confirmar: despídete del cliente.")
        if self._carta.esta_abierto() is False and not (self._carta.permite_programar and self.programado):
            if self._carta.permite_programar:
                return ("ERROR: pedido NO registrado. El local está cerrado ahora mismo: solo se puede dejar programado. Pregunta al "
                        "cliente para qué día y hora lo quiere, llama a ver_pedido con hora y dia y espera a que lo acepte.")
            return ("ERROR: pedido NO registrado. El local está cerrado ahora mismo. Díselo al cliente e indícale cuándo abrimos "
                    "(info_local). No insistas con confirmar_pedido.")

        errores: list[str] = []

        texto_cliente = self._texto_cliente()

        if self._carta.permite_programar:   # la hora tiene que ser la que se le leyó en el resumen
            if args.get("hora"):
                cuando, error = _fecha_programada(args.get("dia"), args["hora"], self._carta._ahora())
                if error:
                    errores.append(error)
                elif cuando != self.programado:
                    errores.append("la hora no coincide con la del resumen: llama a ver_pedido con hora y dia, léeselo y espera a que lo acepte")
            elif self.programado:
                errores.append(f"el resumen era para {_texto_cuando(self.programado, self._carta._ahora())}: llama otra vez a "
                               "confirmar_pedido con hora y dia (o a ver_pedido sin hora si ya no lo quiere programado)")

        tipo = args.get("tipo_pedido")
        if tipo not in ("domicilio", "recoger"):
            errores.append("tipo_pedido debe ser 'domicilio' o 'recoger'")
        elif _ultimo_tipo(texto_cliente) is None:
            errores.append("el cliente no ha dicho si es para recoger o a domicilio: pregúntaselo y espera su respuesta, no lo supongas")
        elif _ultimo_tipo(texto_cliente) != tipo:
            errores.append(f"el cliente pidió '{_ultimo_tipo(texto_cliente)}' y tú has puesto '{tipo}': confírmalo con él")
        if tipo == "domicilio" and not self._carta.restaurante.get("servicio_domicilio"):
            errores.append("este local no hace reparto a domicilio ahora mismo: ofrécele recogerlo en el local")
        elif tipo == "recoger" and not self._carta.recoger_activo:
            errores.append("este local no admite pedidos para recoger ahora mismo: ofrécele que se lo llevemos a domicilio")

        nombre_cliente = (args.get("nombre_cliente") or "").strip()
        if not nombre_cliente or nombre_cliente.lower().strip(" .") in _NOMBRES_INVALIDOS:
            errores.append("el cliente todavía no ha dicho su nombre: pregúntaselo, no lo inventes")
        elif not _nombre_dicho(nombre_cliente, texto_cliente):
            errores.append(f"el cliente no ha dicho el nombre '{nombre_cliente}': pregúntale cómo se llama, no lo supongas")

        direccion = (args.get("direccion") or "").strip()
        if tipo == "domicilio" and not direccion:
            errores.append("falta la dirección de entrega")
        elif tipo == "domicilio" and not _direccion_dicha(direccion, texto_cliente):
            errores.append(f"el cliente no ha dicho la dirección '{direccion}': pídesela y repítesela, no la supongas")

        forma_pago, paga_con = None, None
        if tipo == "domicilio":
            forma_pago = _sin_acentos(args.get("forma_pago") or "").strip()
            opciones = self._carta.formas_pago_domicilio
            if not forma_pago:
                errores.append(f"falta la forma de pago: pregunta si paga en {' o '.join(opciones)}")
            elif forma_pago not in opciones:
                errores.append(f"forma de pago '{forma_pago}' no admitida; solo {' o '.join(opciones)}")
            elif not _ultimo_pago(forma_pago, texto_cliente):
                errores.append(f"el cliente no ha dicho que pague con {forma_pago}: pregúntaselo, no lo supongas")
            if forma_pago == "efectivo" and args.get("paga_con") not in (None, ""):
                try:
                    paga_con = round(float(str(args["paga_con"]).replace(",", ".")), 2)
                except ValueError:
                    errores.append("paga_con no es un importe válido")

        items = [dict(i) for i in self.carrito]  # los platos salen del pedido guardado, no de lo que diga el modelo
        if items and tipo in ("domicilio", "recoger"):
            errores.extend(self._carta.validar_tipo(items, tipo))   # secciones que solo valen para un tipo de pedido
        if not items:
            errores.append("el pedido está vacío: añade los platos con agregar_al_pedido")
        elif self._resumen_visto_en is None:
            errores.append("antes de confirmar llama a ver_pedido (con el tipo de pedido), dile al cliente el resumen y el total, "
                           "y espera a que lo acepte")
        elif not self._resumen_aceptado():
            errores.append("el cliente todavía no ha aceptado el resumen: léeselo (con el total), pregúntale si está todo bien "
                           "y espera a que diga que sí")

        if errores:
            return (
                "ERROR: pedido NO registrado. " + "; ".join(errores)
                + ". Pregunta al cliente lo que falte y vuelve a llamar a confirmar_pedido."
            )

        recargo = None
        codigo_postal = str(args.get("codigo_postal") or "").strip()
        if tipo == "domicilio" and self._carta.recargo_por_zona:
            recargo, error = self._entrega(direccion, codigo_postal)
            if error:
                return "ERROR: pedido NO registrado. " + error
            if self._recargo_resumen is None or abs(recargo - self._recargo_resumen) > 0.001:
                self._resumen_visto_en = None
                return (f"ERROR: pedido NO registrado. El recargo de envío a esa dirección es {_euros(recargo)} y el resumen no lo "
                        "incluía así: llama a ver_pedido con tipo_pedido y direccion, dile el total correcto y espera a que lo acepte.")
        t = self._carta.totales(items, tipo, recargo)
        if paga_con is not None and paga_con < t["total"]:
            return (f"ERROR: pedido NO registrado. Paga con {_euros(paga_con)} pero el total es {_euros(t['total'])}: "
                    "pregunta con qué billete paga. Vuelve a llamar a confirmar_pedido.")
        for it in items:  # precio de una unidad con extras (base + extras), para ticket y cocina
            it["precio_unitario"] = round(precio_unitario(it), 2)
        pedido = {
            "tipo_pedido": tipo,
            "nombre_cliente": nombre_cliente,
            "telefono": self.telefono_cliente or str(args.get("telefono") or "").strip() or None,
            "direccion": direccion if tipo == "domicilio" else None,
            "codigo_postal": codigo_postal if tipo == "domicilio" and codigo_postal else None,
            "forma_pago": forma_pago,
            "paga_con": paga_con,
            "programado": self.programado.replace(tzinfo=None).isoformat(timespec="seconds") if self.programado else None,
            "items": items,
            "subtotal": round(t["subtotal"], 2),
            "recargo_domicilio": round(t["recargo"], 2),
            "total": round(t["total"], 2),
            "notas": args.get("notas") or "",
        }
        envio = self._carta.enviar_pedido(pedido)   # SaaS: crea la comanda ahora, para poder avisar al cliente si la rechaza
        if envio and envio.get("error"):
            self._resumen_visto_en = None   # si cambia algo (precio, plato...), hay que leerle otra vez el resumen
            return ("ERROR: pedido NO registrado. " + envio["error"]
                    + ". Vuelve a llamar a confirmar_pedido cuando lo hayáis resuelto.")
        if envio:
            pedido["saas"] = {k: v for k, v in envio.items() if k != "error"}
        self.pedido_confirmado = pedido
        texto = f"Pedido registrado correctamente. Total: {_euros(t['total'])}."
        if envio and envio.get("aviso_tiempo"):
            texto += " " + envio["aviso_tiempo"]
        return texto

    def _forzar_respuesta_texto(self) -> str:
        mensajes = [
            {"role": "system", "content": self._system_prompt},
            *self.historial,
            {"role": "user", "content": "Por favor, responde al cliente en lenguaje natural."},
        ]
        try:
            ronda = llm.chat_once(mensajes)
            self._acumular_metricas(ronda)
            limpio = _limpiar(ronda.contenido)
            return limpio or ronda.contenido.strip() or "Perdona, ¿me lo repites?"
        except Exception:
            return "Perdona, ¿me lo repites?"

    def saludo_inicial(self) -> str:
        ahora = self._carta._ahora()
        fallback = self._saludo_plantilla(_saludo_horario(ahora))
        if self._carta.esta_abierto(ahora) is False:
            # Cerrado: el saludo ya lo dice (frase fija, sin modelo) para no dejar empezar un pedido que no se puede tomar
            self.metricas_saludo_s = 0.0
            saludo = self._con_aviso(self._saludo_cerrado(_saludo_horario(ahora), ahora))
            self.historial.append({"role": "assistant", "content": saludo})
            return saludo
        if config.SALUDO_FIJO:   # sin pasar por el modelo: contesta al instante y su audio puede estar ya sintetizado
            self.metricas_saludo_s = 0.0
            saludo = self._con_aviso(fallback)
            self.historial.append({"role": "assistant", "content": saludo})
            return saludo

        mensajes = [
            {"role": "system", "content": self._system_prompt},
            {
                "role": "user",
                "content": (
                    "Saluda al cliente que acaba de llamar por teléfono. "
                    "Una sola frase breve y natural en la que digas que eres el asistente virtual del restaurante. Solo el saludo, nada más."
                ),
            },
        ]
        try:
            t0 = time.perf_counter()
            ronda = llm.chat_once(mensajes, max_tokens=60)
            self.metricas_saludo_s = time.perf_counter() - t0
            saludo = _limpiar(ronda.contenido) or ronda.contenido.strip() or fallback
        except Exception:
            saludo = fallback
        saludo = self._con_aviso(self._con_asistente(saludo))
        self.historial.append({"role": "assistant", "content": saludo})
        return saludo

    def _saludo_plantilla(self, saludo_hora: str) -> str:
        return (f"{saludo_hora}, {self._carta.restaurante['nombre']}, le atiende {self._carta.agente['nombre']}, "
                "su asistente virtual. ¿En qué puedo ayudarle?")

    def _saludo_cerrado(self, saludo_hora: str, ahora) -> str:
        """Saludo con el local cerrado: lo dice de entrada, con la próxima apertura y qué se puede hacer."""
        c = self._carta
        prox = c._proxima_apertura(ahora) if c._horario else None
        cabecera = f"{saludo_hora}, {c.restaurante['nombre']}, le atiende {c.agente['nombre']}, su asistente virtual."
        if c.permite_programar:
            return (f"{cabecera} En este momento estamos cerrados y no puedo preparar pedidos para ahora"
                    + (f", pero abrimos {prox}" if prox else ", pero")
                    + " y puedo dejarle un pedido programado para cuando nos venga bien. ¿Quiere que le tome uno?")
        return (f"{cabecera} En este momento estamos cerrados y no puedo tomar pedidos" + (f"; abrimos {prox}" if prox else "")
                + ". Si lo desea, le informo de la carta y los horarios. ¿Necesita algo?")

    def saludos_fijos(self) -> list[str]:
        """Los saludos que puede decir saludo_inicial con SALUDO_FIJO (uno por franja horaria), para sintetizarlos antes.
        Con horario conocido añade también los de local cerrado (con la próxima apertura de ahora)."""
        frases = [self._con_aviso(self._saludo_plantilla(s)) for s in _SALUDOS_HORARIO]
        if self._carta._horario:
            ahora = self._carta._ahora()
            frases += [self._con_aviso(self._saludo_cerrado(s, ahora)) for s in _SALUDOS_HORARIO]
        return frases

    @staticmethod
    def _con_asistente(saludo: str) -> str:
        """Garantiza que el saludo diga que es un asistente virtual, lo genere el modelo que lo genere."""
        aviso = config.AVISO_ASISTENTE
        if not aviso or "asistente virtual" in saludo.lower():
            return saludo
        i = saludo.rfind("¿")
        if i > 0:
            return f"{saludo[:i].rstrip()} {aviso} {saludo[i:]}"
        return f"{saludo.rstrip()} {aviso}"

    @staticmethod
    def _con_aviso(saludo: str) -> str:
        """Aviso de registro (RGPD art. 13) antes de la pregunta final del saludo: «Buenas tardes, X. <aviso> ¿En qué...?»"""
        aviso = config.AVISO_PRIVACIDAD if config.GUARDAR_LLAMADAS else ""
        if not aviso or aviso.lower() in saludo.lower():
            return saludo
        i = saludo.rfind("¿")
        if i > 0:
            return f"{saludo[:i].rstrip()} {aviso} {saludo[i:]}"
        return f"{saludo.rstrip()} {aviso}"

    def extraer_pedido(self) -> dict | None:
        if self.pedido_confirmado:
            return self.pedido_confirmado

        historial_texto = "\n".join(
            f"{m['role'].upper()}: {m.get('content', '')}"
            for m in self.historial
            if m.get("content")
        )
        prompt = (
            "Del historial de conversación extrae el pedido en JSON con exactamente este formato:\n"
            '{"tipo_pedido": "domicilio|recoger", "nombre_cliente": "...", '
            '"direccion": null, "items": [{"nombre": "...", "talla": "...", "cantidad": 1, "precio": "..."}], "notas": ""}\n'
            f"Historial:\n{historial_texto}\n"
            "Responde SOLO el JSON, sin texto adicional."
        )

        try:
            ronda = llm.chat_once(
                [
                    {"role": "system", "content": "Eres un extractor de datos JSON. Responde solo con JSON válido."},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.0,
                max_tokens=500,
            )
            return _extraer_json_de_texto(ronda.contenido) or json.loads(ronda.contenido.strip())
        except Exception:
            return None

    def reiniciar(self):
        self.carrito = []
        self._resumen_visto_en = None
        self.transferencia_solicitada = None
        self.tools_turno = []
        self.historial = []
        self.pedido_confirmado = None
        self._recargo_resumen = None
        self.programado = None
        self._ultima_muletilla = None
        self._reiniciar_reservas()


def _extraer_json_de_texto(texto: str) -> dict | None:
    match = re.search(r"```json\s*(\{.*?\})\s*```", texto, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    match2 = re.search(r"(\{[^{}]*\"tipo_pedido\"[^{}]*\})", texto, re.DOTALL)
    if match2:
        try:
            return json.loads(match2.group(1))
        except json.JSONDecodeError:
            pass
    return None
