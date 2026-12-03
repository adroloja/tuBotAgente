import argparse
import asyncio
import base64
import json

import httpx
import numpy as np
import websockets
from fastapi import FastAPI, WebSocket, WebSocketDisconnect, Request
from fastapi.responses import JSONResponse, Response
import uvicorn

from carta import cargar_carta
from agent_live import AgenteLive
import arranque
from agent_voip_local import atender_llamada_local, precalentar_frases
import config

from audio_telefonia import ulaw_encode, ulaw_decode, resample  # noqa: E402
from conector import servidor as conector_tpv  # noqa: E402
import relay_voip  # noqa: E402


# ── FastAPI app ─────────────────────────────────────────────────────────────

app = FastAPI(title="Pizzería VoIP Server")
app.include_router(conector_tpv.router)   # WebSocket /conector (solo desde Tailscale y con token)
_carta = None
_motor = "local"


@app.on_event("startup")
async def _arrancar_conector():
    if conector_tpv.activo():
        asyncio.create_task(conector_tpv.vigilar_alarmas())


@app.get("/health")
async def health():
    nombre = _carta.restaurante["nombre"] if _carta else "sin carta"
    return {"status": "ok", "restaurante": nombre}


@app.post("/voice")
async def voice_webhook(request: Request):
    # Un WebSocket necesita esquema wss:// (ngrok da https://)
    base = config.SERVER_PUBLIC_URL.rstrip("/")
    base = base.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    stream_url = f"{base}/media-stream"
    # <Connect><Stream> bloquea la llamada mientras dure el WebSocket (documentado por Telnyx).
    # El servidor cuelga por API al terminar el pedido.
    texml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Connect>
    <Stream url="{stream_url}" codec="PCMU" bidirectionalMode="rtp" bidirectionalCodec="PCMU" />
  </Connect>
</Response>"""
    print(f"[voice] llamada entrante → stream {stream_url}")
    return Response(content=texml, media_type="application/xml")


@app.post("/transfer")
async def transfer_webhook(request: Request):
    """TeXML al que Telnyx redirige la llamada cuando el agente la pasa a una persona."""
    texml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
  <Dial>{config.TRANSFER_NUMBER}</Dial>
</Response>"""
    print(f"[transfer] pasando la llamada a {config.TRANSFER_NUMBER}")
    return Response(content=texml, media_type="application/xml")


@app.websocket("/media-stream")
async def media_stream(ws: WebSocket):
    await ws.accept()

    if _motor == "local":
        try:
            await atender_llamada_local(ws, _carta, _colgar_llamada,
                                        _transferir_llamada if config.TRANSFER_NUMBER else None)
        except WebSocketDisconnect:
            pass
        return

    agente = AgenteLive(_carta)
    call_control_id: str | None = None

    async def telnyx_to_gemini():
        async for msg_raw in ws.iter_text():
            msg = json.loads(msg_raw)
            evento = msg.get("event")

            if evento == "connected":
                continue

            if evento == "start":
                nonlocal call_control_id
                call_control_id = msg.get("start", {}).get("callControlId")
                continue

            if evento == "media":
                payload_b64 = msg.get("media", {}).get("payload", "")
                if payload_b64 and not agente.silenciar_mic:
                    pcmu_bytes = base64.b64decode(payload_b64)
                    pcm_8k = ulaw_decode(pcmu_bytes)
                    pcm_16k = resample(pcm_8k, 8000, 16000)
                    await agente.audio_in_queue.put(pcm_16k.tobytes())

            if evento == "stop":
                agente._is_done.set()
                break

    async def gemini_to_telnyx(stream_sid: str | None):
        while not agente._is_done.is_set():
            try:
                pcm_24k_bytes: bytes = await asyncio.wait_for(agente.audio_out_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

            pcm_24k = np.frombuffer(pcm_24k_bytes, dtype=np.int16)
            pcm_8k = resample(pcm_24k, 24000, 8000)
            pcmu = ulaw_encode(pcm_8k)
            payload_b64 = base64.b64encode(pcmu).decode()

            msg_out = {
                "event": "media",
                "streamSid": stream_sid or "",
                "media": {"payload": payload_b64},
            }
            try:
                await ws.send_text(json.dumps(msg_out))
            except Exception:
                break

    async def monitor_fin():
        await agente._is_done.wait()
        if call_control_id:
            await _colgar_llamada(call_control_id)

        datos = agente.extraer_pedido()
        if datos:
            conector_tpv.encolar(datos)
            from pdf_pedido import generar_pdf_pedido, enviar_email_pedido
            ruta_pdf = generar_pdf_pedido(datos, _carta.restaurante["nombre"])
            enviar_email_pedido(ruta_pdf, datos, _carta.restaurante["nombre"])

    # Esperar start para obtener streamSid
    stream_sid: str | None = None

    async def telnyx_bridge():
        nonlocal stream_sid
        async for msg_raw in ws.iter_text():
            msg = json.loads(msg_raw)
            evento = msg.get("event")

            if evento == "connected":
                continue

            if evento == "start":
                nonlocal call_control_id
                start = msg.get("start", {})
                call_control_id = start.get("call_control_id") or start.get("callControlId")
                stream_sid = start.get("stream_id") or start.get("streamSid")
                break

        # Ahora que tenemos el stream_sid, procesar media
        async for msg_raw in ws.iter_text():
            msg = json.loads(msg_raw)
            evento = msg.get("event")

            if evento == "media":
                payload_b64 = msg.get("media", {}).get("payload", "")
                if payload_b64 and not agente.silenciar_mic:
                    pcmu_bytes = base64.b64decode(payload_b64)
                    pcm_8k = ulaw_decode(pcmu_bytes)
                    pcm_16k = resample(pcm_8k, 8000, 16000)
                    await agente.audio_in_queue.put(pcm_16k.tobytes())

            if evento == "stop":
                agente._is_done.set()
                break

    try:
        await asyncio.gather(
            telnyx_bridge(),
            agente.run_session(),
            gemini_to_telnyx(stream_sid),
            monitor_fin(),
        )
    except WebSocketDisconnect:
        agente._is_done.set()
    except Exception as exc:
        print(f"[server_voip] Error en sesión: {exc}")
        agente._is_done.set()


async def _probar_telnyx(accion: str, intentos: list[tuple[str, str, dict]]) -> bool:
    """Prueba cada vía en orden hasta que una responde 2xx. Registra siempre el código HTTP que devuelve Telnyx."""
    async with httpx.AsyncClient(timeout=10) as client:
        for via, url, cuerpo in intentos:
            try:
                r = await client.post(url, headers={"Authorization": f"Bearer {config.TELNYX_API_KEY}"}, json=cuerpo)
            except Exception as exc:
                print(f"[server_voip] {accion} ({via}): error {type(exc).__name__}: {exc}")
                continue
            if r.is_success:
                print(f"[server_voip] {accion} ({via}): OK {r.status_code}")
                return True
            print(f"[server_voip] {accion} ({via}): HTTP {r.status_code} {r.text[:200]}")
    return False


async def _colgar_llamada(call_control_id: str, account_sid: str | None = None) -> bool:
    """Las llamadas de TeXML tienen su propia API además de la de Call Control: se prueban las dos."""
    intentos = [("Call Control", f"https://api.telnyx.com/v2/calls/{call_control_id}/actions/hangup", {})]
    if account_sid:
        intentos.append(("TeXML", f"https://api.telnyx.com/v2/texml/Accounts/{account_sid}/Calls/{call_control_id}",
                         {"Status": "completed"}))
    return await _probar_telnyx("Colgar", intentos)


async def _transferir_llamada(call_control_id: str, account_sid: str | None = None,
                              url_texml: str | None = None) -> bool:
    """Pasa la llamada a config.TRANSFER_NUMBER. SIN VERIFICAR con una llamada real: se prueban dos vías y se registra el resultado.
    url_texml: TeXML con el <Dial> (por defecto nuestro /transfer; con el relay, el del backend)."""
    intentos = []
    if account_sid:  # redirige la llamada a un TeXML nuevo, que hace un <Dial>
        url = url_texml or f"{config.SERVER_PUBLIC_URL.rstrip('/')}/transfer"
        intentos.append(("TeXML", f"https://api.telnyx.com/v2/texml/Accounts/{account_sid}/Calls/{call_control_id}",
                         {"Url": url, "Method": "POST"}))
    intentos.append(("Call Control", f"https://api.telnyx.com/v2/calls/{call_control_id}/actions/transfer",
                     {"to": config.TRANSFER_NUMBER}))
    return await _probar_telnyx("Transferir", intentos)


def main():
    parser = argparse.ArgumentParser(description="Agente pizzería modo VoIP")
    parser.add_argument("--carta", default=None, help="Ruta al fichero JSON de carta")
    parser.add_argument("--motor", choices=["local", "gemini"], default=None,
                        help="local = STT+LLM+TTS propios | gemini = Gemini Live (por defecto VOIP_MOTOR del .env)")
    parser.add_argument("--voip-directo", action="store_true",
                        help="con --local: Telnyx llama a este servidor (ngrok, SERVER_PUBLIC_URL) en vez de pasar por el SaaS")
    arranque.anadir_argumentos(parser)
    args = parser.parse_args()

    global _carta, _motor
    ruta = args.carta or config.CARTA_JSON
    _motor = args.motor or config.VOIP_MOTOR
    if _motor not in ("local", "gemini"):
        raise ValueError(f"VOIP_MOTOR debe ser 'local' o 'gemini', no '{_motor}'")
    arranque.aplicar_saas(args)
    if config.SAAS_ACTIVO and _motor != "local":
        raise ValueError("--local (SaaS) solo funciona con el motor local; Gemini Live no usa esta carta.")
    _carta = arranque.abrir_carta(ruta)
    # Con el SaaS, Telnyx llega por el backend (relay_voip.py): no hace falta ngrok ni servidor público
    relay = config.SAAS_ACTIVO and not args.voip_directo

    config.validar_modo_voip(_motor, relay=relay)

    if _motor == "local":
        arranque.aplicar(args)

    print(f"Servidor VoIP — {_carta.restaurante['nombre']}")
    print(f"Motor: {_motor}")
    if _motor == "local":
        print(arranque.resumen())
    if relay:
        print(f"Llamadas: a través del SaaS ({relay_voip.url_ws('/api/agent/voip/ws')}), sin ngrok")
    else:
        print(f"Escuchando en {config.SERVER_HOST}:{config.SERVER_PORT}")
        print(f"URL pública: {config.SERVER_PUBLIC_URL}")
    if config.SAAS_ACTIVO:   # las comandas van al SaaS; el conector de PizzaGest se basa en una carta JSON
        print(f"Carta y comandas: SaaS {config.SAAS_URL}{' · local ' + config.SAAS_LOCAL if config.SAAS_LOCAL else ''} (conector PizzaGest desactivado)")
    else:
        conector_tpv.configurar(ruta)

    if _motor == "local":
        arranque.precalentar()
        try:   # muletillas, saludo y frase de error: se sintetizan ahora para que en la llamada suenen sin esperar al TTS
            asyncio.run(precalentar_frases(_carta))
        except Exception as exc:
            print(f"  Aviso: no se pudieron sintetizar las frases fijas ({type(exc).__name__}: {exc}); se harán sobre la marcha.")
        arranque.mantener_caliente()
        print("Transferencia a una persona: " + (f"activada → {config.TRANSFER_NUMBER}" if config.TRANSFER_NUMBER
                                                 else "desactivada (TRANSFER_NUMBER vacío)"))
        print(f"Registro de llamadas: {'activado en ' + config.LLAMADAS_DIR if config.GUARDAR_LLAMADAS else 'desactivado'}")
        if config.GUARDAR_LLAMADAS:
            from registro_llamada import purgar_antiguos
            purgar_antiguos(verbose=True)
    elif args.tts:
        print("Aviso: --tts solo se aplica al motor local; con Gemini la voz es la de Gemini.")

    if relay:
        try:
            asyncio.run(relay_voip.ejecutar(_atender_relay, log=lambda t: print(f"[relay] {t}")))
        except KeyboardInterrupt:
            pass
        return

    uvicorn.run(app, host=config.SERVER_HOST, port=config.SERVER_PORT)


async def _atender_relay(ws, call_id: str):
    """Una llamada que llega por el backend: igual que /media-stream, pero transferir redirige al TeXML del backend."""
    async def transferir(call_control_id, account_sid=None):
        return await _transferir_llamada(call_control_id, account_sid, relay_voip.url_transferencia(call_id))

    await atender_llamada_local(ws, _carta, _colgar_llamada, transferir if config.TRANSFER_NUMBER else None)


if __name__ == "__main__":
    main()
