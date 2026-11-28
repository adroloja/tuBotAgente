import numpy as np
import pytest

from audio_telefonia import resample, ulaw_decode, ulaw_encode
import stt


def test_ulaw_ida_y_vuelta_con_poco_error():
    t = np.arange(8000) / 8000
    senal = (12000 * np.sin(2 * np.pi * 440 * t)).astype(np.int16)
    vuelta = ulaw_decode(ulaw_encode(senal)).astype(np.int32)
    error = np.abs(vuelta - senal.astype(np.int32))
    # μ-law es logarítmico: el error crece con la amplitud, pero la relación señal/error debe ser alta
    assert error.max() < 700
    snr = 10 * np.log10(np.mean(senal.astype(float) ** 2) / np.mean(error.astype(float) ** 2))
    assert snr > 30


def test_ulaw_silencio_y_signo():
    assert abs(int(ulaw_decode(ulaw_encode(np.zeros(4, dtype=np.int16)))[0])) < 10
    pos, neg = ulaw_decode(ulaw_encode(np.array([5000, -5000], dtype=np.int16)))
    assert pos > 0 > neg and abs(int(pos) + int(neg)) < 300


def test_ulaw_no_se_desborda_con_valores_extremos():
    ext = np.array([32767, -32768, 0, 1, -1], dtype=np.int16)
    sal = ulaw_decode(ulaw_encode(ext))
    assert sal[0] > 30000 and sal[1] < -30000


def test_resample_longitudes():
    x = np.zeros(8000, dtype=np.int16)
    assert len(resample(x, 8000, 16000)) == 16000
    assert len(resample(np.zeros(24000, dtype=np.int16), 24000, 8000)) == 8000


# ── STT: corrección de platos y alucinaciones ─────────────────────────────

PLATOS = ["Margarita", "Barbacoa", "Cuatro Quesos", "Coca-Cola"]


def test_corregir_platos_mal_oidos():
    assert stt.corregir_platos("quiero una margarida mediana", PLATOS) == "quiero una Margarita mediana"
    assert stt.corregir_platos("una barbacoa", PLATOS) == "una barbacoa"  # coincidencia exacta: no se reescribe


def test_corregir_platos_no_toca_palabras_normales():
    texto = "quiero una pizza grande con mucho queso"
    assert stt.corregir_platos(texto, PLATOS) == texto


def test_corregir_platos_multipalabra():
    assert stt.corregir_platos("unos cuatro quesoz", PLATOS) == "unos Cuatro Quesos"  # conserva "unos"
    assert stt.corregir_platos("unos cuatro quesos", PLATOS) == "unos cuatro quesos"


def test_corregir_platos_sin_lista():
    assert stt.corregir_platos("hola", []) == "hola"


def test_alucinacion_por_repeticion():
    assert stt._es_alucinacion("perrito de mejora " * 6)
    assert not stt._es_alucinacion("quiero una pizza margarita mediana y una coca cola")


def test_alucinacion_gracias_de_whisper():
    for texto in ("Gracias.", "¡Gracias!", "Muchas gracias.", "Gracias por ver el vídeo.",
                  "Subtítulos realizados por la comunidad de Amara.org"):
        assert stt._es_alucinacion(texto), texto
    for texto in ("Vale, gracias.", "Gracias, Pablo.", "Sí.", "No, nada más, gracias."):
        assert not stt._es_alucinacion(texto), texto
