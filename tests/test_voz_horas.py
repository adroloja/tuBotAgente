import pytest

from tts_pcm import normalizar_precios_para_voz as voz


@pytest.mark.parametrize("texto, esperado", [
    ("Abrimos hoy a las 19:00.", "Abrimos hoy a las siete de la tarde."),
    ("a las 13:00", "a la una de la tarde"),
    ("a las 12:00", "a las doce del mediodía"),
    ("cierra a las 01:00", "cierra a la una de la madrugada"),
    ("a las 00:00", "a las doce de la noche"),
    ("a las 9:30", "a las nueve y media de la mañana"),
    ("a las 21:15 horas", "a las nueve y cuarto de la noche"),
    ("a las 19:45", "a las ocho menos cuarto de la tarde"),
    ("a las 19:20", "a las siete y veinte de la tarde"),
    ("de 12:00 a 16:30", "de las doce del mediodía a las cuatro y media de la tarde"),
    ("Son 6,50€ a las 20:00", "Son seis euros con cincuenta a las ocho de la tarde"),
    ("a 6.50 euros", "a seis euros con cincuenta"),
])
def test_horas_en_voz(texto, esperado):
    assert voz(texto) == esperado
