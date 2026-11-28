"""Cliente LLM (llm.py) contra servidores simulados: SSE de OpenAI/IONOS y NDJSON de Ollama."""
import json
import threading

import httpx
import pytest

import config
import agent_local
import llm


def _sse(*eventos) -> bytes:
    return ("".join(f"data: {json.dumps(e) if e != '[DONE]' else e}\n\n" for e in eventos)).encode()


def _usar(monkeypatch, cuerpo: bytes, capturar: list | None = None, status: int = 200):
    def manejador(req: httpx.Request) -> httpx.Response:
        if capturar is not None:
            capturar.append(req)
        return httpx.Response(status, content=cuerpo)

    monkeypatch.setattr(llm, "_cliente", httpx.Client(transport=httpx.MockTransport(manejador)))


@pytest.fixture
def openai(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(config, "LLM_URL", "https://api.test/v1/chat/completions")
    monkeypatch.setattr(config, "LLM_API_KEY", "secreto")
    monkeypatch.setattr(config, "LLM_MODEL", "qwen-test")
    monkeypatch.setattr(config, "LLM_EXTRA_BODY", {"chat_template_kwargs": {"enable_thinking": False}})


def test_openai_texto_con_uso_y_metricas(monkeypatch, openai):
    peticiones = []
    _usar(monkeypatch, _sse(
        {"choices": [{"delta": {"role": "assistant", "content": ""}}]},
        {"choices": [{"delta": {"reasoning_content": "pensando..."}}]},
        {"choices": [{"delta": {"content": "Hola, "}}]},
        {"choices": [{"delta": {"content": "buenas."}}]},
        {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 7}},
        "[DONE]",
    ), peticiones)
    ronda = llm.Ronda()
    texto = list(llm.stream_chat([{"role": "user", "content": "hola"}], None, None, ronda))

    assert texto == ["Hola, ", "buenas."]          # el razonamiento no se habla
    assert ronda.contenido == "Hola, buenas."
    assert ronda.metricas["tokens_prompt"] == 120 and ronda.metricas["tokens_salida"] == 7
    assert ronda.metricas["ttft_s"] is not None and ronda.metricas["cabeceras_s"] is not None
    cuerpo = json.loads(peticiones[0].content)
    assert cuerpo["model"] == "qwen-test" and cuerpo["stream"] is True
    assert cuerpo["chat_template_kwargs"] == {"enable_thinking": False}   # LLM_EXTRA_BODY llega al servidor
    assert peticiones[0].headers["authorization"] == "Bearer secreto"


def test_openai_tool_call_en_fragmentos(monkeypatch, openai):
    _usar(monkeypatch, _sse(
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_abc", "function": {"name": "agregar_al_pedido", "arguments": ""}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "{\"nombre\": \"Barb"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"arguments": "acoa\", \"cantidad\": 2}"}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 1, "id": "call_def", "function": {"name": "ver_pedido", "arguments": "{}"}}]}}]},
        "[DONE]",
    ))
    ronda = llm.chat_once([{"role": "user", "content": "dos barbacoas"}])

    assert [tc["function"]["name"] for tc in ronda.tool_calls] == ["agregar_al_pedido", "ver_pedido"]
    assert ronda.tool_calls[0]["function"]["arguments"] == {"nombre": "Barbacoa", "cantidad": 2}
    assert ronda.tool_calls[0]["id"] == "call_abc"
    assert ronda.metricas["ttft_s"] is not None   # una herramienta también cuenta como primer token útil


def test_historial_ollama_se_traduce_a_openai():
    historial = [
        {"role": "system", "content": "s"},
        {"role": "user", "content": "dos barbacoas"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"function": {"name": "agregar_al_pedido", "arguments": {"nombre": "Barbacoa"}}},
            {"function": {"name": "ver_pedido", "arguments": {}}},
        ]},
        {"role": "tool", "tool_name": "agregar_al_pedido", "content": "Añadido"},
        {"role": "tool", "tool_name": "ver_pedido", "content": "Pedido actual"},
    ]
    msgs = llm._a_openai(historial)
    llamadas = msgs[2]["tool_calls"]
    assert llamadas[0]["function"]["arguments"] == json.dumps({"nombre": "Barbacoa"})   # texto JSON, no dict
    assert msgs[3]["tool_call_id"] == llamadas[0]["id"] and msgs[4]["tool_call_id"] == llamadas[1]["id"]
    assert msgs[2]["content"] is None and "tool_name" not in msgs[3]


def test_openai_error_http_lanza(monkeypatch, openai):
    _usar(monkeypatch, b'{"error": "modelo no existe"}', status=404)
    with pytest.raises(RuntimeError, match="404"):
        llm.chat_once([{"role": "user", "content": "hola"}])


def test_openai_cancelar_corta(monkeypatch, openai):
    _usar(monkeypatch, _sse(*({"choices": [{"delta": {"content": f"p{i} "}}]} for i in range(50)), "[DONE]"))
    cancelar, ronda = threading.Event(), llm.Ronda()
    recibido = []
    for t in llm.stream_chat([{"role": "user", "content": "x"}], None, cancelar, ronda):
        recibido.append(t)
        if len(recibido) == 3:
            cancelar.set()
    assert ronda.cancelada and len(recibido) == 3


def test_ollama_stream_y_metricas(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "ollama")
    lineas = [
        {"message": {"role": "assistant", "content": "Claro, "}},
        {"message": {"role": "assistant", "content": "ahora."}},
        {"message": {"role": "assistant", "content": "", "tool_calls": [{"function": {"name": "ver_pedido", "arguments": {}}}]}},
        {"done": True, "prompt_eval_count": 90, "eval_count": 12, "load_duration": 2_000_000_000, "prompt_eval_duration": 500_000_000},
    ]
    _usar(monkeypatch, ("\n".join(json.dumps(l) for l in lineas) + "\n").encode())
    ronda = llm.Ronda()
    assert "".join(llm.stream_chat([{"role": "user", "content": "x"}], None, None, ronda)) == "Claro, ahora."
    assert ronda.tool_calls[0]["function"]["name"] == "ver_pedido"
    assert ronda.metricas["tokens_prompt"] == 90 and ronda.metricas["tokens_salida"] == 12
    assert ronda.metricas["carga_modelo_s"] == 2.0 and ronda.metricas["prompt_eval_s"] == 0.5


def test_validar_openai_exige_clave(monkeypatch):
    monkeypatch.setattr(config, "LLM_PROVIDER", "openai")
    monkeypatch.setattr(config, "LLM_API_KEY", "")
    monkeypatch.setattr(config, "LLM_MODEL", "x")
    with pytest.raises(ValueError, match="LLM_API_KEY"):
        config.validar_modo_local()


def test_agente_ronda_con_herramienta_y_metricas(agente, monkeypatch, openai):
    """El modelo llama a una herramienta y luego contesta: el historial vuelve en formato OpenAI y se suman las métricas."""
    plato = next(iter(agente._carta._indice.values()))["nombre"]
    peticiones = []
    respuestas = [
        _sse({"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {
            "name": "buscar_plato", "arguments": json.dumps({"nombre": plato})}}]}}]},
             {"choices": [], "usage": {"prompt_tokens": 500, "completion_tokens": 10}}, "[DONE]"),
        _sse({"choices": [{"delta": {"content": "Esa pizza está muy rica. ¿Algo más?"}}]},
             {"choices": [], "usage": {"prompt_tokens": 560, "completion_tokens": 9}}, "[DONE]"),
    ]

    def manejador(req):
        peticiones.append(json.loads(req.content))
        return httpx.Response(200, content=respuestas[len(peticiones) - 1])

    monkeypatch.setattr(llm, "_cliente", httpx.Client(transport=httpx.MockTransport(manejador)))

    frases = list(agente.chat_stream("¿qué lleva?"))

    # Primero la muletilla (en cuanto el modelo pide la herramienta), luego la respuesta
    assert frases[0] in agent_local._MULETILLAS_CONSULTA
    assert frases[1:] == ["Esa pizza está muy rica.", "¿Algo más?"]
    assert agente.historial[-1]["content"] == "Esa pizza está muy rica. ¿Algo más?"  # la muletilla no va al historial
    segunda = peticiones[1]["messages"]
    assert segunda[-2]["tool_calls"][0]["id"] == "c1" and segunda[-1] == {
        "role": "tool", "tool_call_id": "c1", "content": segunda[-1]["content"]}
    m = agente.metricas_turno
    assert m["llm_rondas"] == 2 and m["llm_tokens_prompt"] == 1060 and m["llm_tokens_salida"] == 19
    assert m["llm_ttft_s"] is not None and m["tools_s"] >= 0


def test_datos_de_apoyo_van_al_final_del_mensaje_y_no_al_system(agente, monkeypatch, openai):
    """El system prompt no cambia de un turno a otro (el servidor reutiliza lo ya evaluado) y el historial queda limpio."""
    plato = next(iter(agente._carta._indice.values()))["nombre"]
    peticiones = []

    def manejador(req):
        peticiones.append(json.loads(req.content))
        return httpx.Response(200, content=_sse({"choices": [{"delta": {"content": "Claro que sí, ahora mismo. ¿Algo más?"}}]},
                                                 "[DONE]"))

    monkeypatch.setattr(llm, "_cliente", httpx.Client(transport=httpx.MockTransport(manejador)))
    dicho = f"¿Qué lleva la {plato}?"
    list(agente.chat_stream(dicho))
    list(agente.chat_stream("Vale, gracias."))

    primera, segunda = peticiones[0]["messages"], peticiones[1]["messages"]
    assert primera[0]["content"] == segunda[0]["content"] == agente._system_prompt
    assert primera[-1]["role"] == "user" and primera[-1]["content"].startswith(dicho)
    assert "INFORMACIÓN TÉCNICA DE APOYO" in primera[-1]["content"] and f"[buscar_plato('{plato}')]" in primera[-1]["content"]
    assert agente.historial[0] == {"role": "user", "content": dicho}          # el historial guarda solo lo que dijo el cliente
    assert segunda[1] == {"role": "user", "content": dicho}                   # y así se reenvía en el turno siguiente


# ── Reintento en la nube y respaldo local (la API a veces deja la petición en cola 10-30 s) ──

def _servidor_lento(monkeypatch, retrasos: dict, cuerpos: dict, vistos: list):
    """Responde según la URL y el n.º de petición: retrasos[(host, n)] segundos antes de devolver cabeceras."""
    import time as _t
    cuenta: dict = {}
    cerrojo = threading.Lock()

    def manejador(req: httpx.Request) -> httpx.Response:
        host = req.url.host
        with cerrojo:
            cuenta[host] = cuenta.get(host, 0) + 1
            n = cuenta[host]
        vistos.append((host, n))
        _t.sleep(retrasos.get((host, n), 0))
        st, cuerpo = cuerpos[host] if isinstance(cuerpos[host], tuple) else (200, cuerpos[host])
        return httpx.Response(st, content=cuerpo)

    monkeypatch.setattr(llm, "_cliente", httpx.Client(transport=httpx.MockTransport(manejador)))


_SSE_OK = _sse({"choices": [{"delta": {"content": "Desde la nube."}}]}, "[DONE]")
_NDJSON_OK = (json.dumps({"message": {"role": "assistant", "content": "Desde el local."}}) + "\n"
              + json.dumps({"done": True, "prompt_eval_count": 5, "eval_count": 3}) + "\n").encode()


@pytest.fixture
def rapido(monkeypatch, openai):
    monkeypatch.setattr(config, "LLM_REINTENTO_S", 0.2)
    monkeypatch.setattr(config, "LLM_RESPALDO_S", 0.2)
    monkeypatch.setattr(config, "LLM_RESPALDO_LOCAL", False)
    monkeypatch.setattr(config, "OLLAMA_LAN_URL", "lan.test")
    monkeypatch.setattr(llm, "_respaldo_calentado", 1e18)   # sin calentar en segundo plano durante el test


def test_reintento_gana_si_la_primera_se_atasca(monkeypatch, rapido):
    vistos = []
    _servidor_lento(monkeypatch, {("api.test", 1): 3}, {"api.test": _SSE_OK}, vistos)
    ronda = llm.Ronda()
    texto = "".join(llm.stream_chat([{"role": "user", "content": "x"}], None, None, ronda))
    assert texto == "Desde la nube."
    assert ronda.metricas["origen"] == "nube-reintento" and ronda.metricas["intentos"] == 2
    assert ronda.metricas["cabeceras_s"] < 1.5


def test_sin_atasco_no_hay_reintento(monkeypatch, rapido):
    vistos = []
    _servidor_lento(monkeypatch, {}, {"api.test": _SSE_OK}, vistos)
    ronda = llm.chat_once([{"role": "user", "content": "x"}])
    assert ronda.metricas["origen"] == "nube" and ronda.metricas["intentos"] == 1 and len(vistos) == 1


def test_respaldo_local_desactivado_por_defecto(monkeypatch, rapido):
    vistos = []
    _servidor_lento(monkeypatch, {("api.test", 1): 0.8, ("api.test", 2): 0.8},
                    {"api.test": _SSE_OK, "lan.test": _NDJSON_OK}, vistos)
    ronda = llm.chat_once([{"role": "user", "content": "x"}])
    assert ronda.contenido == "Desde la nube." and all(h == "api.test" for h, _ in vistos)


def test_respaldo_local_si_la_nube_no_contesta(monkeypatch, rapido):
    monkeypatch.setattr(config, "LLM_RESPALDO_LOCAL", True)
    vistos = []
    _servidor_lento(monkeypatch, {("api.test", 1): 3, ("api.test", 2): 3},
                    {"api.test": _SSE_OK, "lan.test": _NDJSON_OK}, vistos)
    ronda = llm.Ronda()
    latidos = 0
    for t in llm.stream_chat([{"role": "user", "content": "x"}], None, None, ronda):
        latidos += t == ""
    assert ronda.contenido == "Desde el local."
    assert ronda.metricas["origen"] == "local" and ronda.metricas["intentos"] == 3
    assert latidos >= 1                  # mientras esperaba emitió latidos ""


def test_error_lanza_el_siguiente_sin_esperar(monkeypatch, rapido):
    monkeypatch.setattr(config, "LLM_REINTENTO_S", 5.0)
    vistos = []
    cuerpos = {"api.test": (503, b"ocupado")}
    _servidor_lento(monkeypatch, {}, cuerpos, vistos)
    with pytest.raises(RuntimeError, match="503"):   # los dos intentos fallan → error, sin esperar 5 s
        llm.chat_once([{"role": "user", "content": "x"}])
    assert len(vistos) == 2


def test_cancelar_mientras_espera(monkeypatch, rapido):
    vistos = []
    _servidor_lento(monkeypatch, {("api.test", 1): 3, ("api.test", 2): 3}, {"api.test": _SSE_OK}, vistos)
    cancelar, ronda = threading.Event(), llm.Ronda()
    for _ in llm.stream_chat([{"role": "user", "content": "x"}], None, cancelar, ronda):
        cancelar.set()
    assert ronda.cancelada and ronda.contenido == ""


def test_agente_avisa_si_la_espera_se_alarga(monkeypatch, agente):
    import time as _t

    def lento(mensajes, tools=None, cancelar=None, ronda=None, *a, **k):
        for _ in range(8):            # 8 latidos de 0,1 s sin texto
            _t.sleep(0.1)
            yield ""
        ronda.contenido = "¿Qué tamaño la quiere?"
        yield "¿Qué tamaño la quiere?"

    monkeypatch.setattr(llm, "stream_chat", lento)
    monkeypatch.setattr(config, "LLM_AVISO_ESPERA_S", 0.35)
    frases = list(agente.chat_stream("hola, buenas"))
    avisos = [f for f in frases if f in agent_local._MULETILLAS_ESPERA]
    assert len(avisos) == 2 and frases[-1] == "¿Qué tamaño la quiere?"   # máx. 2 por turno
    assert all(a in agent_local.frases_fijas() for a in avisos)          # se pre-sintetizan
