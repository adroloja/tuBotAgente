"""
Respaldo en la nube para cuando el servidor local no da abasto: STT con Deepgram (Nova-3) y TTS con Cartesia (Sonic),
con la misma voz clonada de TTS_REF_WAV.

Cuándo entra (config.py, sección RESPALDO EN LA NUBE):
  - Por llamada: con RESPALDO_MAX_LLAMADAS_LOCALES llamadas ya en los motores locales, la nueva va entera a la nube.
  - Por turno: si el motor local falla o tarda más de STT_/TTS_RESPALDO_ESPERA_S, esa frase va a la nube, y el resto
    de la llamada también (que el cliente no oiga alternar dos motores).
El estado de cada llamada viaja en un ContextVar: lo ven las tareas y los hilos (asyncio.to_thread) de esa llamada.

Herramientas:
  py nube.py clonar [WAV] [--nombre N] [--acento castilian]   crea la voz en Cartesia e imprime CARTESIA_VOICE_ID
  py nube.py probar ["texto"]                                 sintetiza con Cartesia, lo guarda en nube_prueba.wav
                                                              y lo transcribe con Deepgram (prueba de las dos claves)
"""
import contextvars
import io
import threading
import wave
from typing import AsyncIterator

import httpx
import numpy as np

import config


# ── Estado por llamada ────────────────────────────────────────────────────

class EstadoLlamada:
    def __init__(self, stt_nube: bool, tts_nube: bool, cuenta_local: bool):
        self.stt_nube = stt_nube        # el STT de esta llamada va a Deepgram
        self.tts_nube = tts_nube        # el TTS de esta llamada va a Cartesia
        self.cuenta_local = cuenta_local
        self.motivos: list[str] = []    # por qué se pasó a la nube (para el registro de la llamada)
        self.stt_usado: str | None = None   # motor del último STT (para el log)

    def pasar_a_nube(self, que: str, motivo: str):
        if que == "stt" and not self.stt_nube:
            self.stt_nube = True
            self.motivos.append(f"stt: {motivo}")
        elif que == "tts" and not self.tts_nube:
            self.tts_nube = True
            self.motivos.append(f"tts: {motivo}")

    def resumen(self) -> dict:
        return {"stt_nube": self.stt_nube, "tts_nube": self.tts_nube, "motivos": self.motivos}


_llamada: contextvars.ContextVar[EstadoLlamada | None] = contextvars.ContextVar("llamada_nube", default=None)
_lock = threading.Lock()
_activas_locales = 0


def stt_disponible() -> bool:
    return config.STT_RESPALDO == "deepgram" and bool(config.DEEPGRAM_API_KEY)


def tts_disponible() -> bool:
    return config.TTS_RESPALDO == "cartesia" and bool(config.CARTESIA_API_KEY and config.CARTESIA_VOICE_ID)


def empezar_llamada() -> EstadoLlamada:
    """Decide si la llamada que empieza cabe en los motores locales o va a la nube, y la deja como la actual."""
    global _activas_locales
    with _lock:
        limite = config.RESPALDO_MAX_LLAMADAS_LOCALES
        lleno = limite > 0 and _activas_locales >= limite
        stt_n, tts_n = lleno and stt_disponible(), lleno and tts_disponible()
        cuenta_local = not (stt_n and tts_n)   # si algo sigue en local, ocupa sitio
        if cuenta_local:
            _activas_locales += 1
    e = EstadoLlamada(stt_n, tts_n, cuenta_local)
    if lleno and (stt_n or tts_n):
        e.motivos.append(f"ya había {limite} llamadas en los motores locales")
    _llamada.set(e)
    return e


def terminar_llamada(e: EstadoLlamada):
    global _activas_locales
    if e.cuenta_local:
        with _lock:
            _activas_locales -= 1
        e.cuenta_local = False


def llamada_actual() -> EstadoLlamada | None:
    return _llamada.get()


def llamadas_locales() -> int:
    return _activas_locales


# ── Deepgram (STT) ────────────────────────────────────────────────────────

_http_dg: httpx.Client | None = None
_MAX_KEYTERMS = 40   # el límite de Deepgram es de 500 tokens entre todas


def _cliente_deepgram() -> httpx.Client:
    global _http_dg
    if _http_dg is None:
        _http_dg = httpx.Client(base_url=config.DEEPGRAM_URL, timeout=httpx.Timeout(15, connect=3))
    return _http_dg


def _wav16k(audio: np.ndarray) -> bytes:
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(pcm.tobytes())
    return buf.getvalue()


def transcribir_deepgram(audio: np.ndarray, keyterms: list[str] | None = None) -> str:
    """Audio float32 mono a 16 kHz → texto (petición de audio pregrabado: el turno ya viene cerrado por el VAD)."""
    params = [("model", config.DEEPGRAM_MODEL), ("language", config.DEEPGRAM_LANG), ("smart_format", "true")]
    if config.DEEPGRAM_KEYTERMS and keyterms:
        params += [("keyterm", k) for k in dict.fromkeys(keyterms) if k.strip()][:_MAX_KEYTERMS]
    r = _cliente_deepgram().post("/v1/listen", params=params, content=_wav16k(audio),
                                 headers={"Authorization": f"Token {config.DEEPGRAM_API_KEY}", "Content-Type": "audio/wav"})
    if r.status_code != 200:
        raise RuntimeError(f"Deepgram: HTTP {r.status_code} {r.text[:300]}")
    canales = (r.json().get("results") or {}).get("channels") or []
    alternativas = canales[0].get("alternatives") if canales else None
    return ((alternativas[0].get("transcript") if alternativas else "") or "").strip()


# ── Cartesia (TTS) ────────────────────────────────────────────────────────

def _cabeceras_cartesia() -> dict:
    return {"Authorization": f"Bearer {config.CARTESIA_API_KEY}", "Cartesia-Version": config.CARTESIA_VERSION}


async def stream_cartesia(texto: str, cliente: httpx.AsyncClient) -> AsyncIterator[tuple[np.ndarray, int]]:
    """Trozos int16 mono según llegan, con la voz clonada CARTESIA_VOICE_ID."""
    sr = config.CARTESIA_SAMPLE_RATE
    cuerpo = {"model_id": config.CARTESIA_MODEL, "transcript": texto, "voice": {"id": config.CARTESIA_VOICE_ID},
              "language": config.CARTESIA_LANG,
              "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": sr}}
    resto = b""
    async with cliente.stream("POST", config.CARTESIA_URL + "/tts/bytes", json=cuerpo, headers=_cabeceras_cartesia()) as r:
        if r.status_code != 200:
            raise RuntimeError(f"Cartesia: HTTP {r.status_code} {(await r.aread())[:300]!r}")
        async for b in r.aiter_bytes():
            b = resto + b
            n = len(b) // 2 * 2
            resto = b[n:]
            if n:
                yield np.frombuffer(b[:n], dtype=np.int16), sr


def clonar_voz(wav: str, nombre: str, acento: str | None = None) -> str:
    """Sube el WAV de referencia a Cartesia y devuelve el id de la voz nueva."""
    datos = {"name": nombre, "language": config.CARTESIA_LANG}
    if acento:
        datos["accent"] = acento
    with open(wav, "rb") as f:
        r = httpx.post(config.CARTESIA_URL + "/voices/clone", headers=_cabeceras_cartesia(), data=datos,
                       files={"clip": (wav.replace("\\", "/").rsplit("/", 1)[-1], f, "audio/wav")}, timeout=120)
    if r.status_code != 200:
        raise RuntimeError(f"Cartesia: HTTP {r.status_code} {r.text[:300]}")
    return r.json()["id"]


# ── Línea de comandos ─────────────────────────────────────────────────────

def _main():
    import argparse
    import asyncio
    import os
    import time

    ap = argparse.ArgumentParser(description="Respaldo en la nube (Deepgram + Cartesia)")
    sub = ap.add_subparsers(dest="orden", required=True)
    c = sub.add_parser("clonar", help="crea la voz clonada en Cartesia a partir de TTS_REF_WAV")
    c.add_argument("wav", nargs="?", default=None)
    c.add_argument("--nombre", default="Agente pizzería")
    c.add_argument("--acento", default="castilian", help="castilian, mexican, argentinian... (vacío = el que detecte)")
    p = sub.add_parser("probar", help="sintetiza con Cartesia y transcribe con Deepgram")
    p.add_argument("texto", nargs="?", default="Hola, buenas tardes. Son doce euros con cincuenta. ¿Para recoger o a domicilio?")
    a = ap.parse_args()

    if a.orden == "clonar":
        if not config.CARTESIA_API_KEY:
            raise SystemExit("Falta CARTESIA_API_KEY en .env")
        wav = a.wav or config.TTS_REF_WAV
        if not os.path.isabs(wav):
            wav = os.path.join(os.path.dirname(os.path.abspath(__file__)), wav)
        voz = clonar_voz(wav, a.nombre, a.acento or None)
        print(f"Voz creada a partir de {wav}. Pon en el .env:\n  CARTESIA_VOICE_ID={voz}")
        return

    from scipy.io import wavfile
    trozos, t0, ttfa = [], time.perf_counter(), None

    async def sintetizar():
        nonlocal ttfa
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=5)) as cli:
            async for pcm, sr in stream_cartesia(a.texto, cli):
                ttfa = ttfa or time.perf_counter() - t0
                trozos.append(pcm)
        return sr

    sr = asyncio.run(sintetizar())
    audio = np.concatenate(trozos)
    wavfile.write("nube_prueba.wav", sr, audio)
    print(f"Cartesia: primer audio a los {1000 * ttfa:.0f} ms, {len(audio) / sr:.1f}s de audio → nube_prueba.wav")
    if config.DEEPGRAM_API_KEY:
        from audio_telefonia import resample
        a16 = resample(audio, sr, 16000).astype(np.float32) / 32768.0
        t0 = time.perf_counter()
        texto = transcribir_deepgram(a16)
        print(f"Deepgram ({time.perf_counter() - t0:.2f}s): {texto}")


if __name__ == "__main__":
    _main()
