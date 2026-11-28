"""Recorte del silencio final de los motores que clonan: no debe comerse el final de una frase con pausas largas."""
import numpy as np

from tts_stream import RecorteSilencio

SR = 24000


def _voz(s: float) -> np.ndarray:
    return (np.sin(np.linspace(0, 200 * 6.28 * s, int(SR * s))) * 3000).astype(np.int16)


def _silencio(s: float) -> np.ndarray:
    return np.zeros(int(SR * s), dtype=np.int16)


def _pasar(trozos: list[np.ndarray]) -> tuple[float, bool]:
    r = RecorteSilencio()
    enviado, cortado = 0, False
    for t in trozos:
        for i in range(0, len(t), SR // 10):   # el motor manda trozos de ~0,1 s
            salida, cortar = r.procesar(t[i:i + SR // 10], SR)
            enviado += len(salida)
            if cortar:
                return enviado / SR, True
    return (enviado + len(r.terminar(SR))) / SR, cortado


def test_pausa_de_1_4s_a_mitad_no_corta_la_frase():
    # medido en el saludo: pausa de 1,4 s a los 10 s y luego "¿en qué puedo ayudarte?"
    duracion, cortado = _pasar([_voz(10), _silencio(1.4), _voz(1.2)])
    assert not cortado and duracion > 12.5


def test_silencio_colgado_al_final_se_corta():
    # el fallo de Qwen3-TTS: sigue generando ceros tras la frase (medido hasta 6,7 s)
    duracion, cortado = _pasar([_voz(2), _silencio(7)])
    assert cortado and duracion < 2.5
