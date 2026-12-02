"""
TTS en streaming: el audio empieza a salir antes de que termine de sintetizarse la frase.

Motores (config.TTS_MOTOR / --tts):
  edge        Edge-TTS (nube), MP3 decodificado al vuelo con ffmpeg
  piper       Piper local (CPU, ONNX): un trozo por oración
  kokoro      Kokoro-82M local (ONNX): un trozo por oración
  chatterbox  Chatterbox Multilingual (WSL, GPU): un trozo por oración
  qwen3       Qwen3-TTS 0.6B/1.7B (WSL, GPU), streaming nativo de 12 Hz, clona voz
  cosyvoice3  Fun-CosyVoice3-0.5B (WSL, GPU), streaming nativo, clona voz, español
  cosyvoice2  CosyVoice2-0.5B (WSL, GPU), streaming nativo. Sin español oficial: se prueba por si acaso
  xtts        XTTS-v2 (WSL, GPU), streaming nativo, clona voz. Licencia CPML: solo no comercial
  pocket      Kyutai Pocket TTS (WSL, 100M), streaming nativo, pensado para CPU
  cartesia    Cartesia Sonic (nube, de pago) con la voz clonada CARTESIA_VOICE_ID. Normalmente como respaldo
              (TTS_RESPALDO=cartesia, ver nube.py), no como motor principal

Los de WSL son servidores HTTP (servers/tts_server.py, un entorno por motor) con un único protocolo:
  POST /tts/stream  {"text": "...", "lang": "es"}  → PCM int16 mono en chunked; cabecera X-Sample-Rate
  GET  /salud
Con TTS_AUTOARRANQUE=true el servidor se lanza solo si no responde y se apaga al salir.

Después de cada síntesis, `ultimas_metricas` tiene: motor, ttfa_s (hasta el primer audio, lo que importa en una
llamada), total_s, audio_s, rtf (total/audio; < 1 = más rápido que el tiempo real) y chunks.
"""
import asyncio
import atexit
import contextlib
import os
import subprocess
import time
from math import gcd
from typing import AsyncIterator

import httpx
import numpy as np

import config

_DIR = os.path.dirname(os.path.abspath(__file__))

LOCALES = ("edge", "piper", "kokoro")
# motor → (puerto, entorno virtual en WSL, argumentos extra del servidor)
REMOTOS: dict[str, tuple[int, str]] = {
    "chatterbox": (8202, "venv-chatterbox"),
    "qwen3": (8203, "venv-qwen3"),      # 0.6B-Base
    "qwen3l": (8208, "venv-qwen3"),     # 1.7B-Base (mejor calidad, más lento)
    "cosyvoice3": (8204, "venv-cosyvoice"),
    "cosyvoice2": (8205, "venv-cosyvoice"),
    "xtts": (8206, "venv-xtts"),
    "pocket": (8207, "venv-pocket"),
    # con aceleración vLLM (servidor propio de vLLM-Omni; los de CosyVoice pasan por tts_server.py --vllm)
    "qwen3v": (8209, "venv-vllm-omni"),          # Qwen3-TTS 1.7B-Base
    "qwen3vs": (8210, "venv-vllm-omni"),         # Qwen3-TTS 0.6B-Base
    "cosyvoice3v": (8211, "venv-cosyvoice-vllm"),
    "cosyvoice2v": (8212, "venv-cosyvoice-vllm"),
    # No es un motor de llamadas (no clona): solo lo usa generar_voz.py para crear voces de referencia desde una descripción
    "qwen3vd": (8213, "venv-vllm-omni"),         # Qwen3-TTS 1.7B-VoiceDesign
}
_VLLM_OMNI = {"qwen3v": "Qwen/Qwen3-TTS-12Hz-1.7B-Base", "qwen3vs": "Qwen/Qwen3-TTS-12Hz-0.6B-Base",
              "qwen3vd": "Qwen/Qwen3-TTS-12Hz-1.7B-VoiceDesign"}

_ARGS_EXTRA = {"qwen3l": " --checkpoint Qwen/Qwen3-TTS-12Hz-1.7B-Base",
               "pocket": " --idioma spanish --voz lola",
               "cosyvoice3v": " --vllm", "cosyvoice2v": " --vllm"}   # spanish_24l = más calidad, más lento   # más argumentos con TTS_ARGS_<MOTOR> en el .env

ultimas_metricas: dict = {}
_procesos: dict[str, subprocess.Popen] = {}
_http: httpx.AsyncClient | None = None
_http_loop = None


def es_remoto(motor: str) -> bool:
    return motor in REMOTOS


def url_de(motor: str) -> str:
    return os.getenv(f"TTS_URL_{motor.upper()}") or f"http://localhost:{REMOTOS[motor][0]}"


def _cliente() -> httpx.AsyncClient:
    """Un cliente por bucle de eventos (arranque.precalentar usa su propio asyncio.run, después viene el del agente)."""
    global _http, _http_loop
    loop = asyncio.get_running_loop()
    if _http is None or _http.is_closed or _http_loop is not loop:
        _http = httpx.AsyncClient(timeout=httpx.Timeout(120, connect=3))
        _http_loop = loop
    return _http


# ── Remuestreo en streaming (telefonía: nativo → 8 kHz) ───────────────────

class RemuestreadorStream:
    """Remuestrea por trozos sin cortes audibles: conserva contexto antes y retiene unas muestras de «futuro»."""
    _CTX = 64    # muestras de entrada de contexto previo (el filtro de resample_poly mira ~30)
    _HOLD = 64   # muestras de entrada retenidas hasta tener lo que viene después

    def __init__(self, sr_in: int, sr_out: int):
        g = gcd(sr_in, sr_out)
        self.up, self.down = sr_out // g, sr_in // g
        self.ctx = -(-self._CTX // self.down) * self.down   # múltiplo de `down` para que la salida quede alineada
        self.buf = np.zeros(0, dtype=np.float32)
        self.inicio = 0   # primera muestra de buf que aún no se ha emitido

    def _salida(self, datos: np.ndarray, a: int, b: int, resto: int) -> np.ndarray:
        from scipy.signal import resample_poly
        y = resample_poly(datos[:b + resto], self.up, self.down)
        return y[a * self.up // self.down: b * self.up // self.down]

    def procesar(self, pcm: np.ndarray) -> np.ndarray:
        datos = np.concatenate([self.buf, pcm.astype(np.float32)])
        fin = ((len(datos) - self._HOLD) // self.down) * self.down
        if fin <= self.inicio:
            self.buf = datos
            return np.zeros(0, dtype=np.int16)
        out = self._salida(datos, self.inicio, fin, self._HOLD)
        self.buf = datos[fin - self.ctx:] if fin >= self.ctx else datos
        self.inicio = min(self.ctx, fin)
        return np.clip(out, -32768, 32767).astype(np.int16)

    def terminar(self) -> np.ndarray:
        if len(self.buf) <= self.inicio:
            return np.zeros(0, dtype=np.int16)
        from scipy.signal import resample_poly
        y = resample_poly(self.buf, self.up, self.down)
        return np.clip(y[self.inicio * self.up // self.down:], -32768, 32767).astype(np.int16)


# ── Recorte de silencio final (motores que clonan) ────────────────────────

class RecorteSilencio:
    """Qwen3-TTS 0.6B a veces no emite el fin de audio y sigue generando silencio (medido: 6,7 s de ceros tras
    "Hecho, Adrián."). Retiene el audio en silencio en vez de enviarlo: si vuelve la voz se suelta tal cual (pausa
    entre frases); si el silencio pasa de MAX_SILENCIO_S se da la frase por terminada y se deja solo una cola corta."""
    VENTANA_S = 0.05
    UMBRAL_RMS = 120        # int16; el silencio del fallo es 0-10 y la voz baja pasa de 150
    # Las pausas normales son de 0,3-0,8 s, pero en textos largos hay alguna de 1,4 s a mitad (medido con el saludo de
    # 169 caracteres: con 1,0 s se cortaba "¿en qué puedo ayudarte?"). El motor genera ~6x más rápido que el tiempo
    # real, así que esperar 2,5 s de audio en silencio cuesta ~0,4 s de reloj y solo cuando se cuelga.
    MAX_SILENCIO_S = 2.5
    COLA_S = 0.2            # silencio que se deja al final para que no suene a corte

    def __init__(self):
        self._pendiente: np.ndarray | None = None   # silencio retenido (aún no enviado)
        self._hubo_voz = False

    def procesar(self, pcm: np.ndarray, sr: int) -> tuple[np.ndarray, bool]:
        """Devuelve (audio que se puede enviar ya, ¿cortar la síntesis?)."""
        datos = pcm if self._pendiente is None else np.concatenate([self._pendiente, pcm])
        w = max(1, int(sr * self.VENTANA_S))
        n = len(datos) // w
        ultimo_alto = -1
        if n:
            rms = np.sqrt(np.mean(datos[:n * w].astype(np.float32).reshape(n, w) ** 2, axis=1))
            altos = np.flatnonzero(rms > self.UMBRAL_RMS)
            if len(altos):
                ultimo_alto = int(altos[-1])
        if ultimo_alto >= 0:
            self._hubo_voz = True
            corte = (ultimo_alto + 1) * w
            salida, self._pendiente = datos[:corte], datos[corte:]
        else:
            salida, self._pendiente = datos[:0], datos
        if self._hubo_voz and len(self._pendiente) > self.MAX_SILENCIO_S * sr:
            cola, self._pendiente = self._pendiente[:int(self.COLA_S * sr)], None
            return np.concatenate([salida, cola]), True
        return salida, False

    def terminar(self, sr: int) -> np.ndarray:
        p, self._pendiente = self._pendiente, None
        return p[:int(self.COLA_S * sr)] if p is not None else np.zeros(0, dtype=np.int16)


def max_audio_s(texto: str) -> float:
    """Lo máximo que puede durar el audio de un texto (Qwen3-TTS 0.6B mide 0,05-0,13 s/carácter; las frases cortas,
    más por carácter). Por encima, el motor está balbuceando."""
    return 1.5 + 0.09 * len(texto)


# ── API pública ───────────────────────────────────────────────────────────

def suavizar_texto(texto: str) -> str:
    """Quita lo que dispara la entonación eufórica en los motores de clonado: exclamaciones y palabras en MAYÚSCULAS.
    "¡Genial! ¡¡Te la apunto!!" → "Genial. Te la apunto." (las preguntas se dejan: la entonación de pregunta sí hace falta)."""
    import re
    texto = texto.replace("¡", "")
    texto = re.sub(r"!+", ".", texto)
    texto = re.sub(r"\.{2,}|…", ".", texto)          # puntos suspensivos → pausa normal
    texto = re.sub(r"\.\s*\.", ".", texto)
    texto = re.sub(r"\b([A-ZÁÉÍÓÚÑ]{4,})\b", lambda m: m.group(1).capitalize(), texto)
    return texto


async def stream_pcm(texto: str, motor: str | None = None, voz: str | None = None) -> AsyncIterator[tuple[np.ndarray, int]]:
    """Trozos (int16 mono, frecuencia nativa) según los produce el motor. El texto ya viene limpio y con precios en palabras.
    `voz` solo aplica a Edge-TTS (nombre de la voz neural)."""
    motor = motor or config.TTS_MOTOR
    if config.TTS_TONO_CALMADO:
        texto = suavizar_texto(texto)
    t0 = time.perf_counter()
    ttfa = None
    n = muestras = 0
    sr_vista = 0
    t0_abs = time.perf_counter()
    if motor == "edge":
        origen = _stream_edge(texto, voz or "es-ES-ElviraNeural")
    elif motor == "piper":
        origen = _stream_piper(texto)
    elif motor == "kokoro":
        origen = _stream_kokoro(texto)
    elif motor in REMOTOS:
        origen = _stream_remoto(texto, motor)
    elif motor == "cartesia":
        import nube
        origen = nube.stream_cartesia(texto, _cliente())
    else:
        raise ValueError(f"motor de TTS desconocido: {motor}")
    # Los motores que clonan (sobre todo Qwen3-TTS 0.6B) a veces no emiten el fin de audio y siguen generando
    # silencio o balbuceo: el silencio largo se recorta (RecorteSilencio) y el balbuceo se corta por duración.
    limite_s = max_audio_s(texto) if motor in REMOTOS else None
    recorte = RecorteSilencio() if motor in REMOTOS else None
    generadas = 0   # muestras recibidas del motor (incluido el silencio retenido)
    sr_motor = 0
    try:
        async with contextlib.aclosing(origen) as gen:
            async for pcm, sr in gen:
                if not len(pcm):
                    continue
                sr_motor = sr
                generadas += len(pcm)
                if limite_s and sr and generadas / sr > limite_s:
                    print(f"[tts] {motor} no terminaba ({limite_s:.1f}s de audio para {len(texto)} caracteres): "
                          f"corto para no reproducir ruido")
                    break
                cortar = False
                if recorte:
                    pcm, cortar = recorte.procesar(pcm, sr)
                if len(pcm):
                    if ttfa is None:
                        ttfa = time.perf_counter() - t0
                    if config.TTS_GANANCIA != 1.0:
                        pcm = np.clip(pcm.astype(np.float32) * config.TTS_GANANCIA, -32768, 32767).astype(np.int16)
                    n += 1
                    muestras += len(pcm)
                    sr_vista = sr
                    yield pcm, sr
                if cortar:
                    print(f"[tts] {motor} seguía generando silencio tras la frase ({len(texto)} caracteres): corto")
                    break
            else:
                cola = recorte.terminar(sr_motor) if recorte and sr_motor else None
                if cola is not None and len(cola):
                    if config.TTS_GANANCIA != 1.0:
                        cola = np.clip(cola.astype(np.float32) * config.TTS_GANANCIA, -32768, 32767).astype(np.int16)
                    n += 1
                    muestras += len(cola)
                    sr_vista = sr_motor
                    yield cola, sr_motor
    finally:
        total = time.perf_counter() - t0
        audio = muestras / sr_vista if sr_vista else 0.0
        ultimas_metricas.clear()
        ultimas_metricas.update({"motor": motor, "ttfa_s": ttfa, "t_primer_audio_abs": (t0_abs + ttfa) if ttfa is not None else None, "total_s": total, "audio_s": audio,
                                 "rtf": (total / audio) if audio else None, "chunks": n})


# ── Motores en este proceso ───────────────────────────────────────────────

async def _desde_hilo(generador_sync) -> AsyncIterator:
    """Recorre un generador síncrono (inferencia que bloquea) en un hilo y entrega cada elemento según sale."""
    loop = asyncio.get_running_loop()
    cola: asyncio.Queue = asyncio.Queue()
    parar = False

    def trabajo():
        try:
            for x in generador_sync():
                if parar:
                    return
                loop.call_soon_threadsafe(cola.put_nowait, x)
        except Exception as exc:
            loop.call_soon_threadsafe(cola.put_nowait, exc)
        finally:
            loop.call_soon_threadsafe(cola.put_nowait, None)

    tarea = asyncio.ensure_future(asyncio.to_thread(trabajo))
    try:
        while True:
            x = await cola.get()
            if x is None:
                break
            if isinstance(x, Exception):
                raise x
            yield x
    finally:
        parar = True
        await asyncio.shield(tarea)


async def _stream_piper(texto: str):
    import tts_pcm

    def gen():
        from piper import SynthesisConfig
        with tts_pcm._piper_lock:
            voz = tts_pcm._cargar_piper()
            cfg = SynthesisConfig(speaker_id=config.PIPER_SPEAKER_ID if voz.config.num_speakers > 1 else None,
                                  length_scale=config.PIPER_LENGTH_SCALE)
            for c in voz.synthesize(texto, syn_config=cfg):
                yield np.asarray(c.audio_int16_array, dtype=np.int16), voz.config.sample_rate

    async with contextlib.aclosing(_desde_hilo(gen)) as g:
        async for x in g:
            yield x


_kokoro = None


def _cargar_kokoro():
    global _kokoro
    if _kokoro is None:
        from kokoro_onnx import Kokoro
        d = config.KOKORO_DIR if os.path.isabs(config.KOKORO_DIR) else os.path.join(_DIR, config.KOKORO_DIR)
        _kokoro = Kokoro(os.path.join(d, "kokoro-v1.0.onnx"), os.path.join(d, "voices-v1.0.bin"))
    return _kokoro


async def _stream_kokoro(texto: str):
    k = await asyncio.to_thread(_cargar_kokoro)
    async with contextlib.aclosing(k.create_stream(texto, voice=config.KOKORO_VOICE, lang="es")) as g:
        async for audio, sr in g:
            yield (np.clip(audio, -1, 1) * 32767).astype(np.int16), sr


async def _stream_edge(texto: str, voz: str = "es-ES-ElviraNeural"):
    """Edge-TTS manda MP3 a trozos; ffmpeg lo decodifica según llega (24 kHz mono)."""
    import edge_tts
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg", "-loglevel", "error", "-i", "pipe:0", "-f", "s16le", "-ar", "24000", "-ac", "1", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)

    async def alimentar():
        try:
            async for ch in edge_tts.Communicate(texto, voz).stream():
                if ch["type"] == "audio":
                    proc.stdin.write(ch["data"])
                    await proc.stdin.drain()
        finally:
            proc.stdin.close()

    tarea = asyncio.ensure_future(alimentar())
    resto = b""
    try:
        while True:
            b = await proc.stdout.read(4800)
            if not b:
                break
            b = resto + b
            resto = b[len(b) // 2 * 2:]
            yield np.frombuffer(b[:len(b) // 2 * 2], dtype=np.int16), 24000
        await tarea
    finally:
        tarea.cancel()
        if proc.returncode is None:
            proc.kill()
        await proc.wait()


# ── Motores en WSL (HTTP) ─────────────────────────────────────────────────

async def _stream_vllm_omni(texto: str, motor: str):
    """vLLM-Omni: POST /v1/audio/speech con stream_format=audio devuelve PCM 24 kHz según se decodifica."""
    cuerpo = {"model": _VLLM_OMNI[motor], "input": texto, "language": "Spanish", "stream": True,
              "stream_format": "audio", "response_format": "pcm",
              # Tope en el propio servidor (12,5 tramas/s) para que no gaste GPU si se desboca; algo por encima del
              # corte del cliente, que es el que avisa en el log
              "max_new_tokens": int((max_audio_s(texto) + 1.0) * 12.5),
              "ref_audio": "file://" + _ruta_wsl(_ruta_ref()), "ref_text": _texto_de_referencia()}
    resto = b""
    async with _cliente().stream("POST", url_de(motor) + "/v1/audio/speech", json=cuerpo) as r:
        if r.status_code != 200:
            raise RuntimeError(f"{motor}: HTTP {r.status_code} {(await r.aread())[:300]!r}")
        sr = int(r.headers.get("x-audio-sample-rate", 24000))
        async for b in r.aiter_bytes():
            b = resto + b
            n = len(b) // 2 * 2
            resto = b[n:]
            if n:
                yield np.frombuffer(b[:n], dtype=np.int16), sr


async def _stream_remoto(texto: str, motor: str):
    if motor in _VLLM_OMNI:
        async for x in _stream_vllm_omni(texto, motor):
            yield x
        return
    cuerpo = {"text": texto, "lang": config.CHATTERBOX_LANG}
    resto = b""
    async with _cliente().stream("POST", url_de(motor) + "/tts/stream", json=cuerpo) as r:
        if r.status_code == 404 and motor == "chatterbox":   # servidor antiguo (chatterbox_server.py): sin streaming
            await r.aread()
            import tts_chatterbox
            pcm, sr = await asyncio.to_thread(tts_chatterbox.sintetizar, texto)
            yield pcm, sr
            return
        if r.status_code != 200:
            raise RuntimeError(f"{motor}: HTTP {r.status_code} {(await r.aread())[:200]!r}")
        sr = int(r.headers["X-Sample-Rate"])
        async for b in r.aiter_bytes():
            b = resto + b
            n = len(b) // 2 * 2
            resto = b[n:]
            if n:
                yield np.frombuffer(b[:n], dtype=np.int16), sr


def _ruta_wsl(ruta_windows: str) -> str:
    if os.name != "nt":   # Linux nativo: la ruta ya vale tal cual
        return os.path.abspath(ruta_windows)
    ruta = os.path.abspath(ruta_windows).replace("\\", "/")
    return f"/mnt/{ruta[0].lower()}{ruta[2:]}"


def _texto_de_referencia() -> str:
    """Lo que dice el WAV de referencia (los motores de clonado lo necesitan). Se transcribe una vez y se guarda en .txt."""
    if config.TTS_REF_TEXTO:
        return config.TTS_REF_TEXTO
    wav = _ruta_ref()
    txt = os.path.splitext(wav)[0] + ".txt"
    if os.path.exists(txt):
        with open(txt, encoding="utf-8") as f:
            return f.read().strip()
    import stt
    from scipy.io import wavfile
    from audio_telefonia import resample
    sr, datos = wavfile.read(wav)
    if datos.ndim > 1:
        datos = datos.mean(axis=1)
    if datos.dtype != np.int16:
        datos = (datos * 32767 if datos.dtype.kind == "f" else datos).astype(np.int16)
    datos16 = resample(datos, sr, 16000).astype(np.float32) / 32768.0
    texto = (stt.transcribir(datos16) or "").strip()
    with open(txt, "w", encoding="utf-8") as f:
        f.write(texto)
    print(f"[tts] texto de la voz de referencia (transcrito, guardado en {os.path.basename(txt)}; corrígelo si falla algo): {texto}")
    return texto


def _ruta_ref() -> str:
    return config.TTS_REF_WAV if os.path.isabs(config.TTS_REF_WAV) else os.path.join(_DIR, config.TTS_REF_WAV)


async def _responde(motor: str) -> bool:
    try:
        if motor in _VLLM_OMNI:
            return (await _cliente().get(url_de(motor) + "/health", timeout=2)).status_code == 200
        r = await _cliente().get(url_de(motor) + "/salud", timeout=2)
        return r.status_code == 200 and r.json().get("ok", False)
    except Exception:
        return False


def _lanzar_servidor(motor: str):
    puerto, venv = REMOTOS[motor]
    servidor = _ruta_wsl(os.path.join(_DIR, "servers", "tts_server.py"))
    ref_texto = _texto_de_referencia() if motor != "pocket" else ""
    venv = f"{config.TTS_VENVS_DIR.rstrip('/')}/{venv}"
    if motor in _VLLM_OMNI:
        cmd = (f"export VLLM_USE_FLASHINFER_SAMPLER=0; exec {venv}/bin/vllm serve {_VLLM_OMNI[motor]} --omni --port {puerto} "
               f"--allowed-local-media-path {_ruta_wsl(_DIR)} --deploy-config {_ruta_wsl(_deploy_config_omni(venv, motor))} "
               f"{os.getenv('TTS_ARGS_' + motor.upper(), '')}")
    else:
        cmd = (f"exec {venv}/bin/python -u {servidor} --modelo {motor} --puerto {puerto} "
           f"--ref {_ruta_wsl(_ruta_ref())} --ref-texto {_shell_quote(ref_texto)}"
           f"{_ARGS_EXTRA.get(motor, '')} {os.getenv('TTS_ARGS_' + motor.upper(), '')}")
    if config.TTS_GPU:
        # PCI_BUS_ID = misma numeración que nvidia-smi (CUDA por defecto pone primero la más potente)
        cmd = f"export CUDA_DEVICE_ORDER=PCI_BUS_ID CUDA_VISIBLE_DEVICES={_shell_quote(config.TTS_GPU)}; " + cmd
    try:
        log = open(os.path.join(_DIR, f"tts_server_{motor}.log"), "wb")
    except PermissionError:   # carpeta del proyecto sin permiso de escritura (es de root): el log va a servers/
        log = open(os.path.join(_DIR, "servers", f"tts_server_{motor}.log"), "wb")
    proc = subprocess.Popen(_prefijo_wsl() + ["bash", "-lc", cmd], stdout=log, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    _procesos[motor] = proc


def _deploy_config_omni(venv: str, motor: str) -> str:
    """Copia de servers/<perfil> con base_config apuntando al qwen3_tts.yaml del venv que se va a usar.
    Perfil: TTS_OMNI_DEPLOY_<MOTOR> del .env (p. ej. TTS_OMNI_DEPLOY_QWEN3V) o, si no está, TTS_OMNI_DEPLOY."""
    perfil = os.getenv(f"TTS_OMNI_DEPLOY_{motor.upper()}", "").strip() or config.TTS_OMNI_DEPLOY
    plantilla = os.path.join(_DIR, "servers", perfil)
    if os.name == "nt":   # el venv vive dentro de WSL: se usa la plantilla tal cual
        return plantilla
    import glob
    candidatos = glob.glob(os.path.join(os.path.expanduser(venv), "lib", "python3*", "site-packages", "vllm_omni", "deploy", "qwen3_tts.yaml"))
    if not candidatos:
        return plantilla
    with open(plantilla, encoding="utf-8") as f:
        lineas = [f"base_config: {candidatos[0]}\n" if l.startswith("base_config:") else l for l in f]
    salida = os.path.join(_DIR, "servers", f"qwen3_tts_pizzeria.{motor}.local.yaml")
    with open(salida, "w", encoding="utf-8") as f:
        f.writelines(lineas)
    return salida


def _prefijo_wsl() -> list[str]:
    """En Windows los servidores corren dentro de WSL; en Linux nativo se lanzan directamente."""
    return ["wsl", "-d", config.WSL_DISTRO, "--"] if os.name == "nt" else []


def _shell_quote(s: str) -> str:
    return "'" + s.replace("'", "'\\''") + "'"


def detener_servidores():
    for motor, p in list(_procesos.items()):
        if p.poll() is None:
            p.terminate()
            try:
                p.wait(5)
            except subprocess.TimeoutExpired:
                p.kill()
        # wsl.exe termina pero el python de dentro puede quedar vivo: se mata por el puerto/nombre
        subprocess.run(_prefijo_wsl() + ["pkill", "-f",
                        f"--port {REMOTOS[motor][0]}" if motor in _VLLM_OMNI else f"tts_server.py --modelo {motor} "],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        _procesos.pop(motor, None)


atexit.register(detener_servidores)


async def ping(motor: str | None = None) -> float:
    """Síntesis mínima para mantener el motor caliente (GPU, cachés). Devuelve segundos hasta el primer audio."""
    # Una frase normal: con textos de una palabra la voz clonada tiende a no saber cuándo parar
    async for _ in stream_pcm("Hola, buenas tardes.", motor):
        pass
    return ultimas_metricas.get("ttfa_s") or 0.0


async def preparar(motor: str | None = None, imprimir=print, espera_max_s: float = 900) -> dict:
    """Deja el motor listo y calentado (arranca el servidor WSL si hace falta). Devuelve métricas de una síntesis de prueba."""
    motor = motor or config.TTS_MOTOR
    if es_remoto(motor) and not await _responde(motor):
        if not config.TTS_AUTOARRANQUE:
            raise RuntimeError(f"{motor} no responde en {url_de(motor)} y TTS_AUTOARRANQUE=false")
        donde = " en WSL" if os.name == "nt" else ""
        imprimir(f"  Arrancando servidor de {motor}{donde} (la primera vez descarga el modelo)...")
        _lanzar_servidor(motor)
        t0 = time.time()
        while not await _responde(motor):
            p = _procesos[motor]
            if p.poll() is not None:
                raise RuntimeError(f"el servidor de {motor} se cerró al arrancar: mira tts_server_{motor}.log")
            if time.time() - t0 > espera_max_s:
                raise RuntimeError(f"el servidor de {motor} no estuvo listo en {espera_max_s:.0f}s: mira tts_server_{motor}.log")
            await asyncio.sleep(1)
        imprimir(f"  Servidor de {motor} listo en {time.time() - t0:.0f}s")
    # la primera síntesis suele ser más lenta (compilación de kernels, caché): se hace una y se mide la segunda
    for _ in range(2):
        async for _ in stream_pcm("Hola, buenas noches. ¿En qué puedo ayudarle?", motor):
            pass
    return dict(ultimas_metricas)
