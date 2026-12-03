"""Relay de llamadas por el backend del SaaS: contra un backend falso en local (sin Telnyx ni red externa)."""
import asyncio
import json

import pytest
import websockets

import config
import relay_voip


async def _backend_falso(recibido: dict, clave="tpk_ok", cerrar_con=None):
    """Canal de control + una llamada: manda 'call' y, por el WS de la llamada, connected/start/stop como Telnyx."""
    async def manejar(ws):
        if ws.request.headers.get("X-Api-Key") != clave:
            await ws.close(4001)
            return
        ruta = ws.request.path
        if ruta == "/api/agent/voip/ws":
            recibido["hello"] = json.loads(await ws.recv())
            await ws.send(json.dumps({"type": "ready", "local": "Prueba"}))
            if cerrar_con:
                await ws.close(cerrar_con, "replaced")
                return
            await ws.send(json.dumps({"type": "call", "callId": "abc", "from": "+34600", "to": "+34900"}))
            await ws.wait_closed()
        elif ruta == "/api/agent/voip/call/abc":
            await ws.send(json.dumps({"event": "connected"}))
            await ws.send(json.dumps({"event": "start", "start": {"call_control_id": "cc1"}}))
            recibido["del_agente"] = json.loads(await ws.recv())
            await ws.send(json.dumps({"event": "stop"}))
            await ws.wait_closed()
    return await websockets.serve(manejar, "127.0.0.1", 0)


@pytest.fixture
def saas_local(monkeypatch):
    def configurar(servidor):
        puerto = servidor.sockets[0].getsockname()[1]
        monkeypatch.setattr(config, "SAAS_URL", f"http://127.0.0.1:{puerto}")
        monkeypatch.setattr(config, "SAAS_API_KEY", "tpk_ok")
        monkeypatch.setattr(config, "TRANSFER_NUMBER", "+34611")
    return configurar


def test_urls(monkeypatch):
    monkeypatch.setattr(config, "SAAS_URL", "https://tupizza.adeltechnology.com")
    assert relay_voip.url_ws("/api/agent/voip/ws") == "wss://tupizza.adeltechnology.com/api/agent/voip/ws"
    assert relay_voip.url_transferencia("x1") == "https://tupizza.adeltechnology.com/api/telnyx/transfer/x1"


def test_llamada_por_el_relay(saas_local):
    async def prueba():
        recibido, atendidas = {}, []
        servidor = await _backend_falso(recibido)
        saas_local(servidor)

        async def atender(ws, call_id):
            eventos = []
            async for raw in ws.iter_text():
                msg = json.loads(raw)
                eventos.append(msg["event"])
                if msg["event"] == "start":
                    await ws.send_text(json.dumps({"event": "media", "media": {"payload": "AA=="}}))
                if msg["event"] == "stop":
                    break
            atendidas.append((call_id, eventos))

        tarea = asyncio.create_task(relay_voip.ejecutar(atender, log=lambda t: None))
        for _ in range(100):
            if atendidas:
                break
            await asyncio.sleep(0.05)
        tarea.cancel()
        servidor.close()
        return recibido, atendidas

    recibido, atendidas = asyncio.run(prueba())
    assert recibido["hello"] == {"type": "hello", "version": 1, "transferNumber": "+34611"}
    assert atendidas == [("abc", ["connected", "start", "stop"])]
    assert recibido["del_agente"]["event"] == "media"


def test_otra_instancia_detiene_esta(saas_local):
    async def prueba():
        servidor = await _backend_falso({}, cerrar_con=4000)
        saas_local(servidor)
        try:
            await asyncio.wait_for(relay_voip.ejecutar(lambda ws, c: None, log=lambda t: None), 5)
        finally:
            servidor.close()

    with pytest.raises(SystemExit):
        asyncio.run(prueba())
