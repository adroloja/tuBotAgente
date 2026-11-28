"""
Cliente de Chatterbox Multilingual (clonado de voz). El modelo corre en un servidor aparte
(servers/chatterbox_server.py: PyTorch + Python 3.11, mejor en su propio entorno) y aquí solo se envía el texto.

Protocolo: POST {CHATTERBOX_URL}/tts  JSON {"text": "...", "lang": "es"}
Respuesta: cuerpo = PCM int16 mono; cabeceras X-Sample-Rate y X-Proceso-S (tiempo de GPU en el servidor).
La voz a clonar se fija en el servidor (--voz referencia.wav), no en cada petición.
"""
import threading
import time

import httpx
import numpy as np

import config

_http: httpx.Client | None = None
_lock = threading.Lock()
ultimas_metricas: dict = {}   # de la última síntesis: proceso_s (GPU del servidor), red_s, audio_s


def _cliente() -> httpx.Client:
    global _http
    with _lock:
        if _http is None:
            _http = httpx.Client(base_url=config.CHATTERBOX_URL, timeout=httpx.Timeout(60, connect=3))
        return _http


def sintetizar(texto: str) -> tuple[np.ndarray, int]:
    """Audio int16 a la frecuencia nativa del modelo. El texto debe venir ya limpio y con los precios en palabras."""
    t0 = time.perf_counter()
    resp = _cliente().post("/tts", json={"text": texto, "lang": config.CHATTERBOX_LANG})
    resp.raise_for_status()
    total = time.perf_counter() - t0
    sr = int(resp.headers["X-Sample-Rate"])
    proceso = float(resp.headers.get("X-Proceso-S", 0.0))
    pcm = np.frombuffer(resp.content, dtype=np.int16)
    ultimas_metricas.clear()
    ultimas_metricas.update({"proceso_s": proceso, "red_s": max(total - proceso, 0.0), "audio_s": len(pcm) / sr})
    return pcm, sr


def precalentar() -> float:
    """Comprueba el servidor y hace una síntesis corta (la primera de PyTorch es mucho más lenta). Devuelve segundos."""
    _cliente().get("/salud").raise_for_status()
    t0 = time.perf_counter()
    pcm, _ = sintetizar("Hola, buenas noches.")
    if not len(pcm):
        raise RuntimeError("Chatterbox no produjo audio")
    return time.perf_counter() - t0
