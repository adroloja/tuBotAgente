"""
Servidor de Qwen3-ASR (Qwen/Qwen3-ASR-0.6B o Qwen/Qwen3-ASR-1.7B). Va en su propio entorno porque qwen-asr fija
versiones de transformers/accelerate que no deben mezclarse con las del agente:

  uv venv -p 3.11 ~/venv-qwen3asr && uv pip install -p ~/venv-qwen3asr/bin/python qwen-asr torch fastapi uvicorn

El agente lo arranca solo con --stt qwen3asr (QWEN3ASR_PYTHON / QWEN3ASR_URL / QWEN3ASR_MODEL del .env).
Mismo protocolo que nemotron_server.py:

  POST /transcribe?lang=Spanish&context=...   cuerpo = PCM int16 mono 16 kHz  →  {"text", "audio_s", "proceso_s", "lang"}
  GET  /salud                                  →  {"ok", "modelo", "pid"}

`context` es texto libre que orienta al modelo (aquí, los nombres de los platos de la carta).

Uso:  python qwen3asr_server.py [--modelo Qwen/Qwen3-ASR-0.6B] [--puerto 8202] [--device cuda:0]
"""
import argparse
import os
import threading
import time

import numpy as np
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()
_modelo = None
_nombre = ""
_lock = threading.Lock()


def cargar(nombre: str, device: str):
    global _modelo, _nombre
    import torch
    from qwen_asr import Qwen3ASRModel

    _modelo = Qwen3ASRModel.from_pretrained(nombre, dtype=torch.bfloat16, device_map=device, max_new_tokens=256)
    _nombre = nombre
    print(f"Modelo {nombre} cargado en {device}, torch {torch.__version__}", flush=True)


def _transcribir(pcm: np.ndarray, lang: str, contexto: str) -> str:
    audio = pcm.astype(np.float32) / 32768.0
    res = _modelo.transcribe(audio=(audio, 16000), language=lang or None, context=contexto or "")
    return (res[0].text if res else "").strip()


@app.get("/salud")
def salud():
    return {"ok": _modelo is not None, "modelo": _nombre, "pid": os.getpid()}


@app.post("/transcribe")
async def transcribe(request: Request, lang: str = "Spanish", context: str = ""):
    pcm = np.frombuffer(await request.body(), dtype=np.int16)
    audio_s = len(pcm) / 16000
    if audio_s < 0.1:
        return {"text": "", "audio_s": audio_s, "proceso_s": 0.0, "lang": lang}

    with _lock:   # una GPU, un modelo: las peticiones se encolan
        t0 = time.perf_counter()
        try:
            texto = _transcribir(pcm, lang, context)
        except Exception as exc:
            print(f"ERROR {type(exc).__name__}: {exc}", flush=True)
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        proceso = time.perf_counter() - t0

    print(f"[{audio_s:4.1f}s de audio → {proceso * 1000:4.0f} ms] {texto}", flush=True)
    return {"text": texto, "audio_s": audio_s, "proceso_s": proceso, "lang": lang}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--modelo", default="Qwen/Qwen3-ASR-0.6B")
    ap.add_argument("--puerto", type=int, default=8202)
    ap.add_argument("--device", default="cuda:0")
    ap.add_argument("--host", default="127.0.0.1")
    a = ap.parse_args()
    cargar(a.modelo, a.device)
    # Calienta CUDA con un segundo de silencio para que la primera llamada real no pague la inicialización
    with _lock:
        t0 = time.perf_counter()
        _transcribir(np.zeros(16000, dtype=np.int16), "Spanish", "")
        print(f"Calentamiento: {time.perf_counter() - t0:.1f}s", flush=True)
    uvicorn.run(app, host=a.host, port=a.puerto, access_log=False)   # cada URL lleva el contexto entero
