#!/usr/bin/env python3
"""
Benchmark Qwen3.8-27B: Nebius vs DeepInfra

Mide:
- TTFT: tiempo hasta el primer token
- tiempo hasta 10 tokens
- tiempo hasta 20 tokens
- tiempo hasta 50 tokens
- tiempo total
- tokens/s de salida
- tokens de entrada/salida (si el proveedor devuelve usage)

Requisitos:
    pip install openai

Variables de entorno:
    NEBIUS_API_KEY="..."
    DEEPINFRA_API_KEY="..."

Opcionales:
    NEBIUS_MODEL="Qwen/Qwen3.8-27B"
    DEEPINFRA_MODEL="Qwen/Qwen3.8-27B"
    RUNS=5

Ejemplo:
    export NEBIUS_API_KEY="..."
    export DEEPINFRA_API_KEY="..."
    python benchmark_qwen38.py

Para voz, presta especial atención a TTFT y a T10/T20:
un modelo puede tener muchos tok/s pero tardar demasiado en empezar.
"""

import os
import statistics
import time
from dataclasses import dataclass
from typing import Optional

from openai import OpenAI


PROMPT = """Responde de forma breve y natural, como un asistente de voz.
El usuario acaba de preguntarte: "Hola, necesito cambiar la hora de mi cita de mañana.
¿Puedes ayudarme?".
No expliques tu razonamiento. Responde directamente al usuario en una sola respuesta corta.
"""

SYSTEM = """Eres un asistente de voz rápido y natural.
No muestres razonamientos internos.
Responde de forma concisa y conversacional."""


@dataclass
class RunResult:
    provider: str
    ttft: float
    t10: Optional[float]
    t20: Optional[float]
    t50: Optional[float]
    total: float
    output_tokens: Optional[int]
    input_tokens: Optional[int]
    tok_per_sec: Optional[float]


def make_client(provider: str) -> tuple[OpenAI, str]:
    if provider == "Nebius":
        key = os.getenv("NEBIUS_API_KEY")
        if not key:
            raise RuntimeError("Falta NEBIUS_API_KEY")
        return (
            OpenAI(
                api_key=key,
                base_url="https://api.tokenfactory.nebius.com/v1/",
            ),
            os.getenv("NEBIUS_MODEL", "Qwen/Qwen3-30B-A3B-Instruct-2507"),
        )

    # if provider == "DeepInfra":
    #     key = os.getenv("DEEPINFRA_API_KEY")
    #     if not key:
    #         raise RuntimeError("Falta DEEPINFRA_API_KEY")
    #     return (
    #         OpenAI(
    #             api_key=key,
    #             base_url="https://api.deepinfra.com/v1/openai",
    #         ),
    #         os.getenv("DEEPINFRA_MODEL", "Qwen/Qwen3.8-27B"),
    #     )

    raise ValueError(provider)


def benchmark_once(provider: str) -> RunResult:
    client, model = make_client(provider)

    start = time.perf_counter()
    first_token_time = None
    token_times = []
    text_parts = []
    usage = None

    # "none" evita gastar latencia en razonamiento para este test de voz.
    # Si el proveedor/modelo no acepta reasoning_effort, elimina esa línea.
    kwargs = dict(
        model=model,
        messages=[
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": PROMPT},
        ],
        stream=True,
        temperature=0.2,
        max_tokens=120,
        stream_options={"include_usage": True},
        reasoning_effort="none",
    )

    try:
        stream = client.chat.completions.create(**kwargs)
    except Exception as e:
        # Algunos endpoints pueden no aceptar reasoning_effort o stream_options.
        msg = str(e).lower()
        if "reasoning_effort" in msg or "stream_options" in msg:
            kwargs.pop("reasoning_effort", None)
            try:
                stream = client.chat.completions.create(**kwargs)
            except Exception:
                kwargs.pop("stream_options", None)
                stream = client.chat.completions.create(**kwargs)
        else:
            raise

    for chunk in stream:
        now = time.perf_counter()

        if getattr(chunk, "usage", None) is not None:
            usage = chunk.usage

        choices = getattr(chunk, "choices", None)
        if not choices:
            continue

        delta = choices[0].delta
        content = getattr(delta, "content", None)

        if not content:
            continue

        # Un chunk puede contener más de un token; para TTFT nos interesa
        # el primer contenido recibido. Para T10/T20/T50 usamos una
        # aproximación por palabras/chunks si usage incremental no existe.
        if first_token_time is None:
            first_token_time = now

        text_parts.append(content)

        # Cada contenido recibido cuenta como un "token/chunk" aproximado.
        # La cifra final de tok/s se calcula con usage cuando está disponible.
        token_times.append(now)

    end = time.perf_counter()

    if first_token_time is None:
        raise RuntimeError(f"{provider}: no llegó ningún token.")

    # Para T10/T20/T50 usamos una aproximación basada en caracteres:
    # 4 caracteres/token es una aproximación razonable para texto.
    full_text = "".join(text_parts)
    approx_tokens = max(1, round(len(full_text) / 4))

    def time_for_n_tokens(n: int) -> Optional[float]:
        if approx_tokens < n:
            return None
        # Interpolación simple sobre la duración de generación.
        gen_duration = end - first_token_time
        if approx_tokens <= 0:
            return None
        return (first_token_time - start) + gen_duration * (n / approx_tokens)

    output_tokens = None
    input_tokens = None
    if usage is not None:
        output_tokens = getattr(usage, "completion_tokens", None)
        input_tokens = getattr(usage, "prompt_tokens", None)

    if output_tokens and output_tokens > 0:
        tok_per_sec = output_tokens / (end - first_token_time)
    else:
        tok_per_sec = approx_tokens / max(0.0001, end - first_token_time)

    return RunResult(
        provider=provider,
        ttft=first_token_time - start,
        t10=time_for_n_tokens(10),
        t20=time_for_n_tokens(20),
        t50=time_for_n_tokens(50),
        total=end - start,
        output_tokens=output_tokens or approx_tokens,
        input_tokens=input_tokens,
        tok_per_sec=tok_per_sec,
    )


def fmt(values):
    return "n/a" if not values else f"{statistics.mean(values):.3f}"


def main():
    runs = int(os.getenv("RUNS", "5"))
    providers = ["Nebius", "DeepInfra"]

    print("\nQwen3.8-27B — benchmark de latencia para voz")
    print("=" * 60)
    print(f"Runs por proveedor: {runs}")
    print("Prompt corto + reasoning_effort=none")
    print()

    all_results = {}

    for provider in providers:
        results = []
        print(f"Probando {provider}...")

        for i in range(runs):
            try:
                r = benchmark_once(provider)
                results.append(r)
                print(
                    f"  {i+1}/{runs}: "
                    f"TTFT={r.ttft:.3f}s | "
                    f"T20={r.t20:.3f}s | "
                    f"total={r.total:.3f}s | "
                    f"{r.tok_per_sec:.1f} tok/s"
                )
            except Exception as e:
                print(f"  ERROR en run {i+1}: {e}")

        all_results[provider] = results
        print()

    print("\nRESUMEN")
    print("=" * 90)
    print(
        f"{'Proveedor':<12} {'TTFT':>10} {'T10':>10} "
        f"{'T20':>10} {'T50':>10} {'tok/s':>10} {'total':>10}"
    )
    print("-" * 90)

    for provider, results in all_results.items():
        if not results:
            continue
        print(
            f"{provider:<12} "
            f"{fmt([r.ttft for r in results]):>10} "
            f"{fmt([r.t10 for r in results]):>10} "
            f"{fmt([r.t20 for r in results]):>10} "
            f"{fmt([r.t50 for r in results]):>10} "
            f"{fmt([r.tok_per_sec for r in results]):>10} "
            f"{fmt([r.total for r in results]):>10}"
        )

    print("\nInterpretación para un agente de voz:")
    print("- TTFT: cuánto tarda en empezar a responder.")
    print("- T10/T20: cuánto tarda en tener suficiente texto para arrancar el TTS.")
    print("- tok/s: velocidad de generación una vez arrancada.")
    print("- Repite el benchmark desde el mismo servidor/región donde estará tu agente.")


if __name__ == "__main__":
    main()
