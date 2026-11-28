"""Sesión de llamada completa con websocket de Telnyx simulado, voz real y modelo/STT/TTS falsos."""
import asyncio
import base64
import json
import os
import time
import wave

import numpy as np
import pytest

import agent_voip_local as av
import config
import vad
from audio_telefonia import ulaw_encode

MUESTRA = os.path.join(os.path.dirname(__file__), "..", "muestras_tts", "edge_Elvira_precio.wav")

pytestmark = pytest.mark.skipif(not (vad.disponible() and os.path.exists(MUESTRA)), reason="falta Silero o la muestra de voz")


def _voz() -> np.ndarray:
    """Primeros 3,5 s de la muestra: una frase continua (a los 3,2 s hay una pausa de casi 1 s que cerraría el turno)."""
    with wave.open(MUESTRA) as w:
        return np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)[:int(3.5 * 8000)]


class WsFalso:
    def __init__(self):
        self.cola: asyncio.Queue = asyncio.Queue()
        self.enviados: list[dict] = []

    async def iter_text(self):
        while True:
            m = await self.cola.get()
            if m is None:
                return
            yield m

    async def send_text(self, texto: str):
        self.enviados.append(json.loads(texto))

    def meter(self, evento: dict):
        self.cola.put_nowait(json.dumps(evento))

    def audio(self, pcm: np.ndarray):
        self.meter({"event": "media", "media": {"track": "inbound", "payload": base64.b64encode(ulaw_encode(pcm)).decode()}})

    @property
    def n_media(self) -> int:
        return sum(1 for m in self.enviados if m.get("event") == "media")

    @property
    def n_clear(self) -> int:
        return sum(1 for m in self.enviados if m.get("event") == "clear")


class AgenteFalso:
    """Sustituye al modelo: dice una frase y se despide."""
    instancias: list = []

    def __init__(self, carta, transferencia=False):
        self.historial, self.tools_turno = [], []
        self.pedido_confirmado = None
        self.transferencia_solicitada = None
        self.telefono_cliente = None
        self.recibido: list[str] = []
        self.cancelado_visto = False
        AgenteFalso.instancias.append(self)

    def saludo_inicial(self):
        return "Hola, buenas noches, Pizzería Prueba."

    def chat_stream(self, mensaje, cancelar=None):
        self.recibido.append(mensaje)
        yield "Vale, te lo apunto ahora mismo."
        yield "Hasta luego, que aproveche."


@pytest.fixture
def sesion(carta, monkeypatch):
    AgenteFalso.instancias.clear()
    colgadas = []

    async def colgar(call_control_id, account_sid=None):
        colgadas.append(call_control_id)
        return True

    async def sintetizar(texto, voz):
        segundos = 3.0 if texto.startswith("Hola") else 0.3  # el saludo dura lo bastante para poder interrumpirlo
        yield np.zeros(int(8000 * segundos), dtype=np.int16)

    monkeypatch.setattr(av, "AgenteLocal", AgenteFalso)
    monkeypatch.setattr(av, "sintetizar_pcm_8k_stream", sintetizar)
    monkeypatch.setattr(av.stt, "transcribir", lambda audio, hotwords, platos: "quiero una pizza")
    monkeypatch.setattr(config, "GUARDAR_LLAMADAS", False)
    monkeypatch.setattr(config, "VOIP_BARGE_IN", True)
    monkeypatch.setattr(config, "VOIP_BARGE_IN_GRACIA_S", 0.0)  # el saludo de prueba se interrumpe al instante
    monkeypatch.setattr(config, "VOIP_VAD", "silero")

    ws = WsFalso()

    async def ejecutar(guion):
        tarea = asyncio.create_task(av.atender_llamada_local(ws, carta, colgar))
        try:
            await asyncio.wait_for(guion(ws), timeout=20)
        finally:
            ws.meter({"event": "stop"})
            await asyncio.wait_for(tarea, timeout=10)
        return colgadas

    ws.colgadas = colgadas
    return ws, ejecutar


async def _esperar(cond, segundos=5.0):
    t0 = time.monotonic()
    while not cond():
        if time.monotonic() - t0 > segundos:
            raise AssertionError("tiempo agotado esperando la condición")
        await asyncio.sleep(0.01)


async def _enviar_audio(ws, pcm, ritmo=0.002):
    """Bloques de 20 ms (como Telnyx), mucho más rápido que el tiempo real."""
    for i in range(0, len(pcm) - 159, 160):
        ws.audio(pcm[i:i + 160])
        await asyncio.sleep(ritmo)


def test_barge_in_corta_el_audio_y_escucha_al_cliente(sesion):
    ws, ejecutar = sesion

    async def guion(ws):
        ws.meter({"event": "start", "start": {"call_control_id": "cc1", "from": "+34600000000", "to": "+34900000000",
                                              "media_format": {"encoding": "PCMU"}}})
        await _esperar(lambda: ws.n_media >= 1)           # el agente está saludando (3 s de audio)
        await _enviar_audio(ws, _voz())                    # el cliente habla por encima del saludo
        await _enviar_audio(ws, np.zeros(8000 * 2, dtype=np.int16))  # y calla: fin de turno
        await _esperar(lambda: AgenteFalso.instancias[0].recibido)
        await _esperar(lambda: ws.colgadas)                # respuesta completa y "hasta luego": cuelga

    colgadas = asyncio.run(ejecutar(guion))
    assert ws.n_clear == 1                                 # se cortó el saludo en Telnyx
    ag = AgenteFalso.instancias[0]
    assert ag.recibido == ["quiero una pizza"]             # y se atendió lo que dijo
    assert colgadas == ["cc1"]                             # tras "hasta luego" se cuelga


def test_sin_barge_in_el_audio_del_cliente_se_ignora_mientras_habla_el_agente(sesion, monkeypatch):
    ws, ejecutar = sesion
    monkeypatch.setattr(config, "VOIP_BARGE_IN", False)

    async def guion(ws):
        ws.meter({"event": "start", "start": {"call_control_id": "cc2", "media_format": {"encoding": "PCMU"}}})
        await _esperar(lambda: ws.n_media >= 1)
        await _enviar_audio(ws, _voz())                    # todo esto cae dentro de los 3 s del saludo
        await asyncio.sleep(0.2)

    asyncio.run(ejecutar(guion))
    assert ws.n_clear == 0
    assert AgenteFalso.instancias[0].recibido == []


def test_ruido_no_interrumpe(sesion):
    ws, ejecutar = sesion
    rng = np.random.default_rng(3)

    async def guion(ws):
        ws.meter({"event": "start", "start": {"call_control_id": "cc3", "media_format": {"encoding": "PCMU"}}})
        await _esperar(lambda: ws.n_media >= 1)
        ruido = rng.normal(0, 1500, 8000 * 2).astype(np.int16)  # ruido de fondo mientras habla el agente
        await _enviar_audio(ws, ruido)
        await asyncio.sleep(0.1)

    asyncio.run(ejecutar(guion))
    assert ws.n_clear == 0


def test_guardar_audio_escribe_wav_y_borrador(tmp_path, monkeypatch):
    from registro_llamada import RegistroLlamada
    monkeypatch.setattr(config, "GUARDAR_AUDIO", True)
    monkeypatch.setattr(config, "LLAMADAS_DIR", str(tmp_path))
    ruta = RegistroLlamada().guardar_audio(np.zeros(16000, dtype=np.float32), "quiero una pizza")
    assert ruta.endswith("turno_01.wav") and os.path.getsize(ruta) == 44 + 32000
    assert open(ruta[:-4] + ".txt", encoding="utf-8").read() == "quiero una pizza\n"
    monkeypatch.setattr(config, "GUARDAR_AUDIO", False)
    assert RegistroLlamada().guardar_audio(np.zeros(10, dtype=np.float32), "x") is None


def _bloques(endpointer, segundos, amplitud):
    """Mete bloques de 20 ms (voz = tono fuerte, silencio = ceros) y devuelve el turno si se cierra."""
    cerrado = None
    for _ in range(int(segundos / 0.02)):
        audio = endpointer.push(np.full(160, amplitud, dtype=np.int16))
        cerrado = audio if audio is not None else cerrado
    return cerrado


def test_endpointer_da_un_borrador_y_lo_anula_si_el_cliente_sigue(monkeypatch):
    monkeypatch.setattr(config, "VOIP_VAD", "rms")
    monkeypatch.setattr(config, "VOIP_SILENCE_DURATION", 0.6)
    monkeypatch.setattr(config, "VOIP_STT_ANTICIPO_S", 0.25)
    ep = av._Endpointer()

    assert _bloques(ep, 1.0, 8000) is None and ep.tomar_borrador() is None     # hablando: aún no hay nada que transcribir
    assert _bloques(ep, 0.3, 0) is None
    borrador = ep.tomar_borrador()
    assert borrador is not None and ep.borrador_vigente and ep.tomar_borrador() is None   # se entrega una sola vez
    _bloques(ep, 0.4, 8000)                                                     # sigue hablando: ese borrador ya no vale
    assert not ep.borrador_vigente
    turno = _bloques(ep, 0.7, 0)                                                # ahora sí calla
    segundo = ep.tomar_borrador()
    assert turno is not None and ep.cerro_con_borrador
    assert segundo is None                                                      # reset() al cerrar: no queda borrador colgando
    assert len(turno) > len(borrador)

    monkeypatch.setattr(config, "VOIP_STT_ANTICIPO_S", 0.0)                     # desactivado: como antes
    ep = av._Endpointer()
    _bloques(ep, 1.0, 8000)
    assert _bloques(ep, 0.7, 0) is not None and not ep.cerro_con_borrador


def test_turno_usa_la_transcripcion_anticipada_una_sola_vez(sesion, monkeypatch):
    ws, ejecutar = sesion
    llamadas = []

    def transcribir(audio, hotwords, platos):
        llamadas.append(len(audio) / 16000)
        return "quiero una pizza"

    monkeypatch.setattr(av.stt, "transcribir", transcribir)
    monkeypatch.setattr(config, "VOIP_BARGE_IN", False)
    monkeypatch.setattr(config, "VOIP_STT_ANTICIPO_S", 0.25)

    async def guion(ws):
        ws.meter({"event": "start", "start": {"call_control_id": "cc5", "media_format": {"encoding": "PCMU"}}})
        await _esperar(lambda: ws.n_media >= 1)
        await asyncio.sleep(3.2)                           # termina el saludo (3 s) y el agente vuelve a escuchar
        await _enviar_audio(ws, _voz())
        await _enviar_audio(ws, np.zeros(8000 * 2, dtype=np.int16))
        await _esperar(lambda: ws.colgadas)

    asyncio.run(ejecutar(guion))
    assert AgenteFalso.instancias[0].recibido == ["quiero una pizza"]
    assert len(llamadas) == 1                              # el borrador sirvió: no se volvió a transcribir el turno entero


def test_frase_fija_se_sintetiza_una_vez(monkeypatch):
    sintesis = []

    async def sintetizar(texto, voz):
        sintesis.append(texto)
        av.tts_pcm.ultima_sintesis_ok = texto != "cortada"
        yield np.ones(800, dtype=np.int16)
        yield np.ones(800, dtype=np.int16)

    async def decir(texto):
        return [p async for p in av._sintetizar(texto, "voz")]

    monkeypatch.setattr(av, "sintetizar_pcm_8k_stream", sintetizar)
    monkeypatch.setattr(config, "TTS_CACHE_FRASES", True)
    monkeypatch.setattr(av, "_frases_fijas", {"Vale, un momentito.", "cortada"})
    monkeypatch.setattr(av, "_audio_fijo", {})

    assert sum(len(p) for p in asyncio.run(decir("Vale, un momentito."))) == 1600
    repetida = asyncio.run(decir("Vale, un momentito."))
    assert len(repetida) == 1 and len(repetida[0]) == 1600 and sintesis == ["Vale, un momentito."]
    asyncio.run(decir("Una frase del modelo."))            # lo que no es fijo se sintetiza siempre
    asyncio.run(decir("Una frase del modelo."))
    asyncio.run(decir("cortada"))                          # un audio incompleto o de respaldo no se guarda
    asyncio.run(decir("cortada"))
    assert sintesis.count("Una frase del modelo.") == 2 and sintesis.count("cortada") == 2


def test_frase_repregunta_repite_la_ultima_pregunta():
    assert av.frase_repregunta(1, "Vale. ¿Algo más? Gracias.", False) == "Perdone, no le he oído. ¿Algo más?"
    assert av.frase_repregunta(2, "Vale. ¿Algo más?", False) == av._FRASE_SIGUE_AHI
    assert av.frase_repregunta(1, "Se lo apunto.", False) == av._FRASE_SIGUE_AHI
    assert av.frase_repregunta(1, "¿Algo más?", True) == av._FRASE_NO_ENTENDIDO


def test_endpointer_marca_la_voz_demasiado_corta(monkeypatch):
    monkeypatch.setattr(config, "VOIP_VAD", "rms")
    monkeypatch.setattr(config, "VOIP_MIN_SPEECH", 0.35)
    monkeypatch.setattr(config, "VOIP_STT_ANTICIPO_S", 0.0)
    ep = av._Endpointer()
    _bloques(ep, 0.2, 8000)                       # un "sí" seco: menos que VOIP_MIN_SPEECH
    assert _bloques(ep, 1.0, 0) is None and ep.descartado_corto


def test_si_el_cliente_calla_se_le_repregunta_y_al_final_se_cuelga(sesion, monkeypatch):
    ws, ejecutar = sesion
    dichos = []
    sintetizar_falso = av.sintetizar_pcm_8k_stream

    async def sintetizar(texto, voz):
        dichos.append(texto)
        async for pcm in sintetizar_falso(texto, voz):
            yield pcm

    monkeypatch.setattr(av, "sintetizar_pcm_8k_stream", sintetizar)
    monkeypatch.setattr(config, "TTS_CACHE_FRASES", False)
    monkeypatch.setattr(config, "VOIP_REPREGUNTA_S", 0.3)
    monkeypatch.setattr(config, "VOIP_MAX_REPREGUNTAS", 2)

    async def guion(ws):
        ws.meter({"event": "start", "start": {"call_control_id": "cc9", "media_format": {"encoding": "PCMU"}}})
        await _esperar(lambda: ws.colgadas, segundos=10)

    colgadas = asyncio.run(ejecutar(guion))
    assert dichos[1:] == [av._FRASE_SIGUE_AHI, av._FRASE_SIGUE_AHI, av._FRASE_COLGAR_SILENCIO]
    assert colgadas == ["cc9"]
