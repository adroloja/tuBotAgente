"""Conector de la pizzería: recibe los pedidos del servidor por WebSocket (vía Tailscale) y los mete en PizzaGest.

Uso:  py -3.14-32 conector_tpv.py        (ajustes en ajustes.json, junto a este fichero)

- Un hilo mantiene la conexión con el servidor: guarda cada pedido en la cola local (cola.sqlite) y contesta
  con acks. Si se corta, reconecta solo.
- El hilo principal (único que toca PizzaGest) saca los pedidos de uno en uno, en orden de llegada, y solo
  cuando PizzaGest está libre y nadie ha tocado el teclado/ratón en los últimos segundos.
- Para pararlo sin cerrarlo (p. ej. si el personal necesita el TPV un rato): crea un fichero PAUSA en esta carpeta.
"""
import asyncio
import ctypes
import json
import logging
import threading
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

from websockets.asyncio.client import connect

import pizzagest
from cola import Cola

DIR = Path(__file__).resolve().parent
log = logging.getLogger("conector")


# ── Conexión con el servidor ────────────────────────────────────────────────

async def cliente_ws(ajustes: dict, cola: Cola):
    espera = 1
    cabeceras = {"Authorization": f"Bearer {ajustes['token']}"}
    while True:
        try:
            async with connect(ajustes["servidor"], additional_headers=cabeceras,
                               ping_interval=20, ping_timeout=20, open_timeout=15) as ws:
                log.info("Conectado a %s", ajustes["servidor"])
                espera = 1
                conectado_en = time.time()

                async def mandar_acks(todos_desde=None):
                    for pid, estado, detalle in cola.acks_pendientes(todos_desde):
                        await ws.send(json.dumps({"tipo": "ack", "pedido_id": pid, "estado": estado, "detalle": detalle},
                                                 ensure_ascii=False))
                        cola.ack_enviado(pid, estado)

                # Al conectar se repiten los acks del último día, por si alguno se perdió con la conexión anterior
                await mandar_acks(todos_desde=conectado_en - 86400)

                async def recibir():
                    async for raw in ws:
                        msg = json.loads(raw)
                        if msg.get("tipo") == "pedido":
                            p = msg["pedido"]
                            nuevo = cola.estado(p["pedido_id"]) is None
                            cola.guardar(p)
                            if nuevo:
                                log.info("Pedido recibido %s: %s, %s (%d líneas)", p["pedido_id"][:8],
                                         p["cliente"].get("nombre"), p.get("tipo"), len(p.get("lineas", [])))
                            await mandar_acks()

                receptor = asyncio.create_task(recibir())
                while not receptor.done():
                    await asyncio.wait({receptor}, timeout=1)
                    await mandar_acks()   # cambios de estado del worker (introducido, revisar...)
                receptor.result()
        except Exception as exc:
            log.warning("Sin conexión con el servidor (%s: %s). Reintento en %d s", type(exc).__name__, exc, espera)
        await asyncio.sleep(espera)
        espera = min(espera * 2, 30)


# ── Avisos al personal ──────────────────────────────────────────────────────

_avisos_abiertos: list[threading.Thread] = []


def mostrar_aviso(titulo: str, texto: str):
    """Ventana de aviso que no bloquea al conector. Mientras haya una abierta no se mete otro pedido,
    para que la ventana no tape PizzaGest ni se lleve el foco a mitad de un pedido."""
    MB_ICONWARNING, MB_SETFOREGROUND, MB_TOPMOST = 0x30, 0x10000, 0x40000
    t = threading.Thread(target=ctypes.windll.user32.MessageBoxW,
                         args=(None, texto, titulo, MB_ICONWARNING | MB_SETFOREGROUND | MB_TOPMOST), daemon=True)
    t.start()
    _avisos_abiertos.append(t)


def aviso_abierto() -> bool:
    _avisos_abiertos[:] = [t for t in _avisos_abiertos if t.is_alive()]
    return bool(_avisos_abiertos)


def texto_pedido(p: dict) -> str:
    c = p.get("cliente") or {}
    lineas = "\n".join(f"  {l['cantidad']}x {l['descripcion']}" for l in p.get("lineas", []))
    return f"{c.get('nombre')} — tel. {c.get('telefono')} — {p.get('tipo')}\n{lineas}"


class _LastInput(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def segundos_inactivo() -> float:
    """Segundos desde la última vez que alguien tocó el teclado o el ratón de este PC."""
    li = _LastInput()
    li.cbSize = ctypes.sizeof(li)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li))
    return ((ctypes.windll.kernel32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000


# ── Bucle principal: mete los pedidos en PizzaGest de uno en uno ────────────

def worker(ajustes: dict, cola: Cola):
    inactividad = float(ajustes.get("inactividad_s", 5))
    ultimo_motivo = None
    while True:
        if (DIR / "PAUSA").exists() or aviso_abierto():
            time.sleep(1)
            continue
        p = cola.siguiente()
        if not p:
            time.sleep(0.5)
            continue
        if segundos_inactivo() < inactividad:
            time.sleep(1)
            continue

        pid = p["pedido_id"]
        cola.marcar(pid, "en_curso")
        try:
            pizzagest.introducir_pedido(p)
        except pizzagest.NoListo as e:
            cola.marcar(pid, "pendiente", str(e))
            if str(e) != ultimo_motivo:
                log.info("Esperando a PizzaGest: %s", e)
                ultimo_motivo = str(e)
            time.sleep(3)
            continue
        except pizzagest.ErrorPedido as e:
            cola.marcar(pid, "error", str(e))
            log.error("Pedido %s NO introducido: %s", pid[:8], e)
            mostrar_aviso("Pedido NO introducido", f"No se ha podido meter este pedido. Mételo a mano.\n\n"
                                                   f"Motivo: {e}\n\n{texto_pedido(p)}")
            continue
        except Exception as e:   # ErrorConector o cualquier cosa inesperada: PizzaGest ya se había tocado
            cola.marcar(pid, "revisar", str(e))
            log.exception("Pedido %s a medias: %s", pid[:8], e)
            mostrar_aviso("Pedido A MEDIAS: revísalo", f"Algo ha fallado mientras se metía este pedido. "
                                                       f"Comprueba en PizzaGest si está y complétalo.\n\n"
                                                       f"Motivo: {e}\n\n{texto_pedido(p)}")
            continue

        ultimo_motivo = None
        cola.marcar(pid, "introducido")
        log.info("Pedido %s introducido en PizzaGest", pid[:8])
        if p.get("avisos"):
            mostrar_aviso("Pedido del asistente: completar",
                          "Pedido metido en PizzaGest. Revisa y añade a mano:\n\n"
                          + "\n".join(f"• {a}" for a in p["avisos"]) + f"\n\n{texto_pedido(p)}")


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  RotatingFileHandler(DIR / "conector.log", maxBytes=2_000_000, backupCount=5,
                                                      encoding="utf-8")])
    ajustes = json.loads((DIR / "ajustes.json").read_text(encoding="utf-8"))
    cola = Cola(DIR / "cola.sqlite")
    for p in cola.recuperar_en_curso():
        log.warning("Pedido %s se quedó a medias en la sesión anterior", p["pedido_id"][:8])
        mostrar_aviso("Pedido A MEDIAS: revísalo", "El conector se cerró mientras metía este pedido. "
                                                   "Comprueba en PizzaGest si está y complétalo.\n\n" + texto_pedido(p))
    log.info("Conector arrancado. Cola: %s", cola.resumen())
    threading.Thread(target=lambda: asyncio.run(cliente_ws(ajustes, cola)), daemon=True, name="ws").start()
    worker(ajustes, cola)


if __name__ == "__main__":
    main()
