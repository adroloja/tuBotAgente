"""Cola de pedidos hacia el TPV (lado del servidor).

Flujo: el agente confirma un pedido → encolar() lo traduce a códigos de PizzaGest y lo guarda en SQLite
(estado "pendiente") → el conector de la pizzería, conectado por WebSocket a /conector, lo recibe y contesta
con acks → el pedido pasa a "recibido" y luego a "introducido" (o "error"/"revisar").

Nada se pierde: lo que no tenga ack "recibido" se reenvía al reconectar y cada REENVIO_S mientras siga conectado.
El conector descarta los duplicados por pedido_id. Si un pedido no llega a "introducido" en CONECTOR_ALARMA_MIN
minutos, o el conector devuelve error, se manda un email de alarma (el PDF del pedido se manda igualmente).

Estados:
  pendiente    guardado aquí, el conector aún no ha confirmado que lo tiene
  recibido     el conector lo tiene en su cola
  introducido  metido en PizzaGest
  error        el conector no ha podido meterlo
  revisar      se quedó a medias en PizzaGest: lo tiene que mirar una persona
  no_enviable  no se manda al TPV (falta código de algún plato o el teléfono): alarma inmediata
"""
import asyncio
import ipaddress
import json
import re
import smtplib
import sqlite3
import threading
import time
import uuid
from datetime import datetime
from email.mime.text import MIMEText
from pathlib import Path

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

import config
from conector.asignar_codigos import talla_carta

REENVIO_S = 30
FINALES = {"introducido", "error", "revisar", "no_enviable"}
_ORDEN = {"pendiente": 0, "recibido": 1, "introducido": 2, "error": 2, "revisar": 2, "no_enviable": 2}

router = APIRouter()
_cola: "ColaTPV | None" = None


# ── Traducción del pedido del agente al formato del TPV ─────────────────────

def cargar_codigos(ruta_carta: str | Path) -> dict[tuple[str, str], str]:
    """(plato en minúsculas, talla) → código. Solo los emparejamientos "auto" y "manual" (no los dudosos)."""
    ruta = Path(ruta_carta)
    ruta = ruta.with_name(ruta.stem + "_codigos.json")
    if not ruta.exists():
        return {}
    codigos = {}
    for e in json.loads(ruta.read_text(encoding="utf-8")):
        if e.get("codigo") and e.get("estado") in ("auto", "manual"):
            codigos[(e["plato"].lower(), e["talla"])] = e["codigo"]
    return codigos


def normalizar_telefono(telefono: str | None) -> str | None:
    """'+34 600 11 22 33' → '600112233'. None si no es un número español de 9 cifras (oculto, extranjero...)."""
    cifras = re.sub(r"\D", "", telefono or "")
    if cifras.startswith("0034"):
        cifras = cifras[4:]
    elif cifras.startswith("34") and len(cifras) == 11:
        cifras = cifras[2:]
    return cifras if len(cifras) == 9 else None


def traducir(datos: dict, codigos: dict[tuple[str, str], str], pedido_id: str | None = None) -> tuple[dict, list[str]]:
    """Pedido confirmado por el agente → (pedido para el TPV, problemas). Si hay problemas no se manda al TPV."""
    problemas, lineas, avisos = [], [], []
    for it in datos.get("items") or []:
        talla = talla_carta(it.get("talla") or "unico")
        codigo = codigos.get((it["nombre"].lower(), talla))
        desc = f"{it['nombre']}" + (f" ({talla})" if talla != "unico" else "")
        if not codigo:
            problemas.append(f"sin código de PizzaGest: {desc}")
            continue
        lineas.append({"codigo": codigo, "cantidad": int(it.get("cantidad") or 1), "descripcion": desc})
        # Extras, quitar ingredientes, mitad y mitad y masa: de momento no se teclean, los añade una persona
        detalle = []
        if it.get("mitad"):
            detalle.append(f"mitad {it['mitad']}")
        if it.get("extras"):
            detalle.append("extra " + ", ".join(e["nombre"] if isinstance(e, dict) else str(e) for e in it["extras"]))
        if it.get("sin"):
            detalle.append("sin " + ", ".join(it["sin"]))
        if it.get("masa") and str(it["masa"]).lower() != "normal":
            detalle.append(f"masa {it['masa']}")
        if detalle:
            avisos.append(f"{desc}: " + "; ".join(detalle))
    if not lineas and not problemas:
        problemas.append("pedido sin productos")

    telefono = normalizar_telefono(datos.get("telefono"))
    if not telefono:
        problemas.append(f"teléfono no válido para PizzaGest: {datos.get('telefono')!r}")

    tipo = datos.get("tipo_pedido")
    if tipo == "domicilio" and datos.get("direccion"):
        # PizzaGest usa la dirección de la ficha del cliente: que una persona compruebe que es la misma
        avisos.insert(0, f"Dirección que dio el cliente: {datos['direccion']}")
    if datos.get("notas"):
        avisos.append(f"Notas: {datos['notas']}")
    if datos.get("paga_con"):
        avisos.append(f"Paga con {datos['paga_con']:.2f} €")

    pedido = {
        "version": 1,
        "pedido_id": pedido_id or str(uuid.uuid4()),
        "creado": datetime.now().astimezone().isoformat(timespec="seconds"),
        "tipo": tipo,
        "cliente": {"nombre": datos.get("nombre_cliente") or "", "telefono": telefono},
        "direccion": datos.get("direccion") if tipo == "domicilio" else None,
        "pago": datos.get("forma_pago"),
        "paga_con": datos.get("paga_con"),
        "lineas": lineas,
        "avisos": avisos,
        "total_agente": datos.get("total"),
    }
    return pedido, problemas


# ── Cola persistente ────────────────────────────────────────────────────────

class ColaTPV:
    def __init__(self, ruta_db: str | Path, codigos: dict[tuple[str, str], str]):
        self.codigos = codigos
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(ruta_db), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("""CREATE TABLE IF NOT EXISTS pedidos_tpv (
            id TEXT PRIMARY KEY, creado REAL NOT NULL, actualizado REAL NOT NULL, estado TEXT NOT NULL,
            pedido TEXT NOT NULL, enviado REAL, detalle TEXT, alarmado INTEGER NOT NULL DEFAULT 0)""")
        self._hay_nuevos: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def enganchar_loop(self, loop: asyncio.AbstractEventLoop):
        self._loop = loop
        self._hay_nuevos = asyncio.Event()

    def _avisar(self):
        if self._loop and self._hay_nuevos:
            self._loop.call_soon_threadsafe(self._hay_nuevos.set)

    def encolar(self, datos: dict) -> tuple[str, str]:
        """Guarda el pedido confirmado. Devuelve (pedido_id, estado)."""
        pedido, problemas = traducir(datos, self.codigos)
        estado = "no_enviable" if problemas else "pendiente"
        ahora = time.time()
        with self._lock:
            self._db.execute(
                "INSERT INTO pedidos_tpv (id, creado, actualizado, estado, pedido, detalle) VALUES (?,?,?,?,?,?)",
                (pedido["pedido_id"], ahora, ahora, estado, json.dumps(pedido, ensure_ascii=False),
                 "; ".join(problemas) or None))
        self._avisar()
        return pedido["pedido_id"], estado

    def por_enviar(self, todos: bool = False) -> list[dict]:
        """Pedidos sin ack 'recibido'. todos=False: solo los que no se han mandado en los últimos REENVIO_S."""
        limite = time.time() - (0 if todos else REENVIO_S)
        with self._lock:
            filas = self._db.execute(
                "SELECT pedido FROM pedidos_tpv WHERE estado='pendiente' AND (? OR enviado IS NULL OR enviado < ?) "
                "ORDER BY creado", (todos, limite)).fetchall()
        return [json.loads(f[0]) for f in filas]

    def marcar_enviado(self, pedido_id: str):
        with self._lock:
            self._db.execute("UPDATE pedidos_tpv SET enviado=? WHERE id=?", (time.time(), pedido_id))

    def actualizar(self, pedido_id: str, estado: str, detalle: str | None = None) -> bool:
        """Aplica un ack del conector. No retrocede de estado (un 'recibido' tardío no pisa un 'introducido')."""
        if estado not in _ORDEN or estado == "no_enviable":
            return False
        with self._lock:
            fila = self._db.execute("SELECT estado FROM pedidos_tpv WHERE id=?", (pedido_id,)).fetchone()
            if not fila or fila[0] == "no_enviable" or _ORDEN[estado] <= _ORDEN[fila[0]]:
                return False
            self._db.execute("UPDATE pedidos_tpv SET estado=?, detalle=COALESCE(?, detalle), actualizado=? WHERE id=?",
                             (estado, detalle, time.time(), pedido_id))
        return True

    def estado(self, pedido_id: str) -> dict | None:
        with self._lock:
            f = self._db.execute("SELECT estado, detalle, alarmado FROM pedidos_tpv WHERE id=?", (pedido_id,)).fetchone()
        return {"estado": f[0], "detalle": f[1], "alarmado": bool(f[2])} if f else None

    def para_alarma(self, minutos: float) -> list[tuple[str, str, str | None, dict]]:
        """Pedidos que necesitan a una persona y aún no se han avisado: con error, o atascados más de `minutos`."""
        limite = time.time() - minutos * 60
        with self._lock:
            filas = self._db.execute(
                "SELECT id, estado, detalle, pedido FROM pedidos_tpv WHERE alarmado=0 AND ("
                "estado IN ('error','revisar','no_enviable') OR (estado IN ('pendiente','recibido') AND creado < ?))",
                (limite,)).fetchall()
        return [(i, e, d, json.loads(p)) for i, e, d, p in filas]

    def marcar_alarmado(self, pedido_id: str):
        with self._lock:
            self._db.execute("UPDATE pedidos_tpv SET alarmado=1 WHERE id=?", (pedido_id,))


# ── Integración con el servidor ─────────────────────────────────────────────

def activo() -> bool:
    return _cola is not None


def configurar(ruta_carta: str, ruta_db: str | None = None) -> ColaTPV | None:
    """Llamar al arrancar el servidor. Sin CONECTOR_TOKEN el conector está desactivado y no se encola nada."""
    global _cola
    if not config.CONECTOR_TOKEN:
        print("Conector TPV: desactivado (CONECTOR_TOKEN vacío)")
        return None
    codigos = cargar_codigos(ruta_carta)
    malos = sorted({c for c in codigos.values() if not re.fullmatch(r"[A-Za-z0-9]+", c)})
    _cola = ColaTPV(ruta_db or config.CONECTOR_DB, codigos)
    print(f"Conector TPV: activado en /conector ({len(codigos)} códigos de PizzaGest, redes {config.CONECTOR_REDES})")
    if not codigos:
        print("  Aviso: no hay códigos para esta carta (ejecuta conector/asignar_codigos.py): ningún pedido irá al TPV")
    if malos:
        print(f"  Aviso: códigos con caracteres que el conector no sabe teclear: {malos}")
    return _cola


def encolar(datos: dict) -> None:
    """Desde el final de la llamada. Nunca lanza: un fallo aquí no puede tirar la llamada (el PDF sale igual)."""
    if not _cola:
        return
    try:
        pedido_id, estado = _cola.encolar(datos)
        print(f"[conector] pedido {pedido_id[:8]} encolado para el TPV ({estado})")
    except Exception as exc:
        print(f"[conector] ERROR encolando el pedido para el TPV: {type(exc).__name__}: {exc}")
        _enviar_alarma("Pedido NO enviado al TPV", f"No se pudo encolar el pedido: {exc}\n\n{json.dumps(datos, ensure_ascii=False, indent=1)}")


def _ip_permitida(host: str | None) -> bool:
    try:
        ip = ipaddress.ip_address(host or "")
    except ValueError:
        return False
    redes = [ipaddress.ip_network(r.strip()) for r in config.CONECTOR_REDES.split(",") if r.strip()]
    return any(ip in r for r in redes)


_conexion_actual: WebSocket | None = None


@router.websocket("/conector")
async def ws_conector(ws: WebSocket):
    global _conexion_actual
    host = ws.client.host if ws.client else None
    token = (ws.headers.get("authorization") or "").removeprefix("Bearer ").strip()
    motivo = ("conector desactivado (falta CONECTOR_TOKEN en el .env o el servidor se arrancó con --local)" if not _cola
              else f"IP fuera de CONECTOR_REDES ({config.CONECTOR_REDES})" if not _ip_permitida(host)
              else "sin token (¿falta 'token' en ajustes.json?)" if not token
              else "token distinto al CONECTOR_TOKEN del servidor" if token != config.CONECTOR_TOKEN
              else None)
    if motivo:
        print(f"[conector] conexión rechazada desde {host}: {motivo}")
        await ws.close(code=1008)
        return
    await ws.accept()
    if _cola._loop is None:
        _cola.enganchar_loop(asyncio.get_running_loop())
    # Un solo conector: si había otro conectado (p. ej. una conexión colgada), se cierra
    anterior, _conexion_actual = _conexion_actual, ws
    if anterior is not None:
        try:
            await anterior.close(code=4000)
        except Exception:
            pass
    print(f"[conector] conectado desde {host}")

    async def enviar(todos: bool):
        for pedido in _cola.por_enviar(todos):
            await ws.send_text(json.dumps({"tipo": "pedido", "pedido": pedido}, ensure_ascii=False))
            _cola.marcar_enviado(pedido["pedido_id"])

    async def recibir():
        while True:
            msg = json.loads(await ws.receive_text())
            if msg.get("tipo") == "ack" and msg.get("pedido_id"):
                if _cola.actualizar(msg["pedido_id"], msg.get("estado"), msg.get("detalle")):
                    print(f"[conector] pedido {msg['pedido_id'][:8]} → {msg.get('estado')}"
                          + (f" ({msg['detalle']})" if msg.get("detalle") else ""))

    receptor = asyncio.create_task(recibir())
    try:
        await enviar(todos=True)
        while not receptor.done():
            _cola._hay_nuevos.clear()
            espera = asyncio.create_task(_cola._hay_nuevos.wait())
            await asyncio.wait({receptor, espera}, timeout=5, return_when=asyncio.FIRST_COMPLETED)
            espera.cancel()
            if receptor.done():
                break
            await enviar(todos=False)
        receptor.result()
    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as exc:
        print(f"[conector] conexión cerrada por error: {type(exc).__name__}: {exc}")
    finally:
        receptor.cancel()
        if _conexion_actual is ws:
            _conexion_actual = None
        print(f"[conector] desconectado ({host})")


def _texto_pedido(pedido: dict) -> str:
    lineas = "\n".join(f"  {l['cantidad']}x {l['descripcion']} [{l['codigo']}]" for l in pedido.get("lineas", []))
    c = pedido.get("cliente") or {}
    texto = (f"Cliente: {c.get('nombre')}  Tel: {c.get('telefono')}\nTipo: {pedido.get('tipo')}\n"
             + (f"Dirección: {pedido['direccion']}\n" if pedido.get("direccion") else "")
             + f"Productos:\n{lineas}\nTotal (agente): {pedido.get('total_agente')}\n")
    if pedido.get("avisos"):
        texto += "Avisos:\n" + "\n".join(f"  - {a}" for a in pedido["avisos"]) + "\n"
    return texto


def _enviar_alarma(asunto: str, cuerpo: str):
    print(f"[conector] ALARMA: {asunto}")
    if not (config.EMAIL_SENDER and config.EMAIL_PASSWORD and config.EMAIL_RECIPIENT):
        return
    msg = MIMEText(cuerpo, "plain", "utf-8")
    msg["From"], msg["To"], msg["Subject"] = config.EMAIL_SENDER, config.EMAIL_RECIPIENT, f"[TPV] {asunto}"
    with smtplib.SMTP("smtp.gmail.com", 587, timeout=20) as s:
        s.starttls()
        s.login(config.EMAIL_SENDER, config.EMAIL_PASSWORD)
        s.sendmail(config.EMAIL_SENDER, config.EMAIL_RECIPIENT, msg.as_string())


async def vigilar_alarmas():
    """Tarea de fondo: avisa por email de los pedidos con error o que llevan demasiado sin entrar en el TPV."""
    if not _cola:
        return
    _cola.enganchar_loop(asyncio.get_running_loop())
    textos = {
        "error": "El conector no pudo meter el pedido en PizzaGest",
        "revisar": "Pedido a medias en PizzaGest: revísalo",
        "no_enviable": "Pedido NO enviado al TPV: mételo a mano",
        "pendiente": "El conector no ha recogido el pedido (¿PC de la pizzería apagado o sin conexión?)",
        "recibido": "El pedido lleva demasiado en la cola del conector sin entrar en PizzaGest",
    }
    while True:
        await asyncio.sleep(20)
        try:
            for pid, estado, detalle, pedido in _cola.para_alarma(config.CONECTOR_ALARMA_MIN):
                cuerpo = (f"{textos[estado]}.\n\nPedido {pid}\nEstado: {estado}\n"
                          + (f"Detalle: {detalle}\n" if detalle else "") + "\n" + _texto_pedido(pedido))
                await asyncio.to_thread(_enviar_alarma, f"{textos[estado]} — {pedido['cliente'].get('nombre')}", cuerpo)
                _cola.marcar_alarmado(pid)
        except Exception as exc:
            print(f"[conector] error en las alarmas: {type(exc).__name__}: {exc}")
