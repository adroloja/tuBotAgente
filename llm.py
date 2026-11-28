"""
Cliente de LLM con dos proveedores y métricas de tiempo por ronda:
  - "ollama": /api/chat de Ollama (modelo local).
  - "openai": cualquier API compatible con OpenAI /v1/chat/completions (IONOS AI Model Hub, vLLM, OpenRouter...).

El historial del agente se guarda siempre en formato Ollama; este módulo lo traduce al formato del proveedor.

Uso:  ronda = Ronda();  for texto in stream_chat(mensajes, tools, cancelar, ronda): ...
      al terminar, ronda.tool_calls y ronda.metricas están rellenos.
      En cuanto el modelo empieza a pedir una herramienta se rellena ronda.herramienta y se emite un "" vacío,
      para que quien consume el stream pueda reaccionar (p. ej. decir una muletilla) sin esperar al final.
      Mientras el servidor no contesta también se emite "" cada 0,25 s (latido), para poder avisar de una espera larga.
      API en la nube: si no contesta en LLM_REINTENTO_S se repite la petición; con --llm-respaldo (LLM_RESPALDO_LOCAL)
      se prueba además el Ollama de la red (OLLAMA_LAN_URL). Gana la primera que contesta.
Listar los modelos del proveedor:  python llm.py --listar
"""
import json
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field

import httpx

import config

_cliente: httpx.Client | None = None
_lock = threading.Lock()


def _http() -> httpx.Client:
    """Un solo cliente para toda la app: reutiliza la conexión TLS (con una API remota ahorra 50-150 ms por petición)."""
    global _cliente
    with _lock:
        if _cliente is None:
            _cliente = httpx.Client(
                timeout=httpx.Timeout(config.LLM_TIMEOUT, connect=10),
                limits=httpx.Limits(max_keepalive_connections=4, keepalive_expiry=120),
            )
        return _cliente


@dataclass
class Ronda:
    """Resultado de una llamada al modelo (una ronda = una petición HTTP)."""
    contenido: str = ""
    tool_calls: list[dict] = field(default_factory=list)
    cancelada: bool = False
    metricas: dict = field(default_factory=dict)
    herramienta: str | None = None   # nombre de la 1.ª herramienta pedida, en cuanto se conoce


def descripcion() -> str:
    if config.LLM_PROVIDER == "openai":
        return f"{config.LLM_MODEL} @ {config.LLM_URL}"
    host = config.OLLAMA_URL.split("://", 1)[-1].split("/", 1)[0]
    return f"{config.OLLAMA_MODEL} @ Ollama" + ("" if host.startswith(("localhost", "127.0.0.1")) else f" ({host})")


def nombre_modelo() -> str:
    return config.LLM_MODEL if config.LLM_PROVIDER == "openai" else config.OLLAMA_MODEL


# ── Traducción de mensajes ─────────────────────────────────────────────────

def _a_openai(mensajes: list[dict]) -> list[dict]:
    """Ollama → OpenAI: arguments como texto JSON y tool_call_id en cada resultado de herramienta."""
    salida: list[dict] = []
    pendientes: list[str] = []
    n = 0
    for m in mensajes:
        if m.get("role") == "assistant" and m.get("tool_calls"):
            llamadas = []
            pendientes = []
            for tc in m["tool_calls"]:
                fn = tc.get("function", {})
                args = fn.get("arguments", {})
                n += 1
                tc_id = tc.get("id") or f"call_{n}"
                pendientes.append(tc_id)
                llamadas.append({
                    "id": tc_id, "type": "function",
                    "function": {"name": fn.get("name", ""), "arguments": args if isinstance(args, str) else json.dumps(args, ensure_ascii=False)},
                })
            salida.append({"role": "assistant", "content": m.get("content") or None, "tool_calls": llamadas})
        elif m.get("role") == "tool":
            n += 1
            salida.append({"role": "tool", "tool_call_id": pendientes.pop(0) if pendientes else f"call_{n}",
                           "content": m.get("content") or ""})
        else:
            salida.append({"role": m["role"], "content": m.get("content") or ""})
    return salida


# ── Proveedores ────────────────────────────────────────────────────────────

def stream_chat(mensajes: list[dict], tools: list[dict] | None = None, cancelar: threading.Event | None = None,
                ronda: Ronda | None = None, temperature: float | None = None,
                max_tokens: int | None = None) -> Iterator[str]:
    """Genera el texto según llega. `ronda` recibe tool_calls y métricas. Lanza RuntimeError si el servidor responde con error.

    Mientras se espera a que el servidor conteste emite "" cada _LATIDO_S (latido), para que quien consume pueda
    reaccionar a una espera larga (p. ej. decir "disculpe la espera"). Con la API en la nube, si no contesta en
    LLM_REINTENTO_S se lanza otra petición igual y, con LLM_RESPALDO_LOCAL, después otra al Ollama de la red:
    gana la primera que devuelve cabeceras.
    """
    ronda = ronda if ronda is not None else Ronda()
    intentos = _intentos(mensajes, tools, temperature, max_tokens)
    if any(i.nombre == "local" for i in intentos):
        _mantener_respaldo_caliente()
    yield from _carrera(intentos, cancelar, ronda)


def chat_once(mensajes: list[dict], tools: list[dict] | None = None, temperature: float | None = None,
              max_tokens: int | None = None) -> Ronda:
    ronda = Ronda()
    for _ in stream_chat(mensajes, tools, None, ronda, temperature, max_tokens):
        pass
    return ronda


def _cerrar_metricas(ronda: Ronda, t0: float, t_primero: float | None, t_fin: float, tokens_prompt: int | None,
                     tokens_salida: int | None, extra: dict | None = None):
    m = {
        "http_total_s": t_fin - t0,
        "ttft_s": (t_primero - t0) if t_primero else None,   # petición → primer token útil (texto o herramienta)
        "tokens_prompt": tokens_prompt,
        "tokens_salida": tokens_salida,
    }
    if t_primero and tokens_salida and t_fin > t_primero:
        m["tok_s"] = tokens_salida / (t_fin - t_primero)     # velocidad de generación (sin contar la espera inicial)
    m.update(extra or {})
    ronda.metricas = m


# ── Intentos en paralelo (reintento en la nube y respaldo local) ───────────

_LATIDO_S = 0.25   # cada cuánto se emite "" mientras no llegan cabeceras


@dataclass
class _Intento:
    nombre: str          # "nube" | "nube-reintento" | "local" | "ollama"
    formato: str         # "openai" | "ollama"
    url: str
    payload: dict
    cabeceras: dict
    timeout: float
    retraso_s: float     # cuándo se lanza, contando desde la primera petición


def _payload_ollama(mensajes, tools, temperature, max_tokens, modelo: str) -> dict:
    payload = {
        "model": modelo,
        "messages": mensajes,
        "stream": True,
        "keep_alive": config.OLLAMA_KEEP_ALIVE,
        "options": {
            "temperature": config.OLLAMA_TEMPERATURE if temperature is None else temperature,
            "num_predict": config.OLLAMA_MAX_TOKENS if max_tokens is None else max_tokens,
            "num_ctx": config.OLLAMA_NUM_CTX,
        },
    }
    if tools:
        payload["tools"] = tools
    if config.OLLAMA_THINK is not None:
        payload["think"] = config.OLLAMA_THINK
    return payload


def _payload_openai(mensajes, tools, temperature, max_tokens) -> dict:
    payload = {
        "model": config.LLM_MODEL,
        "messages": _a_openai(mensajes),
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": config.LLM_TEMPERATURE if temperature is None else temperature,
        "max_tokens": config.OLLAMA_MAX_TOKENS if max_tokens is None else max_tokens,
    }
    if tools:
        payload["tools"] = tools
    payload.update(config.LLM_EXTRA_BODY)  # p. ej. {"chat_template_kwargs": {"enable_thinking": false}} o {"reasoning_effort": "low"}
    return payload


def _url_respaldo() -> str:
    return config._url_ollama(config.OLLAMA_LAN_URL)


def _modelo_respaldo() -> str:
    return config.OLLAMA_LAN_MODEL or config.OLLAMA_MODEL


def _intentos(mensajes, tools, temperature, max_tokens) -> list[_Intento]:
    if config.LLM_PROVIDER != "openai":
        return [_Intento("ollama", "ollama", config.OLLAMA_URL,
                         _payload_ollama(mensajes, tools, temperature, max_tokens, config.OLLAMA_MODEL),
                         {}, config.OLLAMA_TIMEOUT, 0.0)]
    cab = {"Authorization": f"Bearer {config.LLM_API_KEY}"} if config.LLM_API_KEY else {}
    payload = _payload_openai(mensajes, tools, temperature, max_tokens)
    intentos = [_Intento("nube", "openai", config.LLM_URL, payload, cab, config.LLM_TIMEOUT, 0.0)]
    t = 0.0
    if config.LLM_REINTENTO_S > 0:
        t = config.LLM_REINTENTO_S
        intentos.append(_Intento("nube-reintento", "openai", config.LLM_URL, payload, cab, config.LLM_TIMEOUT, t))
    if config.LLM_RESPALDO_LOCAL:
        intentos.append(_Intento("local", "ollama", _url_respaldo(),
                                 _payload_ollama(mensajes, tools, temperature, max_tokens, _modelo_respaldo()),
                                 {}, config.OLLAMA_TIMEOUT, t + config.LLM_RESPALDO_S))
    return intentos


def _carrera(intentos: list[_Intento], cancelar, ronda: Ronda) -> Iterator[str]:
    """Lanza cada intento a su hora y se queda con el primero que devuelve cabeceras; los demás se cierran.
    Si un intento falla, el siguiente se lanza sin esperar a su hora."""
    t0 = time.perf_counter()
    lock = threading.Lock()
    hay_novedad = threading.Event()
    estado = {"ganador": None, "abandonada": False, "errores": []}

    def ejecutar(intento: _Intento):
        cliente = _http()
        try:
            req = cliente.build_request("POST", intento.url, json=intento.payload, headers=intento.cabeceras,
                                        timeout=httpx.Timeout(intento.timeout, connect=5))
            resp = cliente.send(req, stream=True)
        except Exception as exc:
            with lock:
                estado["errores"].append((intento, f"{type(exc).__name__}: {exc}"))
            hay_novedad.set()
            return
        if resp.is_error:
            detalle = resp.read().decode("utf-8", "replace")[:500]
            resp.close()
            with lock:
                estado["errores"].append((intento, f"{resp.status_code}: {detalle}"))
            hay_novedad.set()
            return
        with lock:
            gana = estado["ganador"] is None and not estado["abandonada"]
            if gana:
                estado["ganador"] = (intento, resp, time.perf_counter())
        if not gana:
            resp.close()   # llegó tarde: se corta para que el servidor deje de generar
        hay_novedad.set()

    pendientes = sorted(intentos, key=lambda i: i.retraso_s)
    lanzados: list[_Intento] = []

    def lanzar():
        intento = pendientes.pop(0)
        lanzados.append(intento)
        if len(lanzados) > 1:
            print(f"[llm] sin respuesta tras {time.perf_counter() - t0:.1f}s → lanzo intento '{intento.nombre}'")
        threading.Thread(target=ejecutar, args=(intento,), daemon=True, name=f"llm-{intento.nombre}").start()

    lanzar()
    ultimo_latido = t0
    while True:
        hay_novedad.wait(_LATIDO_S / 2)
        hay_novedad.clear()
        ahora = time.perf_counter()
        with lock:
            ganador = estado["ganador"]
            n_errores = len(estado["errores"])
        if ganador:
            break
        if cancelar is not None and cancelar.is_set():
            with lock:
                estado["abandonada"] = True
            ronda.cancelada = True
            _cerrar_metricas(ronda, t0, None, ahora, None, None, {"intentos": len(lanzados)})
            return
        while pendientes and (pendientes[0].retraso_s <= ahora - t0 or n_errores >= len(lanzados)):
            lanzar()
        if n_errores >= len(lanzados) and not pendientes:
            intento, detalle = estado["errores"][0]
            prefijo = "Ollama" if intento.formato == "ollama" else "LLM"
            pista = " (si habla de contexto, sube OLLAMA_NUM_CTX en .env)" if intento.formato == "ollama" else ""
            raise RuntimeError(f"{prefijo} {detalle}{pista}")
        if ahora - ultimo_latido >= _LATIDO_S:
            ultimo_latido = ahora
            yield ""   # latido: aún esperando al servidor

    intento, resp, t_cabeceras = ganador
    if intento.nombre != lanzados[0].nombre or len(lanzados) > 1:
        print(f"[llm] contesta '{intento.nombre}' a los {t_cabeceras - t0:.1f}s ({len(lanzados)} intentos)")
    extra = {"cabeceras_s": t_cabeceras - t0, "origen": intento.nombre, "intentos": len(lanzados)}
    try:
        if intento.formato == "openai":
            yield from _leer_openai(resp, cancelar, ronda, t0, extra)
        else:
            yield from _leer_ollama(resp, cancelar, ronda, t0, extra)
    finally:
        resp.close()


_respaldo_calentado = 0.0


def _mantener_respaldo_caliente():
    """Que el modelo del Ollama de respaldo siga en memoria (si no, el día que haga falta tardaría en cargarlo).
    Una petición mínima en segundo plano como mucho cada 10 minutos (OLLAMA_KEEP_ALIVE lo mantiene 30 min)."""
    global _respaldo_calentado
    if time.monotonic() - _respaldo_calentado < 600:
        return
    _respaldo_calentado = time.monotonic()
    threading.Thread(target=precalentar_respaldo, kwargs={"silencioso": True}, daemon=True).start()


def precalentar_respaldo(silencioso: bool = False) -> float | None:
    """Carga el modelo en el Ollama de respaldo (OLLAMA_LAN_URL). Devuelve segundos, o None si falla."""
    t0 = time.perf_counter()
    payload = _payload_ollama([{"role": "user", "content": "hola"}], None, None, 1, _modelo_respaldo())
    payload["stream"] = False
    try:
        _http().post(_url_respaldo(), json=payload, timeout=config.OLLAMA_TIMEOUT).raise_for_status()
    except Exception as exc:
        if not silencioso:
            raise
        print(f"[llm] AVISO: el Ollama de respaldo ({_url_respaldo()}) no responde: {type(exc).__name__}: {exc}")
        return None
    return time.perf_counter() - t0


# ── Lectura del stream de cada formato ─────────────────────────────────────

def _leer_ollama(resp, cancelar, ronda: Ronda, t0: float, extra: dict) -> Iterator[str]:
    t_primero = None
    final: dict = {}
    for linea in resp.iter_lines():
        if cancelar is not None and cancelar.is_set():
            ronda.cancelada = True
            break
        if not linea:
            continue
        datos = json.loads(linea)
        msg = datos.get("message") or {}
        texto = msg.get("content") or ""
        llamadas = msg.get("tool_calls") or []
        if (texto or llamadas) and t_primero is None:
            t_primero = time.perf_counter()
        if texto:
            ronda.contenido += texto
            yield texto
        ronda.tool_calls.extend(llamadas)
        if llamadas and ronda.herramienta is None:
            ronda.herramienta = (llamadas[0].get("function") or {}).get("name") or "?"
            yield ""
        if datos.get("done"):
            final = datos
    ns = 1e9
    _cerrar_metricas(ronda, t0, t_primero, time.perf_counter(), final.get("prompt_eval_count"), final.get("eval_count"), {
        "carga_modelo_s": (final["load_duration"] / ns) if final.get("load_duration") else None,
        "prompt_eval_s": (final["prompt_eval_duration"] / ns) if final.get("prompt_eval_duration") else None,
        **extra,
    })


def _leer_openai(resp, cancelar, ronda: Ronda, t0: float, extra: dict) -> Iterator[str]:
    t_primero = None
    uso: dict = {}
    parciales: dict[int, dict] = {}
    fin = None
    razonamiento = 0   # caracteres de razonamiento recibidos (no se hablan, pero gastan max_tokens)
    for linea in resp.iter_lines():
        if cancelar is not None and cancelar.is_set():
            ronda.cancelada = True
            break
        if not linea.startswith("data:"):
            continue
        cuerpo = linea[5:].strip()
        if cuerpo == "[DONE]":
            break
        datos = json.loads(cuerpo)
        if datos.get("usage"):
            uso = datos["usage"]
        for eleccion in datos.get("choices") or []:
            delta = eleccion.get("delta") or {}
            fin = eleccion.get("finish_reason") or fin
            razonamiento += len(delta.get("reasoning") or delta.get("reasoning_content") or "")
            texto = delta.get("content") or ""   # reasoning_content (si el modelo piensa) se ignora: no se habla
            fragmentos = delta.get("tool_calls") or []
            if (texto or fragmentos) and t_primero is None:
                t_primero = time.perf_counter()
            if texto:
                ronda.contenido += texto
                yield texto
            for fr in fragmentos:
                p = parciales.setdefault(fr.get("index", 0), {"id": None, "name": "", "args": ""})
                p["id"] = fr.get("id") or p["id"]
                fn = fr.get("function") or {}
                p["name"] += fn.get("name") or ""
                p["args"] += fn.get("arguments") or ""
            if fragmentos and ronda.herramienta is None and parciales.get(min(parciales), {}).get("name"):
                ronda.herramienta = parciales[min(parciales)]["name"]
                yield ""

    for i in sorted(parciales):
        p = parciales[i]
        try:
            args = json.loads(p["args"]) if p["args"].strip() else {}
        except json.JSONDecodeError:
            args = {}
        llamada = {"function": {"name": p["name"], "arguments": args}}
        if p["id"]:
            llamada["id"] = p["id"]
        ronda.tool_calls.append(llamada)

    if fin == "length" and not ronda.contenido.strip() and not ronda.tool_calls:
        print(f"[llm] AVISO: el modelo agotó max_tokens sin texto ni herramientas"
              + (f" ({razonamiento} caracteres de razonamiento: revisa LLM_EXTRA_BODY)" if razonamiento else ""))
    _cerrar_metricas(ronda, t0, t_primero, time.perf_counter(), uso.get("prompt_tokens"), uso.get("completion_tokens"), {
        "finish_reason": fin,
        "reasoning_tokens": (uso.get("completion_tokens_details") or {}).get("reasoning_tokens"),
        **extra,   # cabeceras_s: red + cola del servidor hasta que contesta (aún sin tokens)
    })


# ── Utilidades ─────────────────────────────────────────────────────────────

def precalentar() -> float:
    """Una petición mínima: carga el modelo (Ollama) o abre la conexión TLS (API). Devuelve segundos."""
    t0 = time.perf_counter()
    chat_once([{"role": "user", "content": "hola"}], max_tokens=1)
    return time.perf_counter() - t0


def listar_modelos() -> list[str]:
    cabeceras = {"Authorization": f"Bearer {config.LLM_API_KEY}"} if config.LLM_API_KEY else {}
    url = config.LLM_URL.rsplit("/chat/completions", 1)[0] + "/models"
    resp = _http().get(url, headers=cabeceras)
    resp.raise_for_status()
    return sorted(m.get("id", "?") for m in resp.json().get("data", []))


if __name__ == "__main__":
    import sys
    if "--listar" in sys.argv:
        config.LLM_PROVIDER = "openai"
        print("\n".join(listar_modelos()))
    else:
        print(descripcion())
        print(f"precalentado en {precalentar():.2f}s")
