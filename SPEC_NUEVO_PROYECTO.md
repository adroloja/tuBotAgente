# Especificación Técnica: Agente de Pedidos de Pizzería (Nueva Versión)

## Contexto y objetivo

Construir desde cero un sistema de agente conversacional para tomar pedidos en una pizzería. El sistema debe:

1. **Cargarse completamente desde un fichero JSON de carta** — nombre del restaurante, datos de contacto, menú completo, configuración del agente. No hay nada hardcodeado sobre ninguna pizzería concreta.
2. **Funcionar en modo local** con Ollama (sin internet, conversación por texto en consola o voz con Whisper + Edge-TTS).
3. **Funcionar en modo VoIP** con `server_voip.py` que conecta Telnyx (llamadas telefónicas) con Gemini Live (voz en tiempo real a través de WebSocket).
4. **Generar un PDF del pedido** y enviarlo por email al final de cada conversación.

El stack es Python. El proyecto lo desarrollaremos en Windows 11 con Python 3.13.

---

## Estructura de ficheros a crear

```
pizzeria-agent/
├── main_local.py          # Entrada: modo local (Ollama + Whisper + Edge-TTS)
├── server_voip.py         # Entrada: modo VoIP (Telnyx ↔ Gemini Live)
├── agent_local.py         # Agente para Ollama (HTTP polling)
├── agent_live.py          # Agente para Gemini Live (WebSocket)
├── carta.py               # Cargador y tools de carta desde JSON
├── stt.py                 # Speech-to-text (faster-whisper, CPU)
├── tts.py                 # Text-to-speech (Edge-TTS + pygame)
├── pdf_pedido.py          # Generación PDF + envío email
├── config.py              # Lee .env y expone constantes
├── .env.example           # Plantilla de variables de entorno
├── requirements.txt       # Dependencias Python
└── cartas/
    └── ejemplo_pizzeria.json   # Carta de ejemplo con formato completo
```

---

## 1. Formato del JSON de carta (`cartas/*.json`)

Este es el contrato central del sistema. Todo — nombre, prompt del agente, menú, horarios — viene de aquí.

```json
{
  "restaurante": {
    "nombre": "Pizzería Ejemplo",
    "telefono": "958 000 000",
    "direccion": "Calle Mayor 1, Loja",
    "horario": {
      "semana": "13:00 - 16:00 y 20:00 - 23:30",
      "finde": "13:00 - 16:30 y 20:00 - 00:00"
    },
    "servicio_domicilio": true,
    "minimo_domicilio": "12€",
    "tiempo_entrega": "30-40 min"
  },
  "agente": {
    "nombre": "María",
    "voz_edge_tts": "es-ES-ElviraNeural",
    "voz_gemini": "Aoede",
    "idioma": "es",
    "personalidad": "Eres María, empleada de Pizzería Ejemplo. Hablas por teléfono, no eres una IA. Eres amable y eficiente. Usas muletillas ocasionales como 'Mmm', 'A ver', 'Bueno'. Máximo 12 palabras por frase. Una pregunta por turno."
  },
  "carta": [
    {
      "categoria": "Pizzas",
      "platos": [
        {
          "nombre": "Margarita",
          "precios": {
            "P": "8,40€",
            "M": "10,20€",
            "G": "13,80€",
            "XXL": "19,50€"
          },
          "ingredientes": ["Tomate", "Mozzarella", "Orégano"],
          "descripcion": "La clásica italiana",
          "disponible": true
        }
      ]
    },
    {
      "categoria": "Bebidas",
      "platos": [
        {
          "nombre": "Coca-Cola",
          "precios": {
            "33cl": "1,80€",
            "2L": "3,50€"
          },
          "ingredientes": [],
          "descripcion": "",
          "disponible": true
        }
      ]
    }
  ]
}
```

### Notas sobre el formato JSON

- `precios` es un dict flexible — puede tener claves P/M/G/XXL para pizzas, o tallas propias para otros productos. Si solo hay un precio, usar `{"unico": "X€"}`.
- `disponible: false` excluye el plato de las respuestas del agente.
- `agente.personalidad` es el texto base del system prompt; el sistema añade automáticamente el menú y el flujo de conversación.
- Todos los campos de `restaurante` y `agente` son obligatorios.

---

## 2. `carta.py` — Cargador y tools de carta

```python
# Responsabilidades:
# - Cargar y validar el JSON de carta
# - Exponer las funciones-tool que usan los agentes
# - Formatear el menú como texto compacto para el system prompt

class Carta:
    def __init__(self, ruta_json: str):
        # Carga el JSON, valida campos obligatorios, indexa platos por nombre

    def como_texto_compacto(self) -> str:
        # Devuelve el menú completo como string de texto plano
        # Formato por categoría: "PIZZAS: Margarita (P:8.40€,M:10.20€) [Tomate,Mozz]; ..."
        # Usado en el system prompt del agente local

    def consultar_categoria(self, categoria: str) -> str:
        # Búsqueda fuzzy por nombre de categoría (difflib)
        # Devuelve todos los platos de esa categoría formateados

    def buscar_plato(self, nombre: str) -> str:
        # Búsqueda fuzzy por nombre de plato (difflib, ratio > 0.6)
        # Devuelve nombre, precios, ingredientes

    def info_restaurante(self) -> str:
        # Devuelve datos del restaurante (nombre, tel, horario, domicilio)

    def tools_para_gemini(self) -> list[dict]:
        # Devuelve la lista de tool declarations en formato Gemini API
        # Tools: consultar_categoria, buscar_plato, confirmar_pedido

    def ejecutar_tool(self, nombre_tool: str, args: dict) -> str:
        # Dispatcher: llama a la función correcta según nombre_tool
        # Solo para consultar_categoria y buscar_plato
        # confirmar_pedido es manejado por el agente, no por Carta

# Instancia global (se inicializa al arrancar)
carta: Carta = None

def cargar_carta(ruta: str) -> Carta:
    # Crea e inicializa la instancia global carta
```

---

## 3. `config.py` — Configuración

Lee `.env` con `python-dotenv`. Expone constantes tipadas.

### Variables de entorno requeridas

```env
# === MODELO LOCAL ===
OLLAMA_URL=http://localhost:11434/api/chat
OLLAMA_MODEL=mi-modelo-pizzeria
OLLAMA_TEMPERATURE=0.3
OLLAMA_MAX_TOKENS=300
OLLAMA_TIMEOUT=120

# === GEMINI (para server_voip.py) ===
GEMINI_API_KEY=
GEMINI_MODEL=gemini-2.0-flash-live-001

# === TELNYX (para server_voip.py) ===
TELNYX_API_KEY=
TELNYX_PUBLIC_KEY=
SERVER_HOST=0.0.0.0
SERVER_PORT=8000
SERVER_PUBLIC_URL=https://tu-subdominio.ngrok-free.app

# === STT (Whisper) ===
WHISPER_MODEL=small
WHISPER_DEVICE=cpu
SAMPLE_RATE=16000
SILENCE_THRESHOLD=0.015
SILENCE_DURATION=2.2
MAX_RECORD_SECONDS=30

# === EMAIL ===
EMAIL_SENDER=
EMAIL_PASSWORD=
EMAIL_RECIPIENT=

# === CARTA ===
CARTA_JSON=cartas/ejemplo_pizzeria.json
```

`config.py` debe:
- Cargar `.env` al importarse.
- Exponer cada variable como constante con tipo correcto (`str`, `float`, `int`).
- Lanzar un `ValueError` claro si falta alguna variable obligatoria según el modo de uso.

---

## 4. `agent_local.py` — Agente Ollama

### Clase `AgenteLocal`

```python
class AgenteLocal:
    def __init__(self, carta: Carta):
        # Construye el system prompt completo:
        #   1. agente.personalidad del JSON
        #   2. Info del restaurante (nombre, tel, horario, domicilio)
        #   3. Menú completo como texto compacto (carta.como_texto_compacto())
        #   4. Instrucciones de flujo (ver abajo)
        # Inicializa historial = []

    def chat(self, mensaje_usuario: str) -> str:
        # POST a Ollama API con historial completo
        # Limpia respuesta: quita <think>...</think>, markdown **, ##
        # Añade al historial
        # Devuelve texto limpio

    def saludo_inicial(self) -> str:
        # Genera saludo de apertura llamando a chat con mensaje especial
        # Ejemplo: "genera un saludo de apertura breve para atender al cliente"

    def extraer_pedido(self) -> dict | None:
        # Intenta extraer JSON del pedido del historial de conversación
        # Estrategia 1: busca bloque ```json {...}``` en el último mensaje del asistente
        # Estrategia 2: llama a Ollama con prompt específico de extracción
        # Devuelve dict con keys: tipo_pedido, items, nombre_cliente, direccion, notas
        # Devuelve None si no hay pedido

    def reiniciar(self):
        # Limpia historial
```

### System prompt (instrucciones de flujo que se añaden automáticamente)

```
FLUJO DE CONVERSACIÓN:
1. Toma los artículos que quiere el cliente. Pregunta el tamaño para las pizzas.
2. Cuando el cliente no quiera nada más, pregunta: ¿Es para recoger o a domicilio?
3. Si es domicilio: pide nombre y dirección.
   Si es para recoger: solo pide el nombre.
4. Confirma el pedido en voz alta: artículos y precio total.
5. Di "pedido confirmado" o "marchando tu pedido" y despídete.
6. Al final, incluye en tu respuesta un bloque JSON con el pedido:
```json
{"tipo_pedido": "domicilio|recoger", "nombre_cliente": "...", "direccion": "...|null", "items": [{"nombre": "...", "cantidad": N, "precio": "..."}], "notas": "..."}
```
```

---

## 5. `agent_live.py` — Agente Gemini Live (WebSocket)

### Clase `AgenteLive`

```python
class AgenteLive:
    def __init__(self, carta: Carta):
        # Construye system prompt con personalidad + info restaurante
        # (SIN menú completo — el agente usa tools para consultar)
        # Inicializa colas y flags

    # Estado interno
    audio_in_queue: asyncio.Queue    # PCM int16 chunks hacia Gemini
    audio_out_queue: asyncio.Queue   # PCM int16 chunks desde Gemini
    historial_texto: list[str]       # Transcripciones acumuladas
    pedido_confirmado: dict | None   # Se rellena cuando se llama confirmar_pedido tool
    _is_done: asyncio.Event          # Señal de fin de sesión
    silenciar_mic: bool              # True tras la despedida

    async def run_session(self):
        # Abre WebSocket a Gemini Live
        # Envía setup: model, system_instruction, tools (de carta.tools_para_gemini())
        # Lanza _send_loop y _receive_loop concurrentemente

    async def _send_loop(self, ws):
        # Lee audio_in_queue y envía chunks PCM a Gemini como base64

    async def _receive_loop(self, ws):
        # Procesa mensajes de Gemini:
        # - serverContent.inputTranscript → añadir a historial_texto
        # - serverContent.modelTurn.parts[].text → añadir a historial_texto
        # - serverContent.modelTurn.parts[].inlineData → añadir PCM a audio_out_queue
        # - toolCall → despachar con carta.ejecutar_tool() o manejar confirmar_pedido
        # - Detectar despedida en texto ("hasta luego", "adiós", "buen provecho") → silenciar_mic=True + _is_done.set()

    async def _enviar_tool_response(self, ws, tool_call_id: str, resultado: str):
        # Envía respuesta de tool a Gemini con formato correcto

    def extraer_pedido(self) -> dict | None:
        # Si pedido_confirmado existe, devolverlo directamente
        # Fallback: llamada REST a Gemini Classic con historial_texto para extraer JSON
```

### System prompt para Gemini Live (más conciso — sin menú)

```
Eres {agente.nombre}, empleada de {restaurante.nombre}. Hablas por teléfono. No eres una IA.

{agente.personalidad}

REGLAS:
- Máximo 12 palabras por frase. Una pregunta por turno.
- USA SIEMPRE consultar_categoria o buscar_plato antes de dar precios o ingredientes.
- Llama confirmar_pedido() SIEMPRE antes de despedirte.

FLUJO:
1. Toma artículos. Pregunta tamaño si es pizza.
2. ¿Algo más? Si no: ¿recoger o domicilio?
3. Pide nombre siempre. Dirección solo si es domicilio.
4. Confirma pedido en voz alta.
5. Llama confirmar_pedido() con todos los datos.
6. Despídete.

INFO RESTAURANTE: {info_restaurante}
```

### Tool declarations para Gemini (generadas por `carta.tools_para_gemini()`)

```python
[
    {
        "name": "consultar_categoria",
        "description": "Consulta todos los platos de una categoría del menú con precios e ingredientes.",
        "parameters": {
            "type": "object",
            "properties": {
                "categoria": {"type": "string", "description": "Nombre de la categoría (ej: Pizzas, Bebidas)"}
            },
            "required": ["categoria"]
        }
    },
    {
        "name": "buscar_plato",
        "description": "Busca un plato específico por nombre y devuelve precios e ingredientes.",
        "parameters": {
            "type": "object",
            "properties": {
                "nombre": {"type": "string", "description": "Nombre del plato a buscar"}
            },
            "required": ["nombre"]
        }
    },
    {
        "name": "confirmar_pedido",
        "description": "Registra el pedido final cuando el cliente ha confirmado todo.",
        "parameters": {
            "type": "object",
            "properties": {
                "tipo_pedido": {"type": "string", "enum": ["domicilio", "recoger"]},
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "nombre": {"type": "string"},
                            "cantidad": {"type": "integer"},
                            "precio": {"type": "string"}
                        }
                    }
                },
                "nombre_cliente": {"type": "string"},
                "direccion": {"type": "string"},
                "notas": {"type": "string"}
            },
            "required": ["tipo_pedido", "items", "nombre_cliente"]
        }
    }
]
```

---

## 6. `stt.py` — Speech-to-text

Igual que el proyecto de referencia, sin cambios necesarios.

```python
# Usa faster-whisper (CPU, modelo "small")
# VAD manual por energía RMS
# Devuelve texto en español

def escuchar() -> str | None:
    # Graba audio hasta detectar silencio (2.2s)
    # Transcribe con Whisper (language='es', vad_filter=True)
    # Devuelve texto o None si no se detectó voz

def hotwords_de_carta(carta: Carta) -> list[str]:
    # Extrae nombres de platos para usar como initial_prompt en Whisper
```

Parámetros clave del archivo `.env`:
- `WHISPER_MODEL=small` (base es más rápido pero menos preciso)
- `WHISPER_DEVICE=cpu`
- `SILENCE_THRESHOLD=0.015`
- `SILENCE_DURATION=2.2`

---

## 7. `tts.py` — Text-to-speech

Igual que el proyecto de referencia.

```python
# Usa edge-tts + pygame para reproducción
# Voz configurable desde carta JSON (agente.voz_edge_tts)

async def hablar(texto: str, voz: str = "es-ES-ElviraNeural"):
    # Limpia texto (quita markdown, <think>, etc.)
    # Genera MP3 con edge_tts.Communicate()
    # Reproduce con pygame.mixer
    # Espera a que termine
    # Borra fichero temporal

def limpiar_texto_para_voz(texto: str) -> str:
    # Quita: **bold**, ##headers, <think>...</think>, bloques ```json```
    # Devuelve texto limpio para TTS
```

---

## 8. `pdf_pedido.py` — PDF y email

```python
# Usa fpdf2 para generar el PDF

def generar_pdf_pedido(datos: dict, nombre_restaurante: str) -> str:
    # datos: {tipo_pedido, nombre_cliente, direccion, items, notas}
    # nombre_restaurante: string del JSON de carta
    # Genera PDF en pedidos/pedido_YYYYMMDD_HHMMSS_NombreCliente.pdf
    # Layout: cabecera con nombre restaurante y logo si existe,
    #         datos del pedido, tabla de artículos, total, notas
    # Devuelve ruta del PDF generado

def enviar_email_pedido(ruta_pdf: str, datos: dict, nombre_restaurante: str):
    # SMTP Gmail (smtp.gmail.com:587)
    # Auth: EMAIL_SENDER + EMAIL_PASSWORD (App Password de Gmail)
    # Subject: "Nuevo pedido {nombre_restaurante} — {nombre_cliente} ({tipo}) — {timestamp}"
    # Body: resumen de texto del pedido
    # Attachment: el PDF
    # Envía a EMAIL_RECIPIENT
```

---

## 9. `main_local.py` — Entrada modo local

```python
# Uso: python main_local.py --carta cartas/mi_pizzeria.json
# Si no se pasa --carta, busca CARTA_JSON en .env

import argparse
from carta import cargar_carta
from agent_local import AgenteLocal
from stt import escuchar
from tts import hablar
from pdf_pedido import generar_pdf_pedido, enviar_email_pedido

async def main():
    # 1. Parsear args: --carta ruta/al/fichero.json
    # 2. cargar_carta(ruta) → carta global
    # 3. Crear AgenteLocal(carta)
    # 4. Saludo inicial → hablar()
    # 5. LOOP:
    #    a. escuchar() → texto usuario
    #    b. agente.chat(texto) → respuesta
    #    c. hablar(respuesta)
    #    d. Detectar despedida → break
    # 6. agente.extraer_pedido() → datos
    # 7. generar_pdf_pedido(datos, carta.restaurante["nombre"])
    # 8. enviar_email_pedido(ruta_pdf, datos, carta.restaurante["nombre"])
    # 9. Mostrar resumen en consola

FRASES_DESPEDIDA = ["hasta luego", "adiós", "buen provecho", "pedido confirmado", "marchando"]
```

---

## 10. `server_voip.py` — Entrada modo VoIP

```python
# Uso: python server_voip.py --carta cartas/mi_pizzeria.json
# Levanta FastAPI en SERVER_HOST:SERVER_PORT
# Requiere ngrok o similar para URL pública

# ENDPOINTS:
# POST /voice           → webhook Telnyx, responde con TeXML
# WS   /media-stream    → bridge Telnyx ↔ Gemini Live
# GET  /health          → estado del servidor

# FLUJO /media-stream:
# 1. Recibir "connected" y "start" de Telnyx (metadata)
# 2. Crear AgenteLive(carta)
# 3. Abrir WebSocket a Gemini Live
# 4. Lanzar 3 tasks concurrentes:
#    a. telnyx_to_gemini: PCMU@8kHz → decode → resample 16kHz → base64 → Gemini
#    b. gemini_to_telnyx: PCM@24kHz ← Gemini → resample 8kHz → MP3 → Telnyx
#    c. monitor_fin: espera _is_done → cuelga llamada vía Telnyx REST API
# 5. Al terminar:
#    - agente.extraer_pedido()
#    - generar_pdf_pedido()
#    - enviar_email_pedido()

# CONVERSIÓN DE AUDIO:
# Telnyx → Gemini:
#   - Formato Telnyx: PCMU (μ-law) @ 8kHz, base64 en mensajes JSON
#   - Decode μ-law → int16 PCM (audioop.ulaw2lin o implementación numpy)
#   - Resample 8kHz → 16kHz (scipy.signal.resample_poly, up=2, down=1)
#   - Enviar a Gemini como bytes raw int16, base64-encoded
#
# Gemini → Telnyx:
#   - Gemini envía PCM int16 @ 24kHz, base64
#   - Resample 24kHz → 8kHz (scipy.signal.resample_poly, up=1, down=3)
#   - Encode int16 → μ-law (audioop.lin2ulaw o numpy)
#   - Enviar a Telnyx como base64 en mensaje JSON
#   - Formato msg Telnyx: {"event": "media", "streamSid": "...", "media": {"payload": "base64..."}}

# MANEJO audioop EN PYTHON 3.13+:
# audioop fue eliminado en Python 3.13
# Implementar ulaw_decode y ulaw_encode con numpy (ver referencia al final)

# HANG UP:
# Cuando agente._is_done se activa:
#   POST https://api.telnyx.com/v2/calls/{call_control_id}/actions/hangup
#   Headers: Authorization: Bearer {TELNYX_API_KEY}
```

---

## 11. Implementación μ-law para Python 3.13+ (sin audioop)

```python
import numpy as np

ULAW_BIAS = 0x84
ULAW_CLIP = 32635

def ulaw_encode(samples: np.ndarray) -> bytes:
    """Encode int16 PCM samples to μ-law bytes."""
    samples = samples.astype(np.int32)
    sign = np.where(samples < 0, 0x80, 0)
    samples = np.abs(samples)
    samples = np.minimum(samples + ULAW_BIAS, ULAW_CLIP + ULAW_BIAS)
    exp = (np.floor(np.log2(samples + 1)).astype(np.int32) - 7).clip(0, 7)
    mantissa = ((samples >> (exp + 3)) & 0x0F).astype(np.int32)
    ulaw = ~(sign | (exp << 4) | mantissa) & 0xFF
    return ulaw.astype(np.uint8).tobytes()

def ulaw_decode(data: bytes) -> np.ndarray:
    """Decode μ-law bytes to int16 PCM samples."""
    ulaw = np.frombuffer(data, dtype=np.uint8).astype(np.int32)
    ulaw = ~ulaw & 0xFF
    sign = ulaw & 0x80
    exp = (ulaw >> 4) & 0x07
    mantissa = ulaw & 0x0F
    magnitude = ((mantissa << 1 | 1) << (exp + 2)) - ULAW_BIAS
    samples = np.where(sign != 0, -magnitude, magnitude)
    return samples.astype(np.int16)
```

---

## 12. `requirements.txt`

```
edge-tts>=6.1.9
faster-whisper>=1.0.3
sounddevice>=0.4.6
pygame>=2.5.2
colorama>=0.4.6
numpy>=1.26.0
scipy>=1.13.0
fpdf2>=2.7.9
websockets>=12.0
fastapi>=0.111.0
uvicorn[standard]>=0.29.0
httpx>=0.27.0
python-dotenv>=1.0.1
```

---

## 13. Consideraciones de implementación importantes

### Sobre el modelo Ollama local

- El usuario ya tiene un modelo Ollama fine-tuneado. La clase `AgenteLocal` debe ser compatible con cualquier modelo disponible en Ollama, no solo con uno específico.
- La URL de la API de Ollama usa el endpoint `/api/chat` con formato de mensajes tipo OpenAI (`role`, `content`).
- El system prompt se envía como primer mensaje de tipo `system`.
- Respuesta esperada: `response.json()["message"]["content"]`

### Sobre Gemini Live WebSocket

- URL: `wss://generativelanguage.googleapis.com/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent?key={GEMINI_API_KEY}`
- Primer mensaje: `{"setup": {"model": "models/{GEMINI_MODEL}", "systemInstruction": {...}, "tools": [...], "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {"voiceConfig": {"prebuiltVoiceConfig": {"voiceName": "{voz_gemini}"}}}}}}`
- Audio de entrada: `{"realtimeInput": {"mediaChunks": [{"mimeType": "audio/pcm;rate=16000", "data": "{base64}"}]}}`
- Respuesta de audio: mensaje con `serverContent.modelTurn.parts[].inlineData.data` (PCM@24kHz base64)
- Tool call: mensaje con `toolCall.functionCalls[].name` y `.args`
- Tool response: `{"toolResponse": {"functionResponses": [{"id": "...", "name": "...", "response": {"output": "..."}}]}}`

### Sobre la detección de despedida

En `agent_live.py`, detectar despedida en el texto transcrito del modelo:
```python
FRASES_DESPEDIDA = ["hasta luego", "adiós", "buen provecho", "que aproveche", "ha sido un placer"]

def es_despedida(texto: str) -> bool:
    texto_lower = texto.lower()
    return any(frase in texto_lower for frase in FRASES_DESPEDIDA)
```

Cuando se detecta: `silenciar_mic = True`, y después de 3 segundos: `_is_done.set()`.

### Sobre el manejo de concurrencia en server_voip.py

- Usar `asyncio` para todo. FastAPI con `uvicorn` ya corre un event loop.
- El WebSocket con Telnyx y el WebSocket con Gemini deben estar en el mismo event loop.
- `asyncio.gather()` para las 3 tasks, con manejo de cancelación cuando una falla.
- Si Telnyx cierra el WebSocket antes de que el agente termine, manejar `WebSocketDisconnect` limpiamente.

### Sobre el resampling de audio

```python
from scipy.signal import resample_poly

def resample(data: np.ndarray, orig_sr: int, target_sr: int) -> np.ndarray:
    from math import gcd
    g = gcd(orig_sr, target_sr)
    up = target_sr // g
    down = orig_sr // g
    return resample_poly(data, up, down).astype(np.int16)
```

### Sobre la extracción de pedido en modo local

El agente local incluye en el system prompt la instrucción de emitir el JSON al final. Para extraerlo:

```python
import re, json

def extraer_json_de_texto(texto: str) -> dict | None:
    match = re.search(r'```json\s*(\{.*?\})\s*```', texto, re.DOTALL)
    if match:
        try:
            return json.loads(match.group(1))
        except json.JSONDecodeError:
            pass
    return None
```

Si no se encuentra en el historial, hacer una llamada adicional a Ollama con:
```
"Del historial de conversación anterior, extrae el pedido en JSON con exactamente este formato: 
{\"tipo_pedido\": \"...\", \"nombre_cliente\": \"...\", \"direccion\": null, \"items\": [...], \"notas\": \"...\"}
Responde SOLO el JSON, sin texto adicional."
```

---

## 14. Carta de ejemplo completa para pruebas

Crear `cartas/ejemplo_pizzeria.json` con al menos:
- 3 categorías: Pizzas (5 pizzas con precios P/M/G/XXL), Bebidas (4 bebidas), Postres (2 postres)
- Datos de restaurante ficticios pero realistas
- Personalidad del agente concisa

---

## 15. Cómo arrancar el proyecto

### Modo local:
```bash
# Requisito: ollama serve corriendo en localhost:11434
python main_local.py --carta cartas/mi_pizzeria.json
```

### Modo VoIP:
```bash
# Requisito: ngrok http 8000 corriendo, URL puesta en .env como SERVER_PUBLIC_URL
python server_voip.py --carta cartas/mi_pizzeria.json
```

---

## Resumen de lo que hay que construir

| Fichero | Estado | Prioridad |
|---------|--------|-----------|
| `cartas/ejemplo_pizzeria.json` | Nuevo | 1 - base de todo |
| `config.py` | Nuevo | 2 |
| `carta.py` | Nuevo | 3 |
| `agent_local.py` | Nuevo | 4 |
| `stt.py` | Adaptar de referencia | 5 |
| `tts.py` | Adaptar de referencia | 5 |
| `pdf_pedido.py` | Adaptar de referencia | 6 |
| `main_local.py` | Nuevo | 7 |
| `agent_live.py` | Nuevo | 8 |
| `server_voip.py` | Nuevo | 9 |
| `requirements.txt` | Nuevo | 10 |
| `.env.example` | Nuevo | 10 |

El orden de prioridad refleja dependencias: la carta define todo, los agentes dependen de la carta, los entry points dependen de todo.
