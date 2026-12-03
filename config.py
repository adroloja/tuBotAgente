from dotenv import load_dotenv
import json
import os

load_dotenv()


def _get(key: str, default=None, required: bool = False):
    val = os.getenv(key, default)
    if required and not val:
        raise ValueError(f"Variable de entorno requerida no definida: {key}")
    return val


# === MODELO LOCAL ===
OLLAMA_URL: str = _get("OLLAMA_URL", "http://localhost:11434/api/chat")
OLLAMA_MODEL: str = _get("OLLAMA_MODEL", "llama3")
OLLAMA_TEMPERATURE: float = float(_get("OLLAMA_TEMPERATURE", "0.3"))
OLLAMA_MAX_TOKENS: int = int(_get("OLLAMA_MAX_TOKENS", "300"))
OLLAMA_TIMEOUT: int = int(_get("OLLAMA_TIMEOUT", "120"))
OLLAMA_NUM_CTX: int = int(_get("OLLAMA_NUM_CTX", "8192"))
OLLAMA_KEEP_ALIVE: str = _get("OLLAMA_KEEP_ALIVE", "30m")

# === OLLAMA EN OTRO ORDENADOR DE LA RED (--llm local o LLM_PROVIDER=local) ===
# IP o URL del equipo con Ollama (allí hay que arrancarlo con OLLAMA_HOST=0.0.0.0). Ej: 192.168.1.50 o http://192.168.1.50:11434
OLLAMA_LAN_URL: str = _get("OLLAMA_LAN_URL", "")
OLLAMA_LAN_MODEL: str = _get("OLLAMA_LAN_MODEL", "")   # vacío = OLLAMA_MODEL


def _parse_think(valor: str):
    """'false'/'true' → bool, 'low'/'medium'/'high' → str (gpt-oss), '' → None (no enviar)."""
    v = (valor or "").strip().lower()
    if not v:
        return None
    if v in ("false", "0", "no", "off"):
        return False
    if v in ("true", "1", "yes", "on"):
        return True
    return v


# Modelos sin soporte de thinking (llama3, granite...) fallan si se envía "think": dejar vacío.
OLLAMA_THINK = _parse_think(_get("OLLAMA_THINK", "false"))

# === PROVEEDOR DE LLM ===
# "ollama" = modelo local (variables OLLAMA_*) | "openai" = API compatible con OpenAI (IONOS AI Model Hub, etc.)
LLM_PROVIDER: str = _get("LLM_PROVIDER", "ollama").strip().lower()
# IONOS: https://openai.inference.de-txl.ionos.com/openai/v1/chat/completions (comprobar en tu panel de IONOS)
LLM_URL: str = _get("LLM_URL", "https://openai.inference.de-txl.ionos.com/openai/v1/chat/completions")
LLM_API_KEY: str = _get("LLM_API_KEY", "")
# Nombre exacto que devuelve GET .../v1/models  (python llm.py --listar)
LLM_MODEL: str = _get("LLM_MODEL", "")
LLM_TIMEOUT: int = int(_get("LLM_TIMEOUT", "60"))
# Por defecto la misma temperatura que el modelo local (OLLAMA_TEMPERATURE)
LLM_TEMPERATURE: float = float(_get("LLM_TEMPERATURE", str(OLLAMA_TEMPERATURE)))

# La API compartida a veces deja la petición en cola 10-30 s antes de contestar (aún sin generar nada).
# Si en LLM_REINTENTO_S no llegan las cabeceras se lanza otra petición igual y gana la primera. 0 = desactivado.
LLM_REINTENTO_S: float = float(_get("LLM_REINTENTO_S", "3.0"))
# Respaldo: si tampoco contesta, LLM_RESPALDO_S después se pregunta también al Ollama de la red (OLLAMA_LAN_URL).
# Desactivado por defecto; se activa con --llm-respaldo al arrancar o LLM_RESPALDO_LOCAL=true.
LLM_RESPALDO_LOCAL: bool = _get("LLM_RESPALDO_LOCAL", "false").strip().lower() in ("1", "true", "si", "sí", "yes")
LLM_RESPALDO_S: float = float(_get("LLM_RESPALDO_S", "2.0"))
# Si el agente lleva este tiempo sin decir nada esperando al modelo, dice "disculpe la espera..." (máx. 2 por turno). 0 = nunca.
LLM_AVISO_ESPERA_S: float = float(_get("LLM_AVISO_ESPERA_S", "4.5"))


def _parse_json_dict(valor: str) -> dict:
    valor = (valor or "").strip()
    if not valor:
        return {}
    try:
        datos = json.loads(valor)
    except json.JSONDecodeError as exc:
        raise ValueError(f"LLM_EXTRA_BODY no es JSON válido: {exc}")
    if not isinstance(datos, dict):
        raise ValueError("LLM_EXTRA_BODY debe ser un objeto JSON")
    return datos


# Campos extra para el cuerpo de la petición. Qwen con razonamiento: {"chat_template_kwargs": {"enable_thinking": false}}
LLM_EXTRA_BODY: dict = _parse_json_dict(_get("LLM_EXTRA_BODY", ""))

# === GEMINI ===
GEMINI_API_KEY: str = _get("GEMINI_API_KEY", "")
GEMINI_MODEL: str = _get("GEMINI_MODEL", "gemini-2.5-flash-native-audio-latest")

# === TELNYX ===
TELNYX_API_KEY: str = _get("TELNYX_API_KEY", "")
TELNYX_PUBLIC_KEY: str = _get("TELNYX_PUBLIC_KEY", "")
SERVER_HOST: str = _get("SERVER_HOST", "0.0.0.0")
SERVER_PORT: int = int(_get("SERVER_PORT", "8000"))
SERVER_PUBLIC_URL: str = _get("SERVER_PUBLIC_URL", "")

# === STT (Whisper) ===
WHISPER_MODEL: str = _get("WHISPER_MODEL", "small")
WHISPER_DEVICE: str = _get("WHISPER_DEVICE", "cpu")
# Linux: carpeta con las librerías CUDA 12 que necesita faster-whisper/ctranslate2 (torch usa CUDA 13)
CUDA12_LIBS: str = _get("CUDA12_LIBS", "/home/adroyoyo/cuda12_libs")
SAMPLE_RATE: int = int(_get("SAMPLE_RATE", "16000"))
SILENCE_THRESHOLD: float = float(_get("SILENCE_THRESHOLD", "0.015"))
SILENCE_DURATION: float = float(_get("SILENCE_DURATION", "2.2"))
MAX_RECORD_SECONDS: int = int(_get("MAX_RECORD_SECONDS", "30"))
# "whisper" (faster-whisper, en este proceso) | "nemotron" (servidor aparte en WSL/Linux: servers/nemotron_server.py)
# | "parakeet" (Parakeet TDT 0.6B v3 con onnx-asr, en este proceso) | "qwen3asr" (servidor aparte: servers/qwen3asr_server.py)
MOTORES_STT = ("whisper", "nemotron", "parakeet", "qwen3asr", "deepgram")
STT_MOTOR: str = _get("STT_MOTOR", "whisper").strip().lower()
NEMOTRON_URL: str = _get("NEMOTRON_URL", "http://localhost:8201")
NEMOTRON_LANG: str = _get("NEMOTRON_LANG", "es-ES")
# Parakeet: nombre de onnx-asr. Cuantización: auto = fp32 en GPU, int8 en CPU | int8 | vacío = fp32.
# cuda necesita onnxruntime-gpu (si no está, va en CPU)
PARAKEET_MODEL: str = _get("PARAKEET_MODEL", "nemo-parakeet-tdt-0.6b-v3")
PARAKEET_QUANT: str = _get("PARAKEET_QUANT", "auto").strip().lower()
PARAKEET_DEVICE: str = _get("PARAKEET_DEVICE", "cuda")
# Qwen3-ASR: Qwen/Qwen3-ASR-0.6B (rápido) o Qwen/Qwen3-ASR-1.7B (más preciso). El servidor va en su propio venv
QWEN3ASR_MODEL: str = _get("QWEN3ASR_MODEL", "Qwen/Qwen3-ASR-0.6B")
QWEN3ASR_URL: str = _get("QWEN3ASR_URL", "http://127.0.0.1:8202")
QWEN3ASR_PYTHON: str = os.path.expanduser(_get("QWEN3ASR_PYTHON", "~/venv-qwen3asr/bin/python"))

# Saludo por plantilla ("Buenas tardes, <local>, le atiende <agente>, su asistente virtual...") en vez de pedírselo al
# modelo: el agente contesta nada más descolgar (el modelo tardaba 0,6-0,8 s, y hasta 23 s con la API fría) y su audio
# se sintetiza una sola vez. false = lo redacta el modelo en cada llamada.
SALUDO_FIJO: bool = _get("SALUDO_FIJO", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")

# === VOIP ===
# "local" = Whisper + Ollama + Edge-TTS | "gemini" = Gemini Live
VOIP_MOTOR: str = _get("VOIP_MOTOR", "local").strip().lower()
# Silencio (s) que cierra el turno del cliente por teléfono. Más corto que SILENCE_DURATION (micro local).
VOIP_SILENCE_DURATION: float = float(_get("VOIP_SILENCE_DURATION", "0.8"))
# Transcripción anticipada: con este silencio (s) ya se manda el audio al STT, sin esperar a VOIP_SILENCE_DURATION. Si el
# cliente sigue hablando se descarta; si calla del todo, el texto ya está listo al cerrar el turno (ahorra el tiempo de STT).
# 0 = desactivada. Solo actúa si es menor que VOIP_SILENCE_DURATION.
VOIP_STT_ANTICIPO_S: float = float(_get("VOIP_STT_ANTICIPO_S", "0.25"))
# Frases fijas (muletillas, saludo, "¿me lo repites?"): se sintetizan una vez al arrancar y luego suenan sin esperar al TTS
TTS_CACHE_FRASES: bool = _get("TTS_CACHE_FRASES", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
# Habla mínima (s) para mandar el turno al STT. Baja para no perder un "sí" seco (~0,2 s): Silero ya descarta el ruido
# y el STT filtra lo que Whisper se inventa ("Gracias.").
VOIP_MIN_SPEECH: float = float(_get("VOIP_MIN_SPEECH", "0.15"))

# Silencio del cliente: si tras hablar el agente pasan VOIP_REPREGUNTA_S sin que el cliente diga nada, se le vuelve a
# preguntar ("Perdone, no le he oído..." + la última pregunta). Si habló pero no se entendió (audio demasiado corto, como
# un "sí" seco, o el STT no sacó texto), se repregunta antes: a los VOIP_REPREGUNTA_NO_ENTENDIDO_S. 0 = desactivado.
VOIP_REPREGUNTA_S: float = float(_get("VOIP_REPREGUNTA_S", "6.0"))
VOIP_REPREGUNTA_NO_ENTENDIDO_S: float = float(_get("VOIP_REPREGUNTA_NO_ENTENDIDO_S", "1.5"))
# Repreguntas seguidas por silencio total antes de despedirse y colgar (línea muerta). 0 = no colgar nunca.
VOIP_MAX_REPREGUNTAS: int = int(_get("VOIP_MAX_REPREGUNTAS", "3"))

# Detección de voz: "silero" (modelo, distingue voz de ruido) | "rms" (umbral de energía SILENCE_THRESHOLD)
VOIP_VAD: str = _get("VOIP_VAD", "silero").strip().lower()
# Probabilidad mínima (0-1) de Silero para considerar que hay voz
VOIP_VAD_THRESHOLD: float = float(_get("VOIP_VAD_THRESHOLD", "0.5"))
# Barge-in: el cliente puede interrumpir al agente mientras habla (se corta el audio y se le escucha)
VOIP_BARGE_IN: bool = _get("VOIP_BARGE_IN", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
# Voz continuada (s) y probabilidad mínima para tomarla como interrupción y no como eco o un "mm-hm"
VOIP_BARGE_IN_SEG: float = float(_get("VOIP_BARGE_IN_SEG", "0.45"))
VOIP_BARGE_IN_THRESHOLD: float = float(_get("VOIP_BARGE_IN_THRESHOLD", "0.7"))
# Segundos del principio del saludo en los que no se puede interrumpir (el eco de la línea disparaba barge-ins falsos)
VOIP_BARGE_IN_GRACIA_S: float = float(_get("VOIP_BARGE_IN_GRACIA_S", "4.0"))

# === TTS (solo modo VoIP local) ===
# "edge" = Edge-TTS (nube) | "piper" = Piper local (más rápido, funciona sin internet)
TTS_MOTOR: str = _get("TTS_MOTOR", "edge").strip().lower()
# Carpeta (relativa al proyecto) con los .onnx de Piper. es_ES-sharvard-medium: hablante 0 = hombre, 1 = mujer.
PIPER_VOICE_DIR: str = _get("PIPER_VOICE_DIR", "tts_voces/piper")
PIPER_VOICE: str = _get("PIPER_VOICE", "es_ES-sharvard-medium")
PIPER_SPEAKER_ID: int = int(_get("PIPER_SPEAKER_ID", "1"))
# Velocidad de habla de Piper: >1 más lenta, <1 más rápida
PIPER_LENGTH_SCALE: float = float(_get("PIPER_LENGTH_SCALE", "1.0"))
# Chatterbox Multilingual (TTS_MOTOR=chatterbox): servidor aparte, servers/chatterbox_server.py
CHATTERBOX_URL: str = _get("CHATTERBOX_URL", "http://localhost:8202")
CHATTERBOX_LANG: str = _get("CHATTERBOX_LANG", "es")

# Motores de TTS seleccionables con --tts (los que no son edge/piper/kokoro corren en WSL, ver tts_stream.py)
MOTORES_TTS: tuple = ("edge", "piper", "kokoro", "chatterbox", "qwen3", "qwen3l", "cosyvoice3", "cosyvoice2", "xtts", "pocket",
                       "qwen3v", "qwen3vs", "cosyvoice3v", "cosyvoice2v", "cartesia")
# Kokoro (ONNX, local): ef_dora/em_alex/em_santa son las voces en español
KOKORO_VOICE: str = _get("KOKORO_VOICE", "ef_dora")
KOKORO_DIR: str = _get("KOKORO_DIR", "tts_voces/kokoro")
# Voz de referencia (clonado) para los motores que clonan: WAV de 5-20 s de un solo hablante + lo que dice, palabra por palabra.
# Si TTS_REF_TEXTO está vacío se transcribe con Whisper la primera vez y se guarda junto al WAV (.txt).
TTS_REF_WAV: str = _get("TTS_REF_WAV", "mi_voz.wav")
TTS_REF_TEXTO: str = _get("TTS_REF_TEXTO", "")
# Volumen de la voz sintetizada (multiplicador; 1.0 = sin cambio, 1.5 = +3.5 dB). Se recorta para no saturar.
TTS_GANANCIA: float = float(_get("TTS_GANANCIA", "1.0"))
# Antes de sintetizar quita exclamaciones (¡!) y MAYÚSCULAS, que hacen que la voz clonada se emocione o grite
TTS_TONO_CALMADO: bool = _get("TTS_TONO_CALMADO", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
# Arrancar solo el servidor WSL del motor elegido si no responde (se apaga al salir). false = lo lanzas tú.
TTS_AUTOARRANQUE: bool = _get("TTS_AUTOARRANQUE", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
# Mantener todo caliente: cada KEEPALIVE_S segundos una petición mínima al LLM y una síntesis corta al TTS, para que
# la primera llamada tras un rato parado no pague el arranque en frío (la API del LLM tardó 46 s en una así). 0 = desactivado.
KEEPALIVE_S: int = int(_get("KEEPALIVE_S", "90"))
WSL_DISTRO: str = _get("WSL_DISTRO", "Ubuntu")
# Carpeta donde están los entornos de los servidores de TTS (venv-vllm-omni, venv-qwen3...). "~" = home del usuario que lanza.
TTS_VENVS_DIR: str = _get("TTS_VENVS_DIR", "~")
# Perfil de vLLM-Omni (en servers/) para qwen3v/qwen3vs: reparto de VRAM por etapa según la tarjeta
TTS_OMNI_DEPLOY: str = _get("TTS_OMNI_DEPLOY", "qwen3_tts_pizzeria.yaml")
# Gráfica para el servidor de TTS, con la numeración de nvidia-smi (orden PCI). Vacío = la que elija CUDA (la más potente).
TTS_GPU: str = _get("TTS_GPU", "").strip()

# === RESPALDO EN LA NUBE (nube.py): STT con Deepgram y TTS con Cartesia (misma voz clonada) ===
# Entra cuando el servidor local no da abasto. Por llamada: si ya hay RESPALDO_MAX_LLAMADAS_LOCALES llamadas con los
# motores locales, la nueva va entera a la nube (0 = sin límite). Por turno: si el motor local falla o tarda más de
# *_RESPALDO_ESPERA_S, esa frase va a la nube y el resto de la llamada también (para no alternar de motor).
# Vacío = sin respaldo (como antes: el TTS cae a Edge-TTS).
STT_RESPALDO: str = _get("STT_RESPALDO", "").strip().lower()          # "" | "deepgram"
TTS_RESPALDO: str = _get("TTS_RESPALDO", "").strip().lower()          # "" | "cartesia"
RESPALDO_MAX_LLAMADAS_LOCALES: int = int(_get("RESPALDO_MAX_LLAMADAS_LOCALES", "0"))
STT_RESPALDO_ESPERA_S: float = float(_get("STT_RESPALDO_ESPERA_S", "3.0"))   # 0 = esperar siempre al local
TTS_RESPALDO_ESPERA_S: float = float(_get("TTS_RESPALDO_ESPERA_S", "2.0"))   # hasta el primer audio; 0 = esperar siempre
DEEPGRAM_API_KEY: str = _get("DEEPGRAM_API_KEY", "").strip()
DEEPGRAM_URL: str = _get("DEEPGRAM_URL", "https://api.deepgram.com").strip().rstrip("/")
DEEPGRAM_MODEL: str = _get("DEEPGRAM_MODEL", "nova-3")
DEEPGRAM_LANG: str = _get("DEEPGRAM_LANG", "es")
# Nombres de las pizzas como "keyterms" (Nova-3) para que los reconozca mejor
DEEPGRAM_KEYTERMS: bool = _get("DEEPGRAM_KEYTERMS", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
CARTESIA_API_KEY: str = _get("CARTESIA_API_KEY", "").strip()
# Id de la voz clonada en Cartesia: se crea con  py nube.py clonar  (sube TTS_REF_WAV)
CARTESIA_VOICE_ID: str = _get("CARTESIA_VOICE_ID", "").strip()
CARTESIA_URL: str = _get("CARTESIA_URL", "https://api.cartesia.ai").strip().rstrip("/")
CARTESIA_MODEL: str = _get("CARTESIA_MODEL", "sonic-3.6")
CARTESIA_VERSION: str = _get("CARTESIA_VERSION", "2026-08-14")
CARTESIA_LANG: str = _get("CARTESIA_LANG", "es")
CARTESIA_SAMPLE_RATE: int = int(_get("CARTESIA_SAMPLE_RATE", "24000"))

# === REGISTRO DE LLAMADAS ===
# Un JSON por llamada (transcripción, herramientas, tiempos, resultado). Contiene datos personales: solo local.
GUARDAR_LLAMADAS: bool = _get("GUARDAR_LLAMADAS", "true").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
LLAMADAS_DIR: str = _get("LLAMADAS_DIR", "llamadas")
# Guarda el audio del cliente de cada turno (WAV 16 kHz) en llamadas/audio/<llamada>/ para comparar motores de STT
# con bench_stt.py. Es la VOZ de personas reales: solo local, avísales de que se graba y bórralo después.
GUARDAR_AUDIO: bool = _get("GUARDAR_AUDIO", "false").strip().lower() in ("1", "true", "yes", "on", "si", "sí")
# Plazo de conservación (RGPD art. 5.1.e): al arrancar el servidor se borra lo más antiguo. 0 = no borrar nunca.
RETENCION_DIAS_LLAMADAS: int = int(_get("RETENCION_DIAS_LLAMADAS", "90"))
RETENCION_DIAS_AUDIO: int = int(_get("RETENCION_DIAS_AUDIO", "30"))
# Frase que se añade al saludo si el modelo no ha dicho ya que es un asistente virtual (transparencia, AI Act art. 50).
AVISO_ASISTENTE: str = _get("AVISO_ASISTENTE", "Soy su asistente virtual.").strip()
# Frase que se añade al saludo para informar de que se registra la llamada (RGPD art. 13). Vacío = no avisar
# (solo si GUARDAR_LLAMADAS=false). Si guardas audio, menciona la grabación de voz.
AVISO_PRIVACIDAD: str = _get("AVISO_PRIVACIDAD", "").strip()
# Sal secreta para los seudónimos de cliente al exportar (py registro_llamada.py exportar). Cámbiala y no la compartas.
REGISTRO_SAL: str = _get("REGISTRO_SAL", "").strip() or "cambia-esta-sal"

# === TRANSFERENCIA A UNA PERSONA ===
# Número (formato internacional, p. ej. +34600123456) al que pasar la llamada si el cliente lo pide.
# Vacío = la herramienta pasar_a_persona no se ofrece. No pongas aquí el número de Telnyx de este agente
# (la llamada se transferiría a sí misma).
TRANSFER_NUMBER: str = _get("TRANSFER_NUMBER", "").strip()

# === EMAIL ===
EMAIL_SENDER: str = _get("EMAIL_SENDER", "")
EMAIL_PASSWORD: str = _get("EMAIL_PASSWORD", "")
EMAIL_RECIPIENT: str = _get("EMAIL_RECIPIENT", "")

# === CARTA ===
CARTA_JSON: str = _get("CARTA_JSON", "cartas/ejemplo_pizzeria.json")

# === SAAS DE GESTIÓN (carta en vivo y comandas) ===
# Con --local [NOMBRE] el agente lee la carta, el horario y el reparto del SaaS y le crea las comandas.
SAAS_URL: str = _get("SAAS_URL", "").strip().rstrip("/")          # p. ej. http://192.168.100.108:8080
# La API key (la genera el dueño en el SaaS) identifica el local. Con --local NOMBRE se usa SAAS_API_KEY_<NOMBRE>.
SAAS_API_KEY: str = _get("SAAS_API_KEY", "").strip()
SAAS_ACTIVO: bool = False                                         # lo pone --local
SAAS_LOCAL: str = ""                                              # el NOMBRE de --local (solo para mostrarlo)
SAAS_TIMEOUT_S: float = float(_get("SAAS_TIMEOUT_S", "6"))
# La carta en vivo se vuelve a leer como mucho cada tantos segundos (al empezar cada turno del cliente)
SAAS_REFRESCO_S: float = float(_get("SAAS_REFRESCO_S", "10"))
# Pedidos que no pudieron entregarse (sin conexión) o de los que no se sabe si llegaron: pedidos/saas/{pendientes,dudosos}
SAAS_PEDIDOS_DIR: str = _get("SAAS_PEDIDOS_DIR", "pedidos/saas")
# Reservas de mesa: antelación mínima (min) si el SaaS no manda la suya (reservationMinAdvanceMinutes, la configura el dueño)
RESERVA_ANTELACION_MIN: int = int(_get("RESERVA_ANTELACION_MIN", "30"))
# El SaaS no guarda cómo se llama el agente ni su voz
SAAS_AGENTE_NOMBRE: str = _get("SAAS_AGENTE_NOMBRE", "María")
SAAS_AGENTE_VOZ: str = _get("SAAS_AGENTE_VOZ", "es-ES-ElviraNeural")
SAAS_AGENTE_PERSONALIDAD: str = _get("SAAS_AGENTE_PERSONALIDAD", "")   # vacío = la de por defecto (ver saas.py)

# === CONECTOR CON EL TPV (PizzaGest) ===
# Token que tiene que mandar el conector de la pizzería. Vacío = conector desactivado (los pedidos no se encolan).
CONECTOR_TOKEN: str = _get("CONECTOR_TOKEN", "").strip()
# Redes desde las que se acepta el conector (por defecto, solo Tailscale). Con ngrok las conexiones llegan
# desde 127.0.0.1: así /conector no queda abierto a internet aunque el resto del servidor lo esté.
CONECTOR_REDES: str = _get("CONECTOR_REDES", "100.64.0.0/10,fd7a:115c:a1e0::/48")
# Minutos sin entrar en PizzaGest antes de mandar un email de alarma
CONECTOR_ALARMA_MIN: float = float(_get("CONECTOR_ALARMA_MIN", "3"))
CONECTOR_DB: str = _get("CONECTOR_DB", "pedidos/cola_tpv.sqlite")


def _url_ollama(destino: str) -> str:
    """'192.168.1.50' / '192.168.1.50:11434' / 'http://192.168.1.50:11434' → URL completa de /api/chat."""
    url = destino.strip().rstrip("/")
    if "://" not in url:
        url = "http://" + url
    if url.count(":") < 2:   # sin puerto
        url += ":11434"
    if not url.endswith("/api/chat"):
        url += "/api/chat"
    return url


def usar_ollama_lan():
    """LLM_PROVIDER=local → Ollama normal, pero con la URL y el modelo del otro ordenador de la red."""
    global LLM_PROVIDER, OLLAMA_URL, OLLAMA_MODEL
    if LLM_PROVIDER != "local":
        return
    if not OLLAMA_LAN_URL or "XXX" in OLLAMA_LAN_URL.upper():
        raise ValueError("Con --llm local (LLM_PROVIDER=local) falta OLLAMA_LAN_URL en .env (IP del ordenador con Ollama, "
                         "p. ej. OLLAMA_LAN_URL=192.168.1.50).")
    LLM_PROVIDER = "ollama"
    OLLAMA_URL = _url_ollama(OLLAMA_LAN_URL)
    OLLAMA_MODEL = OLLAMA_LAN_MODEL or OLLAMA_MODEL


def validar_modo_local():
    usar_ollama_lan()
    if LLM_PROVIDER not in ("ollama", "openai"):
        raise ValueError(f"LLM_PROVIDER debe ser 'ollama', 'local' o 'openai', no '{LLM_PROVIDER}'")
    if LLM_PROVIDER == "openai":
        faltan = [n for n, v in (("LLM_URL", LLM_URL), ("LLM_API_KEY", LLM_API_KEY), ("LLM_MODEL", LLM_MODEL)) if not v]
        if faltan:
            raise ValueError(f"Con LLM_PROVIDER=openai faltan: {', '.join(faltan)}")
    elif not OLLAMA_URL:
        raise ValueError("OLLAMA_URL es obligatoria con LLM_PROVIDER=ollama.")
    global LLM_RESPALDO_LOCAL
    if LLM_RESPALDO_LOCAL and LLM_PROVIDER != "openai":
        print("Aviso: el respaldo local solo se usa con el LLM en la nube (--llm openai); se ignora.")
        LLM_RESPALDO_LOCAL = False
    if LLM_RESPALDO_LOCAL and (not OLLAMA_LAN_URL or "XXX" in OLLAMA_LAN_URL.upper()):
        raise ValueError("--llm-respaldo necesita OLLAMA_LAN_URL en .env (IP del ordenador con Ollama).")
    if STT_MOTOR not in MOTORES_STT:
        raise ValueError(f"STT_MOTOR debe ser uno de {', '.join(MOTORES_STT)}, no '{STT_MOTOR}'")
    if TTS_MOTOR not in MOTORES_TTS:
        raise ValueError(f"TTS_MOTOR debe ser uno de {', '.join(MOTORES_TTS)}, no '{TTS_MOTOR}'")
    validar_nube()


def validar_nube():
    if STT_RESPALDO not in ("", "deepgram"):
        raise ValueError(f"STT_RESPALDO debe ser 'deepgram' o vacío, no '{STT_RESPALDO}'")
    if TTS_RESPALDO not in ("", "cartesia"):
        raise ValueError(f"TTS_RESPALDO debe ser 'cartesia' o vacío, no '{TTS_RESPALDO}'")
    if (STT_RESPALDO == "deepgram" or STT_MOTOR == "deepgram") and not DEEPGRAM_API_KEY:
        raise ValueError("Deepgram necesita DEEPGRAM_API_KEY en .env")
    if TTS_RESPALDO == "cartesia" or TTS_MOTOR == "cartesia":
        faltan = [n for n, v in (("CARTESIA_API_KEY", CARTESIA_API_KEY), ("CARTESIA_VOICE_ID", CARTESIA_VOICE_ID)) if not v]
        if faltan:
            raise ValueError(f"Cartesia necesita {', '.join(faltan)} en .env (la voz se crea con: py nube.py clonar)")


def validar_modo_voip(motor: str = "gemini", relay: bool = False):
    """relay: Telnyx llega por el backend del SaaS; aquí solo hace falta la API key para colgar/transferir."""
    missing = []
    if motor == "gemini" and not GEMINI_API_KEY:
        missing.append("GEMINI_API_KEY")
    if not TELNYX_API_KEY:
        missing.append("TELNYX_API_KEY")
    if not relay and not TELNYX_PUBLIC_KEY:
        missing.append("TELNYX_PUBLIC_KEY")
    if not relay and not SERVER_PUBLIC_URL:
        missing.append("SERVER_PUBLIC_URL")
    if missing:
        raise ValueError(f"Variables requeridas para modo VoIP no definidas: {', '.join(missing)}")
