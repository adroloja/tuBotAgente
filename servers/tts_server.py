"""
Servidor de TTS en streaming para WSL (un entorno virtual por motor, ver instalar_wsl.sh). Protocolo común:

  POST /tts/stream  JSON {"text": "...", "lang": "es"}  →  PCM int16 mono en chunked; cabecera X-Sample-Rate
  GET  /salud

Lo normal es que lo lance tts_stream.py solo (TTS_AUTOARRANQUE). A mano:
  ~/venv-qwen3/bin/python servers/tts_server.py --modelo qwen3 --ref /mnt/c/.../mi_voz.wav --ref-texto "lo que dice"

Los motores con streaming nativo emiten audio mientras generan. Los demás (qwen3 en el paquete de código abierto,
chatterbox) se trocean en cláusulas cortas y se emite cada una según se termina: la primera es corta para que el
audio empiece pronto.
"""
import argparse
import os
import re
import threading
import time

import numpy as np

_lock = threading.Lock()   # una GPU: las peticiones se encolan
_backend = None


def a_int16(x) -> np.ndarray:
    if hasattr(x, "detach"):
        x = x.detach().float().cpu().numpy()
    x = np.asarray(x).reshape(-1)
    if x.dtype != np.int16:
        x = (np.clip(x, -1.0, 1.0) * 32767).astype(np.int16)
    return x


_RE_CLAUSULA = re.compile(r"(?<=[.!?…;:,])\s+")


def trocear(texto: str, minimo: int = 24, primero: int = 14) -> list[str]:
    """Cláusulas para sintetizar por separado. La primera se corta en cuanto pasa de `primero` caracteres (menos espera)."""
    partes = [p.strip() for p in _RE_CLAUSULA.split(texto) if p.strip()]
    salida, acum = [], ""
    for p in partes:
        acum = f"{acum} {p}".strip()
        if len(acum) >= (primero if not salida else minimo):
            salida.append(acum)
            acum = ""
    if acum:
        if salida and len(acum) < minimo // 2:
            salida[-1] += " " + acum
        else:
            salida.append(acum)
    return salida or [texto]


class Backend:
    sr = 24000
    nombre = ""

    def cargar(self, a): ...
    def stream(self, texto: str, lang: str):
        raise NotImplementedError


class Qwen3(Backend):
    """Qwen3-TTS (Apache 2.0). El paquete `qwen-tts` no trae generación en streaming: se trocea por cláusulas."""
    LENGUAS = {"es": "Spanish", "en": "English", "fr": "French", "de": "German", "it": "Italian", "pt": "Portuguese"}

    def cargar(self, a):
        import torch
        from qwen_tts import Qwen3TTSModel
        ck = a.checkpoint or "Qwen/Qwen3-TTS-12Hz-0.6B-Base"
        self.m = Qwen3TTSModel.from_pretrained(ck, device_map="cuda:0", dtype=torch.bfloat16)
        # el prompt de voz (embedding + códigos de referencia) se calcula una vez
        self.prompt = self.m.create_voice_clone_prompt(ref_audio=a.ref, ref_text=a.ref_texto, x_vector_only_mode=not a.ref_texto)
        self.nombre = ck

    def stream(self, texto, lang):
        import torch
        for trozo in trocear(texto):
            # Sin EOS el modelo sigue hasta max_new_tokens (8192 = minutos): tope = segundos esperados (~8 car/s, holgado) × 12,5 Hz
            tope = int(12.5 * (len(trozo) / 8 + 2))
            with torch.inference_mode():
                wavs, sr = self.m.generate_voice_clone(text=trozo, language=self.LENGUAS.get(lang, "Spanish"),
                                                       voice_clone_prompt=self.prompt, max_new_tokens=tope)
            self.sr = sr
            yield a_int16(wavs[0])


class Chatterbox(Backend):
    def cargar(self, a):
        from chatterbox.mtl_tts import ChatterboxMultilingualTTS
        self.m = ChatterboxMultilingualTTS.from_pretrained(device="cuda")
        if a.ref:
            self.m.prepare_conditionals(a.ref, exaggeration=0.5)
        self.sr = self.m.sr

    def stream(self, texto, lang):
        import torch
        for trozo in trocear(texto):
            with torch.inference_mode():
                wav = self.m.generate(trozo, language_id=lang, exaggeration=0.5, cfg_weight=0.5)
            yield a_int16(wav)


class Xtts(Backend):
    """XTTS-v2 (Coqui, licencia CPML: solo no comercial). Streaming nativo con inference_stream."""
    def cargar(self, a):
        import torch
        from TTS.api import TTS
        tts = TTS("tts_models/multilingual/multi-dataset/xtts_v2").to("cuda")
        self.m = tts.synthesizer.tts_model
        self.lat, self.emb = self.m.get_conditioning_latents(audio_path=[a.ref])

    def stream(self, texto, lang):
        import torch
        with torch.inference_mode():
            for ch in self.m.inference_stream(texto, lang, self.lat, self.emb, stream_chunk_size=20,
                                              enable_text_splitting=True):
                yield a_int16(ch)


class Pocket(Backend):
    """Kyutai Pocket TTS (100M, CPU). Streaming nativo."""
    def cargar(self, a):
        from pocket_tts import TTSModel
        self.m = TTSModel.load_model(**({"language": a.idioma} if a.idioma else {}))
        try:   # clonar la voz exige aceptar los términos en huggingface.co/kyutai/pocket-tts y `hf auth login`
            self.estado = self.m.get_state_for_audio_prompt(a.ref)
            print(f"Pocket: voz clonada de {a.ref}", flush=True)
        except Exception as exc:
            print(f"Pocket: sin clonado ({str(exc)[:80]}...), uso la voz '{a.voz}' del catálogo", flush=True)
            self.estado = self.m.get_state_for_audio_prompt(a.voz)
        self.sr = self.m.sample_rate

    def stream(self, texto, lang):
        for ch in self.m.generate_audio_stream(self.estado, texto):
            yield a_int16(ch)


class CosyVoice(Backend):
    """Fun-CosyVoice3-0.5B / CosyVoice2-0.5B. Streaming nativo (stream=True) con voz clonada de referencia."""
    def cargar(self, a):
        import sys
        sys.path[:0] = [os.path.expanduser("~/CosyVoice"), os.path.expanduser("~/CosyVoice/third_party/Matcha-TTS")]
        from huggingface_hub import snapshot_download
        tres = a.modelo.startswith("cosyvoice3")
        repo = "FunAudioLLM/Fun-CosyVoice3-0.5B-2512" if tres else "FunAudioLLM/CosyVoice2-0.5B"
        ruta = snapshot_download(repo, local_dir=os.path.expanduser(f"~/modelos/{repo.split('/')[1]}"))
        from cosyvoice.cli.cosyvoice import AutoModel
        opciones = {"fp16": True}   # fp16: ~2x en GPU
        if a.vllm:   # el LLM de CosyVoice corre en vLLM (el cuello de botella); CosyVoice3 lo pide en fp32
            from vllm import ModelRegistry
            from cosyvoice.vllm.cosyvoice2 import CosyVoice2ForCausalLM
            ModelRegistry.register_model("CosyVoice2ForCausalLM", CosyVoice2ForCausalLM)
            opciones.update(load_vllm=True, fp16=not tres)
        if a.trt:    # el flow con TensorRT (hace falta tensorrt instalado)
            opciones["load_trt"] = True
        self.m = AutoModel(model_dir=ruta, **opciones)
        self.sr = self.m.sample_rate
        self.ref = a.ref
        # CosyVoice3 exige este prefijo en el texto del prompt
        self.ref_texto = ("You are a helpful assistant.<|endofprompt|>" if tres else "") + a.ref_texto
        # La voz de referencia se procesa una vez (tokenizador de voz + embedding); por petición se repetía en cada frase
        self.m.add_zero_shot_spk(self.ref_texto, self.ref, "ref")

    def stream(self, texto, lang):
        for r in self.m.inference_zero_shot(texto, "", "", zero_shot_spk_id="ref", stream=True):
            yield a_int16(r["tts_speech"])


BACKENDS = {"cosyvoice3v": CosyVoice, "cosyvoice2v": CosyVoice, "qwen3": Qwen3, "qwen3l": Qwen3, "chatterbox": Chatterbox, "xtts": Xtts, "pocket": Pocket,
            "cosyvoice3": CosyVoice, "cosyvoice2": CosyVoice}


def crear_app():
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse, StreamingResponse
    from pydantic import BaseModel

    app = FastAPI()

    class Peticion(BaseModel):
        text: str
        lang: str = "es"

    @app.get("/salud")
    def salud():
        return {"ok": _backend is not None, "sr": getattr(_backend, "sr", None), "modelo": getattr(_backend, "nombre", "")}

    @app.post("/tts/stream")
    def tts(p: Peticion):
        texto = p.text.strip()

        def generar():
            if not texto:
                return
            with _lock:
                t0 = time.perf_counter()
                primero = None
                muestras = 0
                try:
                    for pcm in _backend.stream(texto, p.lang):
                        if primero is None:
                            primero = time.perf_counter() - t0
                        muestras += len(pcm)
                        yield pcm.tobytes()
                finally:
                    total = time.perf_counter() - t0
                    audio = muestras / _backend.sr
                    print(f"[{len(texto):3d} car. → {audio:4.1f}s audio · 1er audio {1000 * (primero or 0):4.0f} ms · "
                          f"total {total:4.2f}s · rtf {total / max(audio, 1e-6):.2f}] {texto[:50]}", flush=True)

        return StreamingResponse(generar(), media_type="application/octet-stream",
                                 headers={"X-Sample-Rate": str(_backend.sr)})

    return app


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--modelo", required=True, choices=sorted(BACKENDS))
    ap.add_argument("--puerto", type=int, default=8203)
    ap.add_argument("--host", default="0.0.0.0")
    ap.add_argument("--ref", default="", help="WAV de referencia para clonar la voz")
    ap.add_argument("--ref-texto", default="", help="Lo que dice el WAV de referencia")
    ap.add_argument("--checkpoint", default="")
    ap.add_argument("--vllm", action="store_true", help="CosyVoice: LLM en vLLM")
    ap.add_argument("--trt", action="store_true", help="CosyVoice: flow con TensorRT")
    ap.add_argument("--idioma", default="", help="Pocket TTS: idioma del modelo")
    ap.add_argument("--voz", default="alba", help="Pocket TTS: voz predefinida si no hay --ref")
    a = ap.parse_args()
    a.ref_texto = a.ref_texto.strip()
    os.environ.setdefault("COQUI_TOS_AGREED", "1")   # XTTS: acepta los términos CPML (no comercial) para la prueba
    _backend = BACKENDS[a.modelo]()
    t0 = time.perf_counter()
    _backend.cargar(a)
    print(f"{a.modelo} cargado en {time.perf_counter() - t0:.1f}s", flush=True)
    for _ in range(2):   # calentamiento: la primera generación en PyTorch es mucho más lenta
        t0 = time.perf_counter()
        n = sum(len(x) for x in _backend.stream("Hola, buenas noches. ¿En qué puedo ayudarle?", "es"))
        print(f"calentamiento: {time.perf_counter() - t0:.1f}s ({n / _backend.sr:.1f}s de audio)", flush=True)
    import uvicorn
    uvicorn.run(crear_app(), host=a.host, port=a.puerto, log_level="warning")
