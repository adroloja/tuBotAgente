"""
Servidor de Chatterbox Multilingual TTS con clonado de voz (Resemble AI, MIT). Python 3.11 + PyTorch + CUDA (ver LEEME.md).

  POST /tts   JSON {"text": "...", "lang": "es"}  →  PCM int16 mono; cabeceras X-Sample-Rate y X-Proceso-S
  GET  /salud

La voz se clona UNA vez al arrancar desde --voz (WAV limpio de 10-20 s, un solo hablante, sin música ni eco).
Sin --voz usa la voz por defecto del modelo.

Uso:  python chatterbox_server.py --voz mi_voz.wav [--puerto 8202] [--exaggeration 0.5] [--cfg 0.5]
  --exaggeration: expresividad (0,25 neutra ... 1+ dramática). Para teléfono, 0.4-0.5.
  --cfg: peso de guía. Más bajo = más pausado y estable; 0.3-0.5 va bien en español.
"""
import argparse
import threading
import time

import numpy as np
import uvicorn
from fastapi import FastAPI
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel

app = FastAPI()
_modelo = None
_lock = threading.Lock()
_ajustes = {"exaggeration": 0.5, "cfg_weight": 0.5}


class Peticion(BaseModel):
    text: str
    lang: str = "es"


def cargar(device: str, voz: str | None):
    global _modelo
    import torch
    from chatterbox.mtl_tts import ChatterboxMultilingualTTS

    _modelo = ChatterboxMultilingualTTS.from_pretrained(device=device)
    if voz:
        # Calcula los embeddings de la voz una sola vez: pasar audio_prompt_path en cada generate() los recalcula
        _modelo.prepare_conditionals(voz, exaggeration=_ajustes["exaggeration"])
    print(f"Chatterbox cargado en {device} (sr={_modelo.sr}), voz: {voz or 'por defecto'}, torch {torch.__version__}")


def _generar(texto: str, lang: str) -> np.ndarray:
    import torch
    with torch.inference_mode():
        wav = _modelo.generate(texto, language_id=lang, **_ajustes)
    audio = wav.squeeze().detach().cpu().numpy()
    return (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16)


@app.get("/salud")
def salud():
    return {"ok": _modelo is not None, "sr": getattr(_modelo, "sr", None)}


@app.post("/tts")
def tts(p: Peticion):
    texto = p.text.strip()
    if not texto:
        return Response(b"", media_type="application/octet-stream",
                        headers={"X-Sample-Rate": str(_modelo.sr), "X-Proceso-S": "0"})
    with _lock:   # una GPU, un modelo: las peticiones se encolan
        t0 = time.perf_counter()
        try:
            pcm = _generar(texto, p.lang)
        except Exception as exc:
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        proceso = time.perf_counter() - t0
    audio_s = len(pcm) / _modelo.sr
    print(f"[{len(texto):3d} car. → {audio_s:4.1f}s de audio en {proceso:4.2f}s (x{proceso / max(audio_s, 1e-6):.2f} tiempo real)] {texto[:60]}")
    return Response(pcm.tobytes(), media_type="application/octet-stream",
                    headers={"X-Sample-Rate": str(_modelo.sr), "X-Proceso-S": f"{proceso:.4f}"})


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--puerto", type=int, default=8202)
    ap.add_argument("--voz", default=None, help="WAV de referencia para clonar la voz")
    ap.add_argument("--exaggeration", type=float, default=0.5)
    ap.add_argument("--cfg", type=float, default=0.5)
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--host", default="0.0.0.0")
    a = ap.parse_args()
    _ajustes.update(exaggeration=a.exaggeration, cfg_weight=a.cfg)
    cargar(a.device, a.voz)
    with _lock:   # la primera generación en PyTorch es mucho más lenta: calentarla aquí
        t0 = time.perf_counter()
        _generar("Hola, buenas noches. ¿En qué puedo ayudarle?", "es")
        print(f"Calentamiento: {time.perf_counter() - t0:.1f}s")
    uvicorn.run(app, host=a.host, port=a.puerto)
