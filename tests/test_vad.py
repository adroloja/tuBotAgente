import os
import wave

import numpy as np
import pytest

import vad

MUESTRA = os.path.join(os.path.dirname(__file__), "..", "muestras_tts", "edge_Elvira_precio.wav")

pytestmark = pytest.mark.skipif(not vad.disponible(), reason="Silero VAD no disponible")


def _bloques(audio: np.ndarray, n: int = 160):
    for i in range(0, len(audio) - n + 1, n):
        yield audio[i:i + n]


def _probs(audio: np.ndarray) -> list[float]:
    d = vad.DetectorVoz()
    out = []
    for b in _bloques(audio):
        out += d.push(b)
    return out


def test_silencio_y_ruido_no_son_voz():
    rng = np.random.default_rng(0)
    assert max(_probs(np.zeros(8000, dtype=np.int16))) < 0.2
    ruido = (rng.normal(0, 800, 16000)).astype(np.int16)  # ruido de fondo moderado
    assert np.mean(np.array(_probs(ruido)) > 0.5) < 0.1


@pytest.mark.skipif(not os.path.exists(MUESTRA), reason="falta la muestra de voz")
def test_voz_real_se_detecta_y_el_silencio_posterior_no():
    with wave.open(MUESTRA) as w:
        assert w.getframerate() == 8000
        voz = np.frombuffer(w.readframes(w.getnframes()), dtype=np.int16)
    audio = np.concatenate((np.zeros(8000, dtype=np.int16), voz, np.zeros(8000, dtype=np.int16)))
    p = np.array(_probs(audio))
    por_seg = len(p) / (len(audio) / 8000)
    inicio, fin = int(por_seg * 1.0), int(por_seg * (1.0 + len(voz) / 8000))
    assert np.mean(p[:inicio - 2] > 0.5) < 0.05           # silencio previo
    assert np.mean(p[inicio:fin] > 0.5) > 0.3              # hay voz
    assert np.mean(p[fin + 15:] > 0.5) < 0.05              # silencio posterior


def test_reset_limpia_el_estado():
    d = vad.DetectorVoz()
    d.push(np.ones(160, dtype=np.int16) * 1000)
    d.reset()
    assert len(d._pendiente) == 0 and not d._h.any()


def test_bloques_de_cualquier_tamano_dan_las_mismas_ventanas():
    rng = np.random.default_rng(1)
    audio = (rng.normal(0, 3000, 8000)).astype(np.int16)
    a, b = vad.DetectorVoz(), vad.DetectorVoz()
    pa = [p for i in range(0, 8000, 160) for p in a.push(audio[i:i + 160])]
    pb = [p for i in range(0, 8000, 400) for p in b.push(audio[i:i + 400])]
    assert len(pa) == len(pb) and np.allclose(pa, pb, atol=1e-3)
