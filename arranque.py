"""
Selección de motores por flags, común a main_local.py y server_voip.py.

  --perfil actual         Whisper + Ollama + TTS del .env (lo de siempre)
  --perfil experimental   Nemotron ASR + LLM por API (IONOS) + Chatterbox
  --llm local             Ollama en otro ordenador de la red (OLLAMA_LAN_URL del .env)
  --llm-respaldo          con el LLM en la nube, usa ese Ollama de la red si la nube se atasca
  --stt parakeet          Parakeet TDT 0.6B v3 (rápido) | --stt qwen3asr [--stt-modelo 1.7B] Qwen3-ASR (preciso)
  --stt / --tts / --llm   sustituyen un motor suelto (tienen prioridad sobre el perfil y sobre el .env)

Sin flags se usa el .env. Con flags no hace falta tocar el .env para alternar entre arquitecturas.
"""
import argparse
import glob
import os
import re

import config

_DIR = os.path.dirname(os.path.abspath(__file__))
# Dónde se buscan las voces de referencia (WAV + .txt con lo que dice) para --ref
_CARPETAS_REF = ("", "tts_voces/diseno")

PERFILES = {
    "actual": {},
    "experimental": {"STT_MOTOR": "nemotron", "TTS_MOTOR": "chatterbox", "LLM_PROVIDER": "openai"},
}


def aplicar_saas(args: argparse.Namespace):
    """--local / --saas-url → config. Hay que llamarlo antes de abrir_carta()."""
    if getattr(args, "saas_url", None):
        config.SAAS_URL = args.saas_url.strip().rstrip("/")
    if getattr(args, "local", None) is not None:
        config.SAAS_ACTIVO = True
        nombre = args.local.strip()
        config.SAAS_LOCAL = nombre
        if nombre:   # varios locales: una API key por local en el .env (SAAS_API_KEY_ATRACON, SAAS_API_KEY_VESUVIO...)
            variable = "SAAS_API_KEY_" + re.sub(r"\W", "_", nombre.upper())
            if not os.getenv(variable):
                raise SystemExit(f"--local {nombre}: falta {variable} en el .env (la API key de ese local).")
            config.SAAS_API_KEY = os.environ[variable].strip()


def abrir_carta(ruta_json: str | None = None):
    """La carta del SaaS si se arrancó con --local (--local), si no el JSON (--carta o CARTA_JSON)."""
    if config.SAAS_ACTIVO:
        import saas
        return saas.cargar_carta_saas()
    from carta import cargar_carta
    return cargar_carta(ruta_json or config.CARTA_JSON)


def anadir_argumentos(parser: argparse.ArgumentParser):
    parser.add_argument("--local", nargs="?", const="", default=None, metavar="NOMBRE",
                        help="Conecta el agente al SaaS de gestión: carta, horario y reparto en vivo y comandas creadas allí. "
                             "Sin valor usa SAAS_API_KEY del .env; con NOMBRE usa SAAS_API_KEY_<NOMBRE> (un local por clave). "
                             "Necesita SAAS_URL en el .env o --saas-url")
    parser.add_argument("--saas-url", default=None, metavar="URL",
                        help="Dirección del SaaS, p. ej. http://192.168.100.108:8080 (sustituye a SAAS_URL del .env)")
    parser.add_argument("--perfil", choices=sorted(PERFILES), default=None,
                        help="Conjunto de motores. experimental = Nemotron + API LLM (IONOS) + Chatterbox")
    parser.add_argument("--stt", choices=list(config.MOTORES_STT), default=None,
                        help="Reconocimiento de voz: whisper | nemotron | parakeet = Parakeet TDT 0.6B v3 (onnx-asr) | "
                             "qwen3asr = Qwen3-ASR en servidor aparte (se arranca solo). Por defecto STT_MOTOR del .env")
    parser.add_argument("--stt-modelo", default=None, metavar="MODELO",
                        help="Modelo del STT elegido: con qwen3asr, 0.6B o 1.7B (o el nombre completo de Hugging Face); "
                             "con parakeet, el nombre de onnx-asr; con whisper, igual que --whisper")
    parser.add_argument("--tts", choices=list(config.MOTORES_TTS), default=None,
                        help="Voz (todas en streaming): edge = nube | piper, kokoro = locales muy rápidos | "
                             "chatterbox, qwen3 (0.6B), qwen3l (1.7B), cosyvoice3, cosyvoice2, xtts, pocket = naturales, en WSL con GPU "
                             "(se arrancan solos). Por defecto TTS_MOTOR del .env")
    parser.add_argument("--whisper", default=None, metavar="MODELO",
                        help="Modelo de Whisper (implica --stt whisper): large-v3-turbo = rápido | large-v3 = más preciso y más lento | "
                             "medium, small... Sustituye a WHISPER_MODEL del .env")
    parser.add_argument("--llm", choices=["ollama", "local", "openai"], default=None,
                        help="Modelo de lenguaje: ollama = este ordenador | local = Ollama en otro ordenador de la red "
                             "(OLLAMA_LAN_URL / OLLAMA_LAN_MODEL del .env) | openai = API compatible, p. ej. IONOS (por defecto LLM_PROVIDER del .env)")
    parser.add_argument("--llm-modelo", default=None,
                        help="Nombre del modelo: en la API sustituye a LLM_MODEL; con --llm ollama/local, a OLLAMA_MODEL/OLLAMA_LAN_MODEL")
    parser.add_argument("--llm-respaldo", action="store_true",
                        help="Con el LLM en la nube: si se atasca (ni el reintento contesta), pregunta también al Ollama "
                             "de la red (OLLAMA_LAN_URL / OLLAMA_LAN_MODEL) y se queda con el primero. Igual que LLM_RESPALDO_LOCAL=true")
    parser.add_argument("--voz", default=None,
                        help="Voz de Piper a cargar (nombre del .onnx sin extensión, ej. es_ES-davefx-medium). Implica --tts piper")
    parser.add_argument("--ref", nargs="?", const="?", default=None, metavar="VOZ",
                        help="Voz de referencia para clonar (qwen3v/qwen3vs...): WAV + .txt al lado con lo que dice. "
                             "Vale el nombre corto (aitana -> mi_voz_aitana.wav), el nombre del WAV o una ruta. "
                             "Sin valor muestra un menú con las disponibles. Sustituye a TTS_REF_WAV/TTS_REF_TEXTO del .env")


def aplicar(args: argparse.Namespace):
    """Vuelca los flags en `config` (prioridad: flag suelto > perfil > .env) y valida."""
    p = PERFILES[args.perfil] if args.perfil else {}
    aplicar_saas(args)
    if args.voz:
        config.PIPER_VOICE = args.voz
        args.tts = args.tts or "piper"
    if args.whisper:
        config.WHISPER_MODEL = args.whisper
        args.stt = args.stt or "whisper"
    config.STT_MOTOR = args.stt or p.get("STT_MOTOR") or config.STT_MOTOR
    if args.stt_modelo:
        _aplicar_stt_modelo(args.stt_modelo)
    config.TTS_MOTOR = args.tts or p.get("TTS_MOTOR") or config.TTS_MOTOR
    config.LLM_PROVIDER = args.llm or p.get("LLM_PROVIDER") or config.LLM_PROVIDER
    if args.llm_modelo:
        config.LLM_MODEL = args.llm_modelo
        if config.LLM_PROVIDER in ("ollama", "local"):
            config.OLLAMA_MODEL = config.OLLAMA_LAN_MODEL = args.llm_modelo
    if args.ref:
        _aplicar_ref(args.ref)
    if getattr(args, "llm_respaldo", False):
        config.LLM_RESPALDO_LOCAL = True
    config.validar_modo_local()


def _aplicar_stt_modelo(modelo: str):
    if config.STT_MOTOR == "qwen3asr":
        corto = modelo.upper().removeprefix("QWEN3-ASR-")
        config.QWEN3ASR_MODEL = f"Qwen/Qwen3-ASR-{corto}" if corto in ("0.6B", "1.7B") else modelo
    elif config.STT_MOTOR == "parakeet":
        config.PARAKEET_MODEL = modelo
    elif config.STT_MOTOR == "whisper":
        config.WHISPER_MODEL = modelo
    else:
        raise ValueError(f"--stt-modelo no se aplica a {config.STT_MOTOR}")


def voces_ref() -> list[str]:
    """WAVs de referencia disponibles (rutas relativas al proyecto) que tienen su .txt al lado."""
    voces = []
    for carpeta in _CARPETAS_REF:
        for wav in sorted(glob.glob(os.path.join(_DIR, carpeta, "*.wav"))):
            if os.path.exists(os.path.splitext(wav)[0] + ".txt"):
                voces.append(os.path.relpath(wav, _DIR))
    return voces


def _buscar_ref(nombre: str) -> str | None:
    base = nombre[:-4] if nombre.lower().endswith(".wav") else nombre
    candidatos = [base]
    for carpeta in _CARPETAS_REF:
        candidatos += [os.path.join(_DIR, carpeta, base), os.path.join(_DIR, carpeta, "mi_voz_" + base)]
    for c in candidatos:
        if os.path.isfile(c + ".wav"):
            return os.path.abspath(c + ".wav")
    return None


def _elegir_ref() -> str:
    voces = voces_ref()
    if not voces:
        raise SystemExit("--ref: no hay ningún WAV con su .txt en " + ", ".join(c or "." for c in _CARPETAS_REF))
    actual = os.path.normpath(config.TTS_REF_WAV)
    print("Voces de referencia disponibles:")
    for i, v in enumerate(voces, 1):
        print(f"  {i}) {v}" + ("   (la del .env)" if os.path.normpath(v) == actual else ""))
    while True:
        try:
            r = input(f"Elige una voz [1-{len(voces)}]: ").strip()
        except EOFError:
            raise SystemExit("--ref: sin respuesta")
        if r.isdigit() and 1 <= int(r) <= len(voces):
            return os.path.join(_DIR, voces[int(r) - 1])
        encontrada = _buscar_ref(r) if r else None
        if encontrada:
            return encontrada


def _aplicar_ref(valor: str):
    wav = _elegir_ref() if valor == "?" else _buscar_ref(valor)
    if not wav:
        raise SystemExit(f"--ref: no encuentro la voz '{valor}'. Disponibles: {', '.join(voces_ref()) or 'ninguna'}")
    config.TTS_REF_WAV = wav
    txt = os.path.splitext(wav)[0] + ".txt"
    if os.path.exists(txt):
        with open(txt, encoding="utf-8") as f:
            config.TTS_REF_TEXTO = f.read().strip()
    else:   # sin .txt: vacío para que tts_stream lo transcriba con Whisper y lo guarde al lado
        config.TTS_REF_TEXTO = ""
    if not os.path.abspath(wav).startswith(_DIR + os.sep):
        print(f"Aviso: {wav} está fuera del proyecto; vLLM-Omni (qwen3v/qwen3vs) solo lee audios de {_DIR}")


def resumen() -> str:
    import llm
    tts = config.TTS_MOTOR
    if tts == "piper":
        tts += f" ({config.PIPER_VOICE}, hablante {config.PIPER_SPEAKER_ID})"
    elif tts == "kokoro":
        tts += f" ({config.KOKORO_VOICE})"
    elif tts == "cartesia":
        tts += f" (nube, voz {config.CARTESIA_VOICE_ID[:8]}...)"
    elif tts not in ("edge", "chatterbox"):
        ref = config.TTS_REF_WAV
        tts += f" (WSL, voz clonada de {os.path.relpath(ref, _DIR) if os.path.isabs(ref) else ref})"
    stt = config.STT_MOTOR + " (" + describir_stt() + ")"
    texto = f"  STT: {stt}\n  LLM: {llm.descripcion()}\n  TTS: {tts}"
    import nube
    respaldo = [n for n, si in (("STT Deepgram", nube.stt_disponible() and config.STT_MOTOR != "deepgram"),
                                ("TTS Cartesia", nube.tts_disponible() and config.TTS_MOTOR != "cartesia")) if si]
    if respaldo:
        limite = config.RESPALDO_MAX_LLAMADAS_LOCALES
        cuando = f"y desde la llamada {limite + 1}.ª a la vez" if limite else "sin límite de llamadas locales"
        texto += f"\n  Respaldo en la nube: {' + '.join(respaldo)} (si el local falla o tarda, {cuando})"
    return texto


def precalentar(imprimir=print):
    """Carga/calienta cada motor y muestra cuánto tarda. Si un motor experimental falla, vuelve al de siempre."""
    import llm

    if config.STT_MOTOR == "nemotron":
        import stt_nemotron
        try:
            imprimir(f"Nemotron: calentado en {stt_nemotron.precalentar():.2f}s")
        except Exception as exc:
            imprimir(f"  Aviso: Nemotron no responde en {config.NEMOTRON_URL} ({type(exc).__name__}: {exc}). Uso Whisper.")
            config.STT_MOTOR = "whisper"
    if config.STT_MOTOR == "parakeet":
        import numpy as np
        import stt
        try:
            imprimir(f"Cargando Parakeet ({describir_stt()}; la primera vez descarga ~700 MB)...")
            stt._get_parakeet()
            import time
            t0 = time.perf_counter()
            stt._transcribir_parakeet(np.zeros(16000, dtype=np.float32))
            imprimir(f"  Parakeet listo (1 s de audio en {time.perf_counter() - t0:.2f}s)")
        except Exception as exc:
            imprimir(f"  Aviso: no se pudo cargar Parakeet ({type(exc).__name__}: {exc}). "
                     "¿Falta pip install onnx-asr? Uso Whisper.")
            config.STT_MOTOR = "whisper"
    if config.STT_MOTOR == "qwen3asr":
        try:
            preparar_qwen3asr(imprimir)
        except Exception as exc:
            imprimir(f"  Aviso: Qwen3-ASR no arrancó ({exc}). Uso Whisper.")
            config.STT_MOTOR = "whisper"
    if config.STT_MOTOR == "whisper":
        import numpy as np
        import stt
        imprimir(f"Cargando Whisper ({config.WHISPER_MODEL} en {config.WHISPER_DEVICE})...")
        stt._get_model()
        # La primera transcripción en CUDA tarda ~1 s extra (inicialización): calentarla aquí
        stt.transcribir(np.zeros(16000, dtype=np.float32))

    # El TTS va ANTES que el LLM: vLLM-Omni necesita su trozo de VRAM libre al arrancar, mientras que Ollama
    # se adapta a lo que quede (reparte entre las dos gráficas o baja capas a CPU). Al revés, el TTS da OOM.
    # También con el LLM en la nube: el modelo local puede seguir en VRAM por OLLAMA_KEEP_ALIVE de otra ejecución.
    if config.TTS_MOTOR not in ("edge", "piper", "kokoro", "cartesia"):
        _descargar_ollama_local(imprimir)

    if config.TTS_MOTOR != "edge":
        import asyncio
        import concurrent.futures
        import tts_stream
        motor = config.TTS_MOTOR
        try:
            # main_local.py llama a precalentar() ya dentro de un bucle de asyncio: en un hilo aparte siempre vale
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                m = pool.submit(asyncio.run, tts_stream.preparar(motor, imprimir)).result()
            imprimir(f"TTS {motor}: listo · primer audio {1000 * m['ttfa_s']:.0f} ms, rtf {m['rtf']:.2f} "
                     f"({m['audio_s']:.1f}s de audio en {m['total_s']:.2f}s)")
        except Exception as exc:
            imprimir(f"  Aviso: no se pudo preparar {motor} ({type(exc).__name__}: {exc}). Sigo con Edge-TTS.")
            config.TTS_MOTOR = "edge"

    imprimir(f"Calentando LLM: {llm.descripcion()}...")
    try:
        imprimir(f"  LLM listo en {llm.precalentar():.2f}s")
    except Exception as exc:
        imprimir(f"  Aviso: no se pudo precalentar el LLM ({exc}).")
    if config.LLM_RESPALDO_LOCAL:
        imprimir(f"Respaldo local activado: {llm._modelo_respaldo()} @ {llm._url_respaldo()} "
                 f"(entra si la nube no contesta en {config.LLM_REINTENTO_S + config.LLM_RESPALDO_S:.1f}s)")
        try:
            imprimir(f"  Respaldo listo en {llm.precalentar_respaldo():.2f}s")
        except Exception as exc:
            imprimir(f"  Aviso: el Ollama de respaldo no responde ({type(exc).__name__}: {exc}). Se volverá a intentar en cada llamada.")


def describir_stt() -> str:
    m = config.STT_MOTOR
    if m == "nemotron":
        return f"{config.NEMOTRON_URL}, {config.NEMOTRON_LANG}"
    if m == "parakeet":
        import stt
        try:
            donde = "cuda" if stt.parakeet_en_gpu() else "cpu"
        except ImportError:
            donde = "?"
        return f"{config.PARAKEET_MODEL}, {config.PARAKEET_QUANT or 'fp32'}, {donde}"
    if m == "qwen3asr":
        return f"{config.QWEN3ASR_MODEL}, {config.QWEN3ASR_URL}"
    if m == "deepgram":
        return f"{config.DEEPGRAM_MODEL}, nube"
    return f"{config.WHISPER_MODEL}, {config.WHISPER_DEVICE}"


_proceso_qwen3asr = None


def preparar_qwen3asr(imprimir=print, espera_max_s: float = 900):
    """Deja el servidor de Qwen3-ASR listo con el modelo pedido: si no responde lo arranca; si tiene otro modelo
    cargado, lo reinicia. Lo arrancado aquí se para al salir."""
    import atexit
    import signal
    import subprocess
    import time
    from urllib.parse import urlparse
    import numpy as np
    import stt

    salud = stt.qwen3asr_salud()
    if salud and salud.get("ok") and salud.get("modelo") != config.QWEN3ASR_MODEL and salud.get("pid"):
        imprimir(f"  El servidor de Qwen3-ASR tiene {salud.get('modelo')}: lo reinicio con {config.QWEN3ASR_MODEL}")
        os.kill(int(salud["pid"]), signal.SIGTERM)
        for _ in range(30):
            if stt.qwen3asr_salud() is None:
                break
            time.sleep(0.5)
        salud = None
    if not (salud and salud.get("ok")):
        global _proceso_qwen3asr
        if not os.path.exists(config.QWEN3ASR_PYTHON):
            raise RuntimeError(f"no existe {config.QWEN3ASR_PYTHON} (instálalo como dice servers/qwen3asr_server.py)")
        url = urlparse(config.QWEN3ASR_URL)
        imprimir(f"  Arrancando servidor de Qwen3-ASR ({config.QWEN3ASR_MODEL}; la primera vez descarga el modelo)...")
        log_ruta = os.path.join(_DIR, "servers", "qwen3asr_server.log")
        _proceso_qwen3asr = subprocess.Popen(
            [config.QWEN3ASR_PYTHON, "-u", os.path.join(_DIR, "servers", "qwen3asr_server.py"),
             "--modelo", config.QWEN3ASR_MODEL, "--host", url.hostname or "127.0.0.1", "--puerto", str(url.port or 8202)],
            stdout=open(log_ruta, "wb"), stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        atexit.register(lambda p=_proceso_qwen3asr: p.poll() is None and p.terminate())
        t0 = time.time()
        while not (stt.qwen3asr_salud() or {}).get("ok"):
            if _proceso_qwen3asr.poll() is not None:
                raise RuntimeError(f"el servidor se cerró al arrancar: mira {log_ruta}")
            if time.time() - t0 > espera_max_s:
                raise RuntimeError(f"no estuvo listo en {espera_max_s:.0f}s: mira {log_ruta}")
            time.sleep(1)
        imprimir(f"  Servidor de Qwen3-ASR listo en {time.time() - t0:.0f}s")
    t0 = time.perf_counter()
    stt._transcribir_qwen3asr(np.zeros(16000, dtype=np.float32))
    imprimir(f"  Qwen3-ASR listo (1 s de audio en {time.perf_counter() - t0:.2f}s)")


def _descargar_ollama_local(imprimir=print):
    """Si el modelo sigue en VRAM de una ejecución anterior (OLLAMA_KEEP_ALIVE), lo saca para que el TTS quepa.
    Solo con Ollama en este mismo ordenador; luego el calentamiento del LLM lo vuelve a cargar en lo que quede libre."""
    from urllib.parse import urlparse
    import httpx
    url = urlparse(config.OLLAMA_URL)
    if url.hostname not in ("localhost", "127.0.0.1", "::1"):
        return
    base = f"{url.scheme}://{url.netloc}"
    try:
        cargados = [m.get("name") for m in httpx.get(f"{base}/api/ps", timeout=5).json().get("models", [])]
        for nombre in cargados:
            httpx.post(f"{base}/api/generate", json={"model": nombre, "keep_alive": 0}, timeout=30)
        if cargados:
            imprimir(f"  Liberada la VRAM de Ollama ({', '.join(cargados)}) para arrancar antes el TTS")
    except Exception as exc:
        imprimir(f"  Aviso: no se pudo descargar el modelo de Ollama ({type(exc).__name__}: {exc})")


def _gpus_visibles() -> list[str] | None:
    """Bus PCI de cada gráfica que ve el driver; None si nvidia-smi falla (driver caído) o no existe."""
    import subprocess
    try:
        r = subprocess.run(["nvidia-smi", "--query-gpu=pci.bus_id", "--format=csv,noheader"],
                           capture_output=True, text=True, timeout=15)
    except FileNotFoundError:
        return []
    except Exception:
        return None
    if r.returncode != 0:
        return None
    return sorted(l.strip() for l in r.stdout.splitlines() if l.strip())


def mantener_caliente(imprimir=print):
    """Hilo en segundo plano que repite cada config.KEEPALIVE_S una petición mínima al LLM y al TTS.
    Evita el arranque en frío tras un rato sin llamadas, avisa si el LLM tarda de más y relanza el servidor de TTS si se cayó.
    Si una gráfica se ha caído del bus (Xid 79) no relanza nada: CUDA no se recupera sin reiniciar el ordenador."""
    if config.KEEPALIVE_S <= 0:
        return
    import asyncio
    import threading
    import time

    import llm

    gpus_inicio = _gpus_visibles()

    def gpu_caida() -> str | None:
        if not gpus_inicio:   # sin GPU NVIDIA o nvidia-smi ya fallaba al arrancar: no hay con qué comparar
            return None
        ahora = _gpus_visibles()
        if ahora is None:
            return "nvidia-smi no responde"
        perdidas = [b for b in gpus_inicio if b not in ahora]
        return f"falta(n) {', '.join(perdidas)}" if perdidas else None

    def bucle():
        loop = asyncio.new_event_loop()   # un solo bucle: el cliente HTTP del TTS se reutiliza entre pings
        avisado_gpu = False
        while True:
            time.sleep(config.KEEPALIVE_S)
            caida = gpu_caida()
            if caida:
                if not avisado_gpu:
                    imprimir(f"[keepalive] ¡GPU CAÍDA! ({caida}). Los modelos en esa gráfica se han perdido y CUDA no se "
                             f"recupera sin REINICIAR el ordenador. Mira 'journalctl -k | grep -i xid' "
                             f"(Xid 79 = se cayó del bus: alimentación o PCIe).")
                    avisado_gpu = True
                continue
            avisado_gpu = False
            try:
                t = llm.precalentar()
                if t > 3:
                    imprimir(f"[keepalive] el LLM tardó {t:.1f}s (estaba frío); ya está caliente")
            except Exception as exc:
                imprimir(f"[keepalive] LLM sin respuesta ({type(exc).__name__}: {str(exc)[:100]})")
            if config.TTS_MOTOR not in ("edge", "cartesia"):   # los de la nube no se enfrían (y se pagan por carácter)
                import tts_stream
                try:
                    loop.run_until_complete(tts_stream.ping(config.TTS_MOTOR))
                except Exception as exc:
                    imprimir(f"[keepalive] TTS {config.TTS_MOTOR} no responde ({type(exc).__name__}): intento relanzarlo")
                    try:
                        loop.run_until_complete(tts_stream.preparar(config.TTS_MOTOR, imprimir))
                    except Exception as exc2:
                        imprimir(f"[keepalive] no se pudo relanzar el TTS: {exc2}")

    threading.Thread(target=bucle, name="keepalive", daemon=True).start()
    imprimir(f"Mantenimiento en caliente: LLM y TTS cada {config.KEEPALIVE_S}s")
