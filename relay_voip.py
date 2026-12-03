"""
Llamadas de Telnyx a través del backend del SaaS (sin ngrok ni puertos abiertos).

  Telnyx ──POST /api/telnyx/voice──▶ BACKEND ──"call" por el canal de control──▶ agente
  Telnyx ══WS /api/telnyx/stream/{id}══▶ BACKEND ══puente══ WS /api/agent/voip/call/{id} ══ agente

El agente solo abre conexiones salientes, autenticadas con la API key del local (X-Api-Key):
  - /api/agent/voip/ws           canal de control: hello → ready; el backend avisa de cada llamada ("call")
  - /api/agent/voip/call/{id}    una por llamada: el backend reenvía tal cual los mensajes de Telnyx

Se usa con server_voip.py --local (SaaS). Sin --local sigue el servidor de siempre (ngrok + conector PizzaGest).
Colgar sigue yendo directo a la API de Telnyx; transferir redirige la llamada al TeXML /api/telnyx/transfer/{id}.
"""
import asyncio
import json
import random

import websockets

import config

_PING_S = 20
_VERSION = 1


def url_ws(ruta: str) -> str:
    """SAAS_URL (http[s]://host[:puerto]) → ws[s]://host[:puerto]/ruta."""
    base = config.SAAS_URL.rstrip("/")
    base = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    return f"{base}{ruta}"


def url_transferencia(call_id: str) -> str:
    return f"{config.SAAS_URL.rstrip('/')}/api/telnyx/transfer/{call_id}"


def _cabeceras() -> dict:
    return {"X-Api-Key": config.SAAS_API_KEY}


def _conectar(url: str):
    # max_size: Telnyx no manda mensajes grandes, pero por si el backend agrupa; compression=None: es audio, no comprime
    return websockets.connect(url, additional_headers=_cabeceras(), ping_interval=_PING_S, ping_timeout=_PING_S,
                              max_size=4 * 1024 * 1024, compression=None, open_timeout=10)


class WsRelay:
    """Lo mismo que usa atender_llamada_local del WebSocket de Starlette (iter_text / send_text) sobre el cliente de websockets."""

    def __init__(self, conexion):
        self._ws = conexion

    async def iter_text(self):
        try:
            async for msg in self._ws:
                if isinstance(msg, bytes):
                    msg = msg.decode("utf-8", "replace")
                yield msg
        except websockets.ConnectionClosed:
            return

    async def send_text(self, texto: str):
        await self._ws.send(texto)

    async def close(self):
        await self._ws.close()


async def _atender(llamada: dict, atender, log):
    """atender: corutina(ws, call_id) que atiende la llamada con el WebSocket ya conectado."""
    call_id = llamada.get("callId")
    if not call_id:
        log(f"mensaje 'call' sin callId: {llamada}")
        return
    log(f"llamada entrante {call_id} desde {llamada.get('from')} → conectando el audio")
    try:
        async with _conectar(url_ws(f"/api/agent/voip/call/{call_id}")) as conexion:
            await atender(WsRelay(conexion), call_id)
    except websockets.InvalidStatus as exc:
        log(f"llamada {call_id}: el backend rechazó la conexión de audio (HTTP {exc.response.status_code})")
    except (OSError, websockets.WebSocketException) as exc:
        log(f"llamada {call_id}: error de conexión con el backend ({type(exc).__name__}: {exc})")
    except Exception as exc:  # una llamada que falla no tumba el canal de control ni las demás llamadas
        log(f"llamada {call_id}: error {type(exc).__name__}: {exc}")
    finally:
        log(f"llamada {call_id} terminada")


async def ejecutar(atender, log=print):
    """Mantiene el canal de control con el backend para siempre (reconecta con espera creciente)."""
    url = url_ws("/api/agent/voip/ws")
    llamadas: set[asyncio.Task] = set()
    espera = 1.0
    while True:
        try:
            async with _conectar(url) as control:
                await control.send(json.dumps({"type": "hello", "version": _VERSION,
                                               "transferNumber": config.TRANSFER_NUMBER or None}))
                async for raw in control:
                    msg = json.loads(raw)
                    tipo = msg.get("type")
                    if tipo == "ready":
                        espera = 1.0
                        log(f"conectado al SaaS ({url}) · local {msg.get('local')}: esperando llamadas")
                    elif tipo == "call":
                        tarea = asyncio.create_task(_atender(msg, atender, log))
                        llamadas.add(tarea)
                        tarea.add_done_callback(llamadas.discard)
                    else:
                        log(f"mensaje desconocido del backend: {str(raw)[:200]}")
            log("el backend cerró el canal de control")
        except websockets.InvalidStatus as exc:
            codigo = exc.response.status_code
            if codigo in (401, 403):
                raise SystemExit(f"El SaaS rechazó la API key del local (HTTP {codigo}) en {url}.")
            if codigo == 402:
                raise SystemExit("La suscripción del local en el SaaS no está activa (HTTP 402): no se reciben llamadas.")
            cuerpo = bytes(exc.response.body or b"").decode("utf-8", "replace").strip()[:200]
            log(f"el backend respondió HTTP {codigo} al conectar{': ' + cuerpo if cuerpo else ''}")
            if codigo == 400 and "Upgrade" in cuerpo:
                log("  → el proxy (nginx) no pasa las cabeceras Upgrade/Connection a /api/agent/voip/: falta su location con WebSocket")
        except websockets.ConnectionClosed as exc:
            if exc.rcvd and exc.rcvd.code == 4000:   # reconectar haría que las dos instancias se fueran echando
                raise SystemExit("Otra instancia del agente se ha conectado con este local: esta se detiene.")
            else:
                log(f"canal de control cerrado ({exc})")
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as exc:
            log(f"sin conexión con el SaaS ({type(exc).__name__}: {exc})")
        # Las llamadas en curso siguen por su propia conexión; solo se reintenta el canal de control
        retraso = espera * random.uniform(0.8, 1.2)
        log(f"reintentando en {retraso:.0f}s")
        await asyncio.sleep(retraso)
        espera = min(espera * 2, 30.0)
