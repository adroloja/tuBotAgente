import asyncio
import base64
import json
import re
import websockets
import httpx
from carta import Carta
import config

FRASES_DESPEDIDA = [
    "hasta luego",
    "adiós",
    "buen provecho",
    "que aproveche",
    "ha sido un placer",
]

_GEMINI_WS_URL = (
    "wss://generativelanguage.googleapis.com/ws/"
    "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
    "?key={api_key}"
)


def _es_despedida(texto: str) -> bool:
    t = texto.lower()
    return any(f in t for f in FRASES_DESPEDIDA)


class AgenteLive:
    def __init__(self, carta: Carta):
        self._carta = carta
        self._system_prompt = self._construir_system_prompt()

        self.audio_in_queue: asyncio.Queue = asyncio.Queue()
        self.audio_out_queue: asyncio.Queue = asyncio.Queue()
        self.historial_texto: list[str] = []
        self.pedido_confirmado: dict | None = None
        self._is_done: asyncio.Event = asyncio.Event()
        self.silenciar_mic: bool = False

    def _construir_system_prompt(self) -> str:
        c = self._carta
        return (
            f"Eres {c.agente['nombre']}, el asistente virtual de {c.restaurante['nombre']}. "
            f"Hablas por teléfono. En tu primer saludo di siempre que eres un asistente virtual.\n\n"
            f"{c.agente['personalidad']}\n\n"
            f"REGLAS:\n"
            f"- Máximo 12 palabras por frase. Una pregunta por turno.\n"
            f"- Usa listar_categorias() si el cliente pregunta qué hay.\n"
            f"- USA SIEMPRE consultar_categoria() o buscar_plato() antes de dar precios o ingredientes.\n"
            f"- Usa calcular_total() ANTES de confirmar para dar el precio exacto.\n"
            f"- Llama confirmar_pedido() SIEMPRE antes de despedirte.\n\n"
            f"FLUJO:\n"
            f"1. Toma artículos. Pregunta tamaño si es pizza.\n"
            f"2. ¿Algo más? Si no: ¿recoger o domicilio?\n"
            f"3. Pide nombre siempre. Dirección solo si es domicilio.\n"
            f"4. Llama calcular_total() y di el total al cliente.\n"
            f"5. Cuando confirme, llama confirmar_pedido() con todos los datos.\n"
            f"6. Despídete.\n\n"
            f"INFO RESTAURANTE:\n{c.info_restaurante()}"
        )

    async def run_session(self):
        url = _GEMINI_WS_URL.format(api_key=config.GEMINI_API_KEY)

        async with websockets.connect(url, ping_interval=20, ping_timeout=60) as ws:
            setup = {
                "setup": {
                    "model": f"models/{config.GEMINI_MODEL}",
                    "systemInstruction": {
                        "parts": [{"text": self._system_prompt}]
                    },
                    "tools": [
                        {"functionDeclarations": self._carta.tools_para_gemini()}
                    ],
                    "generationConfig": {
                        "responseModalities": ["AUDIO"],
                        "speechConfig": {
                            "voiceConfig": {
                                "prebuiltVoiceConfig": {
                                    "voiceName": self._carta.agente.get("voz_gemini", "Aoede")
                                }
                            }
                        },
                    },
                }
            }
            await ws.send(json.dumps(setup))

            # Esperar confirmación de setup
            await ws.recv()

            await asyncio.gather(
                self._send_loop(ws),
                self._receive_loop(ws),
            )

    async def _send_loop(self, ws):
        while not self._is_done.is_set():
            try:
                chunk: bytes = await asyncio.wait_for(self.audio_in_queue.get(), timeout=0.5)
            except asyncio.TimeoutError:
                continue

            if self.silenciar_mic:
                continue

            datos_b64 = base64.b64encode(chunk).decode()
            msg = {
                "realtimeInput": {
                    "mediaChunks": [
                        {"mimeType": "audio/pcm;rate=16000", "data": datos_b64}
                    ]
                }
            }
            await ws.send(json.dumps(msg))

    async def _receive_loop(self, ws):
        despedida_detectada = False

        async for raw in ws:
            try:
                msg = json.loads(raw)
            except json.JSONDecodeError:
                continue

            # Transcripción de entrada
            entrada = (
                msg.get("serverContent", {})
                .get("inputTranscript", {})
                .get("text", "")
            )
            if entrada:
                self.historial_texto.append(f"CLIENTE: {entrada}")

            # Partes del modelo (texto + audio)
            partes = (
                msg.get("serverContent", {})
                .get("modelTurn", {})
                .get("parts", [])
            )
            for parte in partes:
                if "text" in parte:
                    texto = parte["text"]
                    self.historial_texto.append(f"AGENTE: {texto}")
                    if not despedida_detectada and _es_despedida(texto):
                        despedida_detectada = True
                        self.silenciar_mic = True
                        asyncio.get_event_loop().call_later(3, self._is_done.set)

                if "inlineData" in parte:
                    data_b64 = parte["inlineData"].get("data", "")
                    if data_b64:
                        pcm_bytes = base64.b64decode(data_b64)
                        await self.audio_out_queue.put(pcm_bytes)

            # Tool calls
            tool_calls = msg.get("toolCall", {}).get("functionCalls", [])
            for tc in tool_calls:
                nombre = tc.get("name", "")
                args = tc.get("args", {})
                tc_id = tc.get("id", "")

                if nombre == "confirmar_pedido":
                    self.pedido_confirmado = args
                    resultado = "Pedido registrado correctamente."
                else:
                    resultado = self._carta.ejecutar_tool(nombre, args)

                await self._enviar_tool_response(ws, tc_id, nombre, resultado)

            if self._is_done.is_set():
                break

    async def _enviar_tool_response(self, ws, tool_call_id: str, nombre: str, resultado: str):
        msg = {
            "toolResponse": {
                "functionResponses": [
                    {
                        "id": tool_call_id,
                        "name": nombre,
                        "response": {"output": resultado},
                    }
                ]
            }
        }
        await ws.send(json.dumps(msg))

    def extraer_pedido(self) -> dict | None:
        if self.pedido_confirmado:
            return self.pedido_confirmado

        if not self.historial_texto:
            return None

        historial = "\n".join(self.historial_texto)
        prompt = (
            f"Del historial extrae el pedido en JSON con este formato exacto:\n"
            '{"tipo_pedido": "domicilio|recoger", "nombre_cliente": "...", '
            '"direccion": null, "items": [{"nombre": "...", "cantidad": 1, "precio": "..."}], "notas": ""}\n'
            f"Historial:\n{historial}\n"
            f"Responde SOLO el JSON."
        )

        try:
            resp = httpx.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{config.GEMINI_MODEL}:generateContent?key={config.GEMINI_API_KEY}",
                json={
                    "contents": [{"parts": [{"text": prompt}], "role": "user"}],
                    "generationConfig": {"temperature": 0.0},
                },
                timeout=30,
            )
            texto = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
            match = re.search(r"\{.*\}", texto, re.DOTALL)
            if match:
                return json.loads(match.group())
        except Exception:
            pass

        return None
