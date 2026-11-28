"""
Servidor de Nemotron 3.5 ASR Streaming (nvidia/nemotron-3.5-asr-streaming-0.6b). Linux/WSL2 con NeMo (ver LEEME.md).

  POST /transcribe?lang=es-ES   cuerpo = PCM int16 mono 16 kHz  →  {"text", "audio_s", "proceso_s", "lang"}
  GET  /salud

IMPORTANTE: esta primera versión transcribe el turno completo cuando el cliente termina de hablar (no consume el audio
mientras se habla). Sirve para medir precisión y latencia del modelo; el streaming real (alimentar la caché del encoder
con cada trozo de 160-320 ms durante la voz) es el siguiente paso, una vez comprobado que el modelo carga y entiende bien.

Uso:  python nemotron_server.py [--puerto 8201] [--chunk 3] [--device cuda]
  --chunk = lookahead del encoder: 0=80 ms, 1=160 ms, 3=320 ms, 6=560 ms, 13=1,12 s (más lookahead = más preciso, más lento)
"""
import argparse
import re
import threading
import time

import numpy as np
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

app = FastAPI()
_modelo = None
_lock = threading.Lock()
_RE_TAG = re.compile(r"<\|?[a-z]{2,3}(?:[-_][A-Za-z]{2,4})?\|?>")   # etiquetas de idioma que el modelo puede emitir


def cargar(device: str, chunk: int):
    global _modelo
    import torch
    import nemo.collections.asr as nemo_asr

    _modelo = nemo_asr.models.ASRModel.from_pretrained(model_name="nvidia/nemotron-3.5-asr-streaming-0.6b")
    _modelo = _modelo.to(device)
    _modelo.eval()
    if hasattr(_modelo.encoder, "set_default_att_context_size"):
        _modelo.encoder.set_default_att_context_size(att_context_size=[56, chunk])
    print(f"Modelo cargado en {device}, att_context_size=[56, {chunk}], torch {torch.__version__}")


def _transcribir(pcm: np.ndarray, lang: str) -> str:
    """Encoder + decodificador RNNT directos, con el idioma como prompt.
    No se usa model.transcribe(): su dataloader interno no recibe el idioma ("Unknown prompt key: 'None'")."""
    import torch

    prompts = _modelo.cfg.model_defaults.get("prompt_dictionary")
    if lang not in prompts:
        raise ValueError(f"Idioma '{lang}' desconocido. Disponibles: {sorted(prompts)[:12]}...")
    dev = next(_modelo.parameters()).device
    audio = torch.from_numpy(pcm.astype(np.float32) / 32768.0).unsqueeze(0).to(dev)
    largo = torch.tensor([audio.shape[1]], dtype=torch.long, device=dev)
    prompt = torch.full((1,), prompts[lang], dtype=torch.long, device=dev)
    with torch.inference_mode():
        enc, enc_len = _modelo.forward(input_signal=audio, input_signal_length=largo, prompt_indices=prompt)
        hip = _modelo.decoding.rnnt_decoder_predictions_tensor(
            encoder_output=enc, encoded_lengths=enc_len, return_hypotheses=False)
    if isinstance(hip, tuple):
        hip = hip[0]
    item = hip[0] if hip else ""
    return (getattr(item, "text", item) or "").strip()


@app.get("/salud")
def salud():
    return {"ok": _modelo is not None}


@app.post("/transcribe")
async def transcribe(request: Request, lang: str = "es-ES"):
    pcm = np.frombuffer(await request.body(), dtype=np.int16)
    audio_s = len(pcm) / 16000
    if audio_s < 0.1:
        return {"text": "", "audio_s": audio_s, "proceso_s": 0.0, "lang": lang}

    with _lock:   # una GPU, un modelo: las peticiones se encolan
        t0 = time.perf_counter()
        try:
            texto = _transcribir(pcm, lang)
        except Exception as exc:
            print(f"ERROR {type(exc).__name__}: {exc}")
            return JSONResponse({"error": f"{type(exc).__name__}: {exc}"}, status_code=500)
        proceso = time.perf_counter() - t0

    texto = _RE_TAG.sub("", texto).strip()
    print(f"[{audio_s:4.1f}s de audio → {proceso * 1000:4.0f} ms] {texto}")
    return {"text": texto, "audio_s": audio_s, "proceso_s": proceso, "lang": lang}


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--puerto", type=int, default=8201)
    ap.add_argument("--chunk", type=int, default=3, choices=[0, 1, 3, 6, 13])
    ap.add_argument("--device", default="cuda")
    ap.add_argument("--host", default="0.0.0.0")
    a = ap.parse_args()
    cargar(a.device, a.chunk)
    # Calienta CUDA con un segundo de silencio para que la primera llamada real no pague la inicialización
    with _lock:
        t0 = time.perf_counter()
        _transcribir(np.zeros(16000, dtype=np.int16), "es-ES")
        print(f"Calentamiento: {time.perf_counter() - t0:.1f}s")
    uvicorn.run(app, host=a.host, port=a.puerto)
