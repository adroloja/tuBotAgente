"""Clientes de los servidores Nemotron y Chatterbox contra servidores simulados."""
import asyncio

import httpx
import numpy as np
import pytest

import config
import stt
import stt_nemotron
import tts_chatterbox
import tts_pcm


def test_nemotron_envia_pcm16_y_devuelve_texto(monkeypatch):
    visto = {}

    def manejador(req: httpx.Request) -> httpx.Response:
        visto["bytes"], visto["lang"] = req.content, req.url.params["lang"]
        return httpx.Response(200, json={"text": " quiero una margarita ", "audio_s": 1.0, "proceso_s": 0.12})

    monkeypatch.setattr(stt_nemotron, "_http", httpx.Client(base_url="http://x", transport=httpx.MockTransport(manejador)))
    monkeypatch.setattr(config, "STT_MOTOR", "nemotron")
    monkeypatch.setattr(config, "NEMOTRON_LANG", "es-ES")

    texto = stt.transcribir(np.full(16000, 0.5, dtype=np.float32), platos=["Margarita"])

    assert texto == "quiero una margarita"          # pasa por el mismo post-proceso que Whisper
    assert len(visto["bytes"]) == 32000 and visto["lang"] == "es-ES"
    assert np.frombuffer(visto["bytes"], dtype=np.int16)[0] == 16383
    assert stt_nemotron.ultimas_metricas["proceso_s"] == 0.12 and stt_nemotron.ultimas_metricas["red_s"] >= 0


def test_nemotron_sin_texto_devuelve_none(monkeypatch):
    monkeypatch.setattr(stt_nemotron, "_http", httpx.Client(
        base_url="http://x", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"text": ""}))))
    monkeypatch.setattr(config, "STT_MOTOR", "nemotron")
    assert stt.transcribir(np.zeros(16000, dtype=np.float32)) is None


def test_qwen3asr_envia_contexto_de_pizzas_y_corrige_platos(monkeypatch):
    visto = {}

    def manejador(req: httpx.Request) -> httpx.Response:
        visto["lang"], visto["context"] = req.url.params["lang"], req.url.params.get("context")
        return httpx.Response(200, json={"text": "quiero una prosciuto", "audio_s": 1.0, "proceso_s": 0.3})

    class CartaFalsa:
        _categorias = [{"categoria": "Pizzas", "platos": [{"nombre": "Prosciutto"}, {"nombre": "Pilarina"},
                                                          {"nombre": "Vieja", "disponible": False}]},
                       {"categoria": "Postres", "platos": [{"nombre": "Profiteroles"}]}]

    monkeypatch.setattr(stt, "_http_qwen3asr", httpx.Client(base_url="http://x", transport=httpx.MockTransport(manejador)))
    monkeypatch.setattr(config, "STT_MOTOR", "qwen3asr")
    monkeypatch.setattr(stt, "contexto_asr", [])   # fijar_contexto lo rellena: que no pase a otros tests
    stt.fijar_contexto(CartaFalsa())

    texto = stt.transcribir(np.full(16000, 0.5, dtype=np.float32), platos=["Prosciutto"])

    assert visto == {"lang": "Spanish", "context": "Prosciutto, Pilarina"}   # solo pizzas disponibles
    assert texto == "quiero una Prosciutto"                                  # mismo post-proceso que Whisper
    assert stt.ultimas_metricas["proceso_s"] == 0.3


_PIZZAS = ["Margarita", "Vegetariana", "4 Quesos", "Prosciutto", "Pepperoni", "Barbacoa", "4 Estaciones", "Carbonara"]


def _qwen3asr_falso(monkeypatch, respuestas):
    """Servidor que devuelve el contexto si se lo pasan (como en la llamada del 26/11) y `respuestas[1]` si no."""
    vistos = []

    def manejador(req: httpx.Request) -> httpx.Response:
        contexto = req.url.params.get("context")
        vistos.append(contexto)
        return httpx.Response(200, json={"text": respuestas[0] if contexto else respuestas[1], "proceso_s": 0.3})

    monkeypatch.setattr(stt, "_http_qwen3asr", httpx.Client(base_url="http://x", transport=httpx.MockTransport(manejador)))
    monkeypatch.setattr(config, "STT_MOTOR", "qwen3asr")
    monkeypatch.setattr(stt, "contexto_asr", list(_PIZZAS))
    return vistos


def test_qwen3asr_que_copia_el_contexto_se_repite_sin_el(monkeypatch):
    vistos = _qwen3asr_falso(monkeypatch, [", ".join(_PIZZAS), "Pedro, para recoger"])
    assert stt.transcribir(np.full(17600, 0.5, dtype=np.float32)) == "Pedro, para recoger"
    assert vistos == [", ".join(_PIZZAS), None]


def test_qwen3asr_que_sigue_copiando_se_descarta(monkeypatch):
    _qwen3asr_falso(monkeypatch, [", ".join(_PIZZAS), ", ".join(_PIZZAS)])
    assert stt.transcribir(np.full(17600, 0.5, dtype=np.float32)) is None


def test_eco_del_contexto_no_salta_con_pedidos_reales():
    assert not stt._es_eco_del_contexto("una margarita, una barbacoa, una carbonara y una 4 quesos", _PIZZAS, 4.0)
    assert not stt._es_eco_del_contexto("margarita vegetariana y 4 quesos", _PIZZAS, 2.0)   # solo 3 seguidas
    assert stt._es_eco_del_contexto("Margarita, Vegetariana, 4 Quesos, Prosciutto", _PIZZAS, 3.0)
    assert stt._es_eco_del_contexto("quiero una pizza mediana con jamón y champiñones por favor", [], 1.0)  # 10 pal/s


def _servidor_tts(monkeypatch, sr=24000, segundos=1.0):
    pcm = (np.sin(np.linspace(0, 440 * 6.28, int(sr * segundos))) * 8000).astype(np.int16)
    visto = {}

    def manejador(req: httpx.Request) -> httpx.Response:
        visto["json"] = req.read()
        return httpx.Response(200, content=pcm.tobytes(), headers={"X-Sample-Rate": str(sr), "X-Proceso-S": "0.40"})

    monkeypatch.setattr(tts_chatterbox, "_http", httpx.Client(base_url="http://x", transport=httpx.MockTransport(manejador)))
    return visto


def test_chatterbox_devuelve_pcm_y_metricas(monkeypatch):
    visto = _servidor_tts(monkeypatch)
    pcm, sr = tts_chatterbox.sintetizar("Hola")
    assert sr == 24000 and len(pcm) == 24000
    assert b'"lang":"es"' in visto["json"].replace(b" ", b"")
    assert tts_chatterbox.ultimas_metricas["proceso_s"] == 0.40 and tts_chatterbox.ultimas_metricas["audio_s"] == 1.0


def test_chatterbox_en_la_cadena_de_telefonia_sale_a_8k(monkeypatch):
    _servidor_tts(monkeypatch)
    monkeypatch.setattr(config, "TTS_MOTOR", "chatterbox")
    pcm = asyncio.run(tts_pcm.sintetizar_pcm_8k("Son 6,50€", "es-ES-ElviraNeural"))
    assert pcm.dtype == np.int16 and abs(len(pcm) - 8000) < 100   # 1 s de audio a 8 kHz


def test_chatterbox_caido_cae_a_edge(monkeypatch):
    monkeypatch.setattr(tts_chatterbox, "_http", httpx.Client(
        base_url="http://x", transport=httpx.MockTransport(lambda r: httpx.Response(500, json={"error": "boom"}))))
    monkeypatch.setattr(config, "TTS_MOTOR", "chatterbox")

    async def edge(texto, voz):
        return np.ones(80, dtype=np.int16)

    monkeypatch.setattr(tts_pcm, "_sintetizar_edge", edge)
    assert len(asyncio.run(tts_pcm.sintetizar_pcm_8k("Hola", "v"))) == 80   # la llamada nunca se queda muda
