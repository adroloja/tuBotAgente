"""
Cliente de Nemotron ASR Streaming. El modelo corre en un servidor aparte (servers/nemotron_server.py, en WSL2/Linux:
NeMo no está soportado en Windows) y aquí solo se envía el audio por HTTP.

Protocolo: POST {NEMOTRON_URL}/transcribe con el cuerpo = PCM int16 mono 16 kHz.
Respuesta: {"text": "...", "audio_s": 3.2, "proceso_s": 0.12, "lang": "es-ES"}
"""
import threading

import httpx
import numpy as np

import config

_http: httpx.Client | None = None
_lock = threading.Lock()
ultimas_metricas: dict = {}   # del último transcribir(): proceso_s (GPU del servidor), red_s (resto), audio_s


def _cliente() -> httpx.Client:
    global _http
    with _lock:
        if _http is None:
            _http = httpx.Client(base_url=config.NEMOTRON_URL, timeout=httpx.Timeout(30, connect=3))
        return _http


def transcribir(audio: np.ndarray) -> str | None:
    """audio: float32 mono 16 kHz en [-1, 1]. Devuelve el texto o None si el servidor no reconoce nada."""
    import time
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
    t0 = time.perf_counter()
    resp = _cliente().post("/transcribe", content=pcm, params={"lang": config.NEMOTRON_LANG},
                           headers={"Content-Type": "application/octet-stream"})
    resp.raise_for_status()
    datos = resp.json()
    total = time.perf_counter() - t0
    ultimas_metricas.clear()
    ultimas_metricas.update({
        "audio_s": datos.get("audio_s"),
        "proceso_s": datos.get("proceso_s"),
        "red_s": max(total - (datos.get("proceso_s") or 0.0), 0.0),
    })
    return (datos.get("text") or "").strip() or None


def precalentar() -> float:
    """Comprueba que el servidor responde y hace una transcripción de silencio (calienta CUDA). Devuelve segundos."""
    import time
    _cliente().get("/salud").raise_for_status()
    t0 = time.perf_counter()
    transcribir(np.zeros(16000, dtype=np.float32))
    return time.perf_counter() - t0
