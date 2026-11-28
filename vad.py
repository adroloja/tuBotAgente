"""
Detección de voz en streaming con Silero VAD (el modelo ONNX que ya trae faster-whisper).

Más robusto que un umbral de energía: distingue voz de ruido de cocina, motores o música de fondo.
Trabaja con audio de 8 kHz int16 (telefonía): lo sube a 16 kHz y evalúa ventanas de 512 muestras (32 ms).
"""
import threading

import numpy as np

_VENTANA = 512      # muestras a 16 kHz (32 ms)
_CONTEXTO = 64      # muestras del final de la ventana anterior que el modelo espera delante

_sesion = None
_lock = threading.Lock()


def _get_sesion():
    global _sesion
    with _lock:
        if _sesion is None:
            from faster_whisper.vad import get_vad_model
            _sesion = get_vad_model().session
        return _sesion


def disponible() -> bool:
    """¿Se puede cargar Silero (onnxruntime + modelo)? Si no, se usa el umbral de energía."""
    try:
        _get_sesion()
        return True
    except Exception:
        return False


class DetectorVoz:
    """Probabilidad de voz por ventana de 32 ms, manteniendo el estado entre llamadas."""

    def __init__(self):
        self.reset()

    def reset(self):
        self._h = np.zeros((1, 1, 128), dtype=np.float32)
        self._c = np.zeros((1, 1, 128), dtype=np.float32)
        self._contexto = np.zeros(_CONTEXTO, dtype=np.float32)
        self._pendiente = np.zeros(0, dtype=np.float32)
        self._ultimo = 0.0   # último valor de la señal de entrada (para interpolar entre bloques)

    def _a_16k(self, chunk_8k: np.ndarray) -> np.ndarray:
        """8 kHz int16 → 16 kHz float32, por interpolación lineal (sin bordes artificiales entre bloques de 20 ms)."""
        x = chunk_8k.astype(np.float32) / 32768.0
        anterior = np.concatenate(([self._ultimo], x[:-1]))
        self._ultimo = float(x[-1]) if len(x) else self._ultimo
        out = np.empty(len(x) * 2, dtype=np.float32)
        out[0::2] = (anterior + x) / 2
        out[1::2] = x
        return out

    def push(self, chunk_8k: np.ndarray) -> list[float]:
        """Añade audio de 8 kHz y devuelve la probabilidad de voz de cada ventana completa (0, 1 o 2 por bloque de 20 ms)."""
        if len(chunk_8k) == 0:
            return []
        self._pendiente = np.concatenate((self._pendiente, self._a_16k(chunk_8k)))
        sesion = _get_sesion()
        probs = []
        while len(self._pendiente) >= _VENTANA:
            ventana, self._pendiente = self._pendiente[:_VENTANA], self._pendiente[_VENTANA:]
            entrada = np.concatenate((self._contexto, ventana))[None, :]
            salida, self._h, self._c = sesion.run(None, {"input": entrada, "h": self._h, "c": self._c})
            self._contexto = ventana[-_CONTEXTO:]
            probs.append(float(np.ravel(salida)[0]))
        return probs
