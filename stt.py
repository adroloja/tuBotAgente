import concurrent.futures
import re
import time
from difflib import SequenceMatcher

import numpy as np
import sounddevice as sd
from faster_whisper import WhisperModel
from carta import Carta, _sin_acentos
import config

_model: WhisperModel | None = None
_parakeet = None
_http_qwen3asr = None
ultimas_metricas: dict = {}   # del último transcribir() con un motor en servidor (qwen3asr): proceso_s, red_s
contexto_asr: list[str] = []  # nombres que Qwen3-ASR recibe como contexto (fijar_contexto)


def _registrar_dlls_cuda():
    """Windows: cublas/cudnn instaladas con pip (paquetes nvidia-*-cu12) no están en el PATH."""
    import glob
    import os
    import site

    if not hasattr(os, "add_dll_directory"):
        # Linux: torch trae CUDA 13 y ctranslate2 pide libcublas.so.12/libcudnn.so.9 de CUDA 12, instaladas aparte
        # (pip install --target <CUDA12_LIBS> nvidia-cublas-cu12 "nvidia-cudnn-cu12==9.*"). Se precargan por ruta.
        import ctypes
        # cuda_runtime/curand/cufft: solo las pide onnxruntime-gpu (Parakeet); si no están, se saltan
        orden = ["cuda_runtime/lib/libcudart.so.12", "curand/lib/libcurand.so.10", "cufft/lib/libcufft.so.11",
                 "cuda_nvrtc/lib/libnvrtc.so.12", "cublas/lib/libcublasLt.so.12", "cublas/lib/libcublas.so.12",
                 "cudnn/lib/libcudnn.so.9", "cudnn/lib/libcudnn_graph.so.9", "cudnn/lib/libcudnn_ops.so.9",
                 "cudnn/lib/libcudnn_cnn.so.9"]
        for rel in orden:
            ruta = os.path.join(config.CUDA12_LIBS, "nvidia", rel)
            if os.path.exists(ruta):
                ctypes.CDLL(ruta, mode=ctypes.RTLD_GLOBAL)
        return
    for sp in site.getsitepackages():
        for carpeta in glob.glob(os.path.join(sp, "nvidia", "*", "bin")):
            os.add_dll_directory(carpeta)
            os.environ["PATH"] = carpeta + os.pathsep + os.environ.get("PATH", "")


def _get_model() -> WhisperModel:
    global _model
    if _model is None:
        if config.WHISPER_DEVICE == "cuda":
            _registrar_dlls_cuda()
        # float16 es eficiente en CUDA; int8 es más rápido que float32 en CPU
        compute_type = "float16" if config.WHISPER_DEVICE == "cuda" else "int8"
        _model = WhisperModel(
            config.WHISPER_MODEL,
            device=config.WHISPER_DEVICE,
            compute_type=compute_type,
        )
    return _model


ultimo: dict = {}   # de la última escucha: t_fin (perf_counter al callar el cliente), silencio_s y stt_s


def escuchar(initial_prompt: str = "") -> str | None:
    sr = config.SAMPLE_RATE
    silence_dur = config.SILENCE_DURATION
    max_sec = config.MAX_RECORD_SECONDS
    threshold = config.SILENCE_THRESHOLD

    chunk_size = int(sr * 0.1)  # 100ms chunks
    max_chunks = int(max_sec / 0.1)
    silence_chunks = int(silence_dur / 0.1)

    grabado: list[np.ndarray] = []
    chunks_silencio = 0
    hay_voz = False

    print("  [escuchando...]", end="", flush=True)

    with sd.InputStream(samplerate=sr, channels=1, dtype="float32") as stream:
        for _ in range(max_chunks):
            chunk, _ = stream.read(chunk_size)
            chunk_mono = chunk[:, 0]
            rms = float(np.sqrt(np.mean(chunk_mono ** 2)))

            if rms > threshold:
                hay_voz = True
                chunks_silencio = 0
                grabado.append(chunk_mono)
            elif hay_voz:
                grabado.append(chunk_mono)
                chunks_silencio += 1
                if chunks_silencio >= silence_chunks:
                    break

    print(" [procesando]")
    t_fin = time.perf_counter()
    ultimo.clear()
    ultimo.update({"t_fin": t_fin, "silencio_s": silence_dur})

    if not hay_voz or not grabado:
        return None

    texto = transcribir(np.concatenate(grabado), initial_prompt)
    ultimo["stt_s"] = time.perf_counter() - t_fin
    return texto


_pool_local = None   # hilos para esperar al STT local con plazo (respaldo en la nube)


def transcribir(audio: np.ndarray, initial_prompt: str = "", platos: list[str] | None = None) -> str | None:
    """Transcribe audio float32 mono a 16 kHz (en [-1, 1]) con el motor de config.STT_MOTOR.
    Con `platos`, corrige nombres mal oídos. Con STT_RESPALDO=deepgram, si el motor local falla o tarda más de
    STT_RESPALDO_ESPERA_S (o la llamada ya va por la nube), transcribe Deepgram."""
    import nube
    llamada = nube.llamada_actual()
    if config.STT_MOTOR == "deepgram" or (llamada and llamada.stt_nube and nube.stt_disponible()):
        return _transcribir_nube(audio, platos, llamada)
    if not nube.stt_disponible():
        return _transcribir_local(audio, initial_prompt, platos, llamada)

    global _pool_local
    if _pool_local is None:
        _pool_local = concurrent.futures.ThreadPoolExecutor(8, thread_name_prefix="stt-local")
    futuro = _pool_local.submit(_transcribir_local, audio, initial_prompt, platos, llamada)
    try:
        return futuro.result(timeout=config.STT_RESPALDO_ESPERA_S or None)
    except concurrent.futures.TimeoutError:   # el hilo local sigue hasta acabar; lo que dé se ignora
        motivo = f"{config.STT_MOTOR} tarda más de {config.STT_RESPALDO_ESPERA_S:.1f}s"
    except Exception as exc:
        motivo = f"{config.STT_MOTOR} falló ({type(exc).__name__}: {str(exc)[:120]})"
    print(f"[stt] {motivo}: paso a Deepgram" + (" el resto de la llamada" if llamada else ""))
    if llamada:
        llamada.pasar_a_nube("stt", motivo)
    return _transcribir_nube(audio, platos, llamada)


def _transcribir_nube(audio: np.ndarray, platos: list[str] | None, llamada) -> str | None:
    import nube
    if llamada:
        llamada.stt_usado = "deepgram"
    texto = nube.transcribir_deepgram(audio, contexto_asr or platos)
    if not texto or _es_alucinacion(texto):
        return None
    return corregir_platos(texto, platos or [])


def _transcribir_local(audio: np.ndarray, initial_prompt: str, platos: list[str] | None, llamada=None) -> str | None:
    if llamada:
        llamada.stt_usado = config.STT_MOTOR
    if config.STT_MOTOR == "nemotron":
        import stt_nemotron
        texto = stt_nemotron.transcribir(audio)
        if not texto or _es_alucinacion(texto):
            return None
        return corregir_platos(texto, platos or [])
    if config.STT_MOTOR in ("parakeet", "qwen3asr"):
        texto = _transcribir_parakeet(audio) if config.STT_MOTOR == "parakeet" else _transcribir_qwen3asr(audio)
        if config.STT_MOTOR == "qwen3asr" and texto and _es_eco_del_contexto(texto, contexto_asr, len(audio) / 16000):
            # Con audio que no entiende (un nombre propio, ruido) Qwen3-ASR a veces "transcribe" el contexto entero.
            # Sin contexto no puede copiarlo: se repite sin él y, si sigue igual de raro, se descarta.
            print("[stt] Qwen3-ASR ha devuelto el contexto en vez del audio; se repite sin contexto")
            texto = _transcribir_qwen3asr(audio, contexto=[])
            if texto and _es_eco_del_contexto(texto, contexto_asr, len(audio) / 16000):
                return None
        if not texto or _es_alucinacion(texto):
            return None
        return corregir_platos(texto, platos or [])
    return _transcribir_whisper(audio, initial_prompt, platos)


# ── Parakeet TDT 0.6B v3 (onnx-asr, en este proceso) ──────────────────────

def _get_parakeet():
    """Carga Parakeet con onnx-asr. En GPU si hay onnxruntime-gpu (CUDAExecutionProvider); si no, en CPU."""
    global _parakeet
    if _parakeet is None:
        import onnx_asr
        import onnxruntime
        proveedores = ["CPUExecutionProvider"]
        if config.PARAKEET_DEVICE == "cuda" and "CUDAExecutionProvider" in onnxruntime.get_available_providers():
            _registrar_dlls_cuda()   # onnxruntime-gpu 1.23 usa las mismas librerías de CUDA 12 que ctranslate2
            proveedores.insert(0, "CUDAExecutionProvider")
        cuant = config.PARAKEET_QUANT
        if cuant == "auto":   # int8 no corre en CUDA (va y viene a la CPU: 0,6 s por frase); fp32 en GPU tarda 0,1 s
            cuant = "" if "CUDAExecutionProvider" in proveedores else "int8"
        _parakeet = onnx_asr.load_model(config.PARAKEET_MODEL, quantization=cuant or None, providers=proveedores)
    return _parakeet


def parakeet_en_gpu() -> bool:
    import onnxruntime
    return config.PARAKEET_DEVICE == "cuda" and "CUDAExecutionProvider" in onnxruntime.get_available_providers()


def _transcribir_parakeet(audio: np.ndarray) -> str:
    return (_get_parakeet().recognize(audio.astype(np.float32), sample_rate=16000) or "").strip()


# ── Qwen3-ASR (servidor aparte: servers/qwen3asr_server.py) ───────────────

def _cliente_qwen3asr():
    global _http_qwen3asr
    if _http_qwen3asr is None:
        import httpx
        _http_qwen3asr = httpx.Client(base_url=config.QWEN3ASR_URL, timeout=httpx.Timeout(30, connect=3))
    return _http_qwen3asr


def fijar_contexto(carta: Carta):
    """Contexto de Qwen3-ASR: solo las pizzas. Medido con las llamadas del 12/11 (1.7B): con las pizzas acierta más
    "prosciutto" que sin contexto; con la carta entera, menos ("profitero", por Profiteroles) y tarda más."""
    pizzas = [p["nombre"] for cat in carta._categorias if "pizza" in cat["categoria"].lower()
              for p in cat["platos"] if p.get("disponible", True)]
    contexto_asr[:] = pizzas or hotwords_de_carta(carta)


def _transcribir_qwen3asr(audio: np.ndarray, contexto: list[str] | None = None) -> str:
    """Mismo protocolo que Nemotron, con nombres de platos como contexto (por defecto los de fijar_contexto)."""
    pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype(np.int16).tobytes()
    params = {"lang": "Spanish"}
    contexto = contexto_asr if contexto is None else contexto
    if contexto:
        params["context"] = ", ".join(contexto)
    t0 = time.perf_counter()
    resp = _cliente_qwen3asr().post("/transcribe", content=pcm, params=params,
                                    headers={"Content-Type": "application/octet-stream"})
    resp.raise_for_status()
    datos = resp.json()
    total = time.perf_counter() - t0
    ultimas_metricas.clear()
    ultimas_metricas.update({"proceso_s": datos.get("proceso_s"),
                             "red_s": max(total - (datos.get("proceso_s") or 0.0), 0.0)})
    return (datos.get("text") or "").strip()


def qwen3asr_salud() -> dict | None:
    """Estado del servidor de Qwen3-ASR ({"ok", "modelo", "pid"}) o None si no responde."""
    try:
        r = _cliente_qwen3asr().get("/salud", timeout=2)
        return r.json() if r.status_code == 200 else None
    except Exception:
        return None


def _transcribir_whisper(audio: np.ndarray, initial_prompt: str = "", platos: list[str] | None = None) -> str | None:
    segmentos, _ = _get_model().transcribe(
        audio,
        language="es",
        vad_filter=True,
        without_timestamps=True,  # no se usan: ahorra decodificar los tokens de tiempo
        beam_size=1,  # decodificación voraz: bastante más rápida, pérdida de precisión mínima en frases cortas
        temperature=0.0,  # sin reintentos aleatorios: son los que más alucinan con audio dudoso
        condition_on_previous_text=False,
        initial_prompt=initial_prompt or None,
    )

    texto = " ".join(s.text for s in segmentos).strip()
    if not texto or _es_alucinacion(texto):
        return None
    return corregir_platos(texto, platos or [])


def corregir_platos(texto: str, platos: list[str], umbral: float = 0.82) -> str:
    """Sustituye fragmentos casi iguales a un plato de la carta ('margarita' oído como 'margarida').
    Conservador: solo nombres de ≥5 letras y similitud ≥ umbral, para no tocar palabras normales."""
    objetivos = [(_sin_acentos(p), p) for p in platos if len(_sin_acentos(p)) >= 5]
    palabras = list(re.finditer(r"\w+", texto))
    if not objetivos or not palabras:
        return texto

    def mejor_desde(i: int) -> tuple[float, int, str]:
        mejor = (0.0, 0, "")
        for norm, plato in objetivos:
            n = len(norm.split())
            for k in (n, n - 1, n + 1):
                if k < 1 or i + k > len(palabras):
                    continue
                frag = _sin_acentos(" ".join(m.group() for m in palabras[i:i + k]))
                ratio = SequenceMatcher(None, frag, norm).ratio()
                if ratio > mejor[0]:
                    mejor = (ratio, k, plato)
        return mejor

    partes: list[str] = []
    pos = i = 0
    while i < len(palabras):
        mejor_ratio, mejor_k, mejor_plato = mejor_desde(i)
        # Si empezando una palabra después encaja mejor, la palabra actual es ajena al plato ("unos cuatro quesos")
        if mejor_ratio >= umbral and mejor_desde(i + 1)[0] > mejor_ratio:
            i += 1
            continue
        if mejor_ratio >= umbral:
            if mejor_ratio < 1.0:
                partes.append(texto[pos:palabras[i].start()])
                partes.append(mejor_plato)
                pos = palabras[i + mejor_k - 1].end()
            i += mejor_k
        else:
            i += 1
    partes.append(texto[pos:])
    return "".join(partes)


# Lo que Whisper "oye" en audio corto o dudoso (eco del agente, un "sí" seco, un golpe): viene de los subtítulos de vídeos
# con los que se entrenó. Solo se descarta si es la transcripción entera ("Vale, gracias" o "Gracias, Pablo" pasan).
_ALUCINACIONES_EXACTAS = {"gracias", "muchas gracias", "gracias por ver", "gracias por ver el video",
                          "gracias por vernos", "gracias por su atencion", "suscribete"}
_ALUCINACIONES_CONTIENEN = ("amara.org", "subtitulos realizados", "subtitulado por", "suscribete al canal")


def _es_alucinacion(texto: str) -> bool:
    """Whisper con ruido suele repetir palabras/platos en bucle ('Perrito de Mejora, Perrito de Mejora...') o inventarse
    frases de subtítulos ('Gracias.') con audio corto."""
    norm = _sin_acentos(texto.lower())
    if any(f in norm for f in _ALUCINACIONES_CONTIENEN):
        return True
    if " ".join(re.findall(r"\w+", norm)) in _ALUCINACIONES_EXACTAS:
        print(f"[stt] descartado «{texto}» (frase que Whisper se inventa con audio dudoso)")
        return True
    palabras = texto.lower().split()
    return len(palabras) >= 10 and len(set(palabras)) / len(palabras) < 0.5


def _normalizar(texto: str) -> str:
    return " " + " ".join(re.findall(r"\w+", _sin_acentos(texto.lower()))) + " "


def _es_eco_del_contexto(texto: str, contexto: list[str], audio_s: float) -> bool:
    """Transcripción que no puede venir del audio: más palabras de las que caben en él (nadie dice 7 por segundo) o
    4 nombres seguidos del contexto en el mismo orden en que se le pasaron (un cliente no pide la carta en orden)."""
    n_palabras = len(re.findall(r"\w+", texto))
    if n_palabras >= 8 and audio_s > 0 and n_palabras / audio_s > 7:
        return True
    norm = _normalizar(texto)
    nombres = [_normalizar(n) for n in contexto]
    return any("".join(nombres[i:i + 4]).replace("  ", " ") in norm for i in range(len(nombres) - 3))


def hotwords_de_carta(carta: Carta) -> list[str]:
    palabras = []
    for cat in carta._categorias:
        for plato in cat["platos"]:
            if plato.get("disponible", True):
                palabras.append(plato["nombre"])
    return palabras
