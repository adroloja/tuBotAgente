"""Respaldo en la nube (nube.py): Deepgram y Cartesia contra servidores simulados, y cuándo se pasa a ellos."""
import asyncio
import time
import wave
import io

import httpx
import numpy as np
import pytest

import config
import nube
import stt
import tts_pcm
import tts_stream


@pytest.fixture(autouse=True)
def _nube_configurada(monkeypatch):
    monkeypatch.setattr(config, "STT_RESPALDO", "deepgram")
    monkeypatch.setattr(config, "TTS_RESPALDO", "cartesia")
    monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "dg-clave")
    monkeypatch.setattr(config, "CARTESIA_API_KEY", "sk_car_clave")
    monkeypatch.setattr(config, "CARTESIA_VOICE_ID", "voz-123")
    monkeypatch.setattr(config, "CARTESIA_SAMPLE_RATE", 8000)
    monkeypatch.setattr(config, "TTS_TONO_CALMADO", False)
    monkeypatch.setattr(config, "TTS_GANANCIA", 1.0)
    monkeypatch.setattr(stt, "contexto_asr", [])
    monkeypatch.setattr(nube, "_activas_locales", 0)
    token = nube._llamada.set(None)   # empezar_llamada() fuera de asyncio deja el estado en el contexto del test
    yield
    nube._llamada.reset(token)


def _deepgram(monkeypatch, texto="quiero una margarida"):
    visto = {}

    def manejador(req: httpx.Request) -> httpx.Response:
        visto["auth"], visto["tipo"] = req.headers["authorization"], req.headers["content-type"]
        visto["params"] = list(req.url.params.multi_items())
        visto["wav"] = req.content
        return httpx.Response(200, json={"results": {"channels": [{"alternatives": [{"transcript": texto}]}]}})

    monkeypatch.setattr(nube, "_http_dg", httpx.Client(base_url="http://dg", transport=httpx.MockTransport(manejador)))
    return visto


# ── STT ───────────────────────────────────────────────────────────────────

def test_deepgram_envia_wav_con_token_y_keyterms(monkeypatch):
    visto = _deepgram(monkeypatch)
    monkeypatch.setattr(config, "STT_MOTOR", "deepgram")
    monkeypatch.setattr(stt, "contexto_asr", ["Margarita", "Barbacoa"])

    texto = stt.transcribir(np.full(16000, 0.5, dtype=np.float32), platos=["Margarita"])

    assert texto == "quiero una Margarita"   # mismo post-proceso que los motores locales
    assert visto["auth"] == "Token dg-clave" and visto["tipo"] == "audio/wav"
    assert ("model", "nova-3") in visto["params"] and ("language", "es") in visto["params"]
    assert [v for k, v in visto["params"] if k == "keyterm"] == ["Margarita", "Barbacoa"]
    with wave.open(io.BytesIO(visto["wav"])) as w:
        assert w.getframerate() == 16000 and w.getnframes() == 16000


def test_stt_local_que_falla_pasa_a_deepgram_el_resto_de_la_llamada(monkeypatch):
    _deepgram(monkeypatch, "para recoger")
    monkeypatch.setattr(config, "STT_MOTOR", "parakeet")
    llamadas_local = []

    def roto(audio):
        llamadas_local.append(1)
        raise RuntimeError("CUDA out of memory")

    monkeypatch.setattr(stt, "_transcribir_parakeet", roto)

    def una_llamada():
        e = nube.empezar_llamada()
        try:
            primero = stt.transcribir(np.zeros(8000, dtype=np.float32))
            segundo = stt.transcribir(np.zeros(8000, dtype=np.float32))
            return e, primero, segundo
        finally:
            nube.terminar_llamada(e)

    import contextvars
    e, primero, segundo = contextvars.copy_context().run(una_llamada)
    assert primero == segundo == "para recoger"
    assert e.stt_nube and e.stt_usado == "deepgram" and "CUDA" in e.motivos[0]
    assert len(llamadas_local) == 1   # el segundo turno ya no prueba el local


def test_stt_local_lento_pasa_a_deepgram(monkeypatch):
    _deepgram(monkeypatch, "dos pizzas")
    monkeypatch.setattr(config, "STT_MOTOR", "parakeet")
    monkeypatch.setattr(config, "STT_RESPALDO_ESPERA_S", 0.2)
    monkeypatch.setattr(stt, "_transcribir_parakeet", lambda audio: time.sleep(1.0) or "tarde")
    t0 = time.perf_counter()
    assert stt.transcribir(np.zeros(8000, dtype=np.float32)) == "dos pizzas"
    assert time.perf_counter() - t0 < 0.9


def test_sin_respaldo_el_stt_local_va_como_antes(monkeypatch):
    monkeypatch.setattr(config, "STT_RESPALDO", "")
    monkeypatch.setattr(config, "STT_MOTOR", "parakeet")
    monkeypatch.setattr(stt, "_transcribir_parakeet", lambda audio: "hola")
    assert stt.transcribir(np.zeros(8000, dtype=np.float32)) == "hola"


# ── TTS ───────────────────────────────────────────────────────────────────

def _cartesia(monkeypatch, segundos=0.5):
    visto = {"n": 0}
    pcm = (np.sin(np.linspace(0, 440 * 6.28, int(8000 * segundos))) * 8000).astype(np.int16)

    def manejador(req: httpx.Request) -> httpx.Response:
        import json
        visto["n"] += 1
        visto["url"], visto["auth"] = str(req.url), req.headers["authorization"]
        visto["version"], visto["json"] = req.headers["cartesia-version"], json.loads(req.content)
        return httpx.Response(200, content=pcm.tobytes())

    monkeypatch.setattr(tts_stream, "_cliente", lambda: httpx.AsyncClient(transport=httpx.MockTransport(manejador)))
    return visto


async def _todo(texto="Son 6,50€"):
    trozos = [t async for t in tts_pcm.sintetizar_pcm_8k_stream(texto, "v")]
    return np.concatenate(trozos) if trozos else np.zeros(0, dtype=np.int16)


def _en_llamada(corutina_factory):
    """Ejecuta como si fuera una llamada (estado de nube en el contexto) y devuelve (resultado, estado)."""
    async def envoltura():
        e = nube.empezar_llamada()
        try:
            return await corutina_factory(), e
        finally:
            nube.terminar_llamada(e)
    return asyncio.run(envoltura())


def test_cartesia_peticion_con_voz_clonada(monkeypatch):
    visto = _cartesia(monkeypatch)
    monkeypatch.setattr(config, "TTS_MOTOR", "cartesia")
    pcm = asyncio.run(_todo())
    assert abs(len(pcm) - 4000) < 100
    assert visto["url"].endswith("/tts/bytes") and visto["auth"] == "Bearer sk_car_clave"
    j = visto["json"]
    assert j["voice"] == {"id": "voz-123"} and j["language"] == "es" and j["transcript"] == "Son seis euros con cincuenta"
    assert j["output_format"] == {"container": "raw", "encoding": "pcm_s16le", "sample_rate": 8000}


def test_tts_local_que_falla_pasa_a_cartesia_y_no_se_cachea(monkeypatch):
    visto = _cartesia(monkeypatch)
    monkeypatch.setattr(config, "TTS_MOTOR", "piper")

    async def roto(texto):
        raise RuntimeError("servidor caído")
        yield

    monkeypatch.setattr(tts_stream, "_stream_piper", roto)
    pcm, e = _en_llamada(_todo)
    assert len(pcm) and visto["n"] == 1
    assert e.tts_nube and tts_pcm.ultima_sintesis_ok is False


def test_tts_local_lento_pasa_a_cartesia_el_resto_de_la_llamada(monkeypatch):
    visto = _cartesia(monkeypatch)
    monkeypatch.setattr(config, "TTS_MOTOR", "piper")
    monkeypatch.setattr(config, "TTS_RESPALDO_ESPERA_S", 0.2)
    intentos = []

    async def lento(texto):
        intentos.append(texto)
        await asyncio.sleep(5)
        yield np.ones(800, dtype=np.int16), 8000

    monkeypatch.setattr(tts_stream, "_stream_piper", lento)

    async def dos_frases():
        t0 = time.perf_counter()
        a = await _todo("Hola.")
        b = await _todo("¿Algo más?")
        return a, b, time.perf_counter() - t0

    (a, b, dur), e = _en_llamada(dos_frases)
    assert len(a) and len(b) and dur < 1.5
    assert len(intentos) == 1 and visto["n"] == 2   # la 2.ª frase va directa a Cartesia
    assert e.tts_nube and "sin audio" in e.motivos[0]


def test_tts_local_rapido_no_toca_la_nube(monkeypatch):
    visto = _cartesia(monkeypatch)
    monkeypatch.setattr(config, "TTS_MOTOR", "piper")

    async def bien(texto):
        yield np.ones(800, dtype=np.int16) * 1000, 8000

    monkeypatch.setattr(tts_stream, "_stream_piper", bien)
    pcm, e = _en_llamada(_todo)
    assert len(pcm) and visto["n"] == 0 and not e.tts_nube and tts_pcm.ultima_sintesis_ok


def test_cartesia_tambien_caido_acaba_en_edge(monkeypatch):
    monkeypatch.setattr(tts_stream, "_cliente", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom"))))
    monkeypatch.setattr(config, "TTS_MOTOR", "piper")

    async def roto(texto):
        raise RuntimeError("caído")
        yield

    async def edge(texto, voz):
        return np.ones(80, dtype=np.int16)

    monkeypatch.setattr(tts_stream, "_stream_piper", roto)
    monkeypatch.setattr(tts_pcm, "_sintetizar_edge", edge)
    pcm, _ = _en_llamada(_todo)
    assert len(pcm) == 80   # la llamada nunca se queda muda


# ── Límite de llamadas locales ────────────────────────────────────────────

def test_a_partir_del_limite_las_llamadas_van_enteras_a_la_nube(monkeypatch):
    monkeypatch.setattr(config, "RESPALDO_MAX_LLAMADAS_LOCALES", 2)
    a, b = nube.empezar_llamada(), nube.empezar_llamada()
    c = nube.empezar_llamada()
    assert not (a.stt_nube or a.tts_nube or b.stt_nube or b.tts_nube)
    assert c.stt_nube and c.tts_nube and nube.llamadas_locales() == 2
    nube.terminar_llamada(c)
    nube.terminar_llamada(a)
    d = nube.empezar_llamada()   # se liberó un hueco local
    assert not d.tts_nube and nube.llamadas_locales() == 2
    for x in (b, d):
        nube.terminar_llamada(x)
    assert nube.llamadas_locales() == 0


def test_sin_claves_no_hay_respaldo_aunque_se_llene(monkeypatch):
    monkeypatch.setattr(config, "RESPALDO_MAX_LLAMADAS_LOCALES", 1)
    monkeypatch.setattr(config, "CARTESIA_API_KEY", "")
    monkeypatch.setattr(config, "DEEPGRAM_API_KEY", "")
    a, b = nube.empezar_llamada(), nube.empezar_llamada()
    assert not b.tts_nube and not b.stt_nube and nube.llamadas_locales() == 2
    nube.terminar_llamada(a)
    nube.terminar_llamada(b)
