"""Cola local del conector (SQLite): guarda los pedidos que llegan del servidor hasta que entran en PizzaGest.

Estados:
  pendiente    en cola, esperando a que PizzaGest esté libre
  en_curso     metiéndose ahora mismo en PizzaGest
  introducido  metido en PizzaGest
  error        no se pudo meter y no se llegó a tocar PizzaGest (falta configurar algo, código raro...)
  revisar      falló a mitad o es un cliente nuevo: lo tiene que terminar una persona

Al servidor solo le llega "recibido" (pendiente/en_curso), "introducido", "error" o "revisar".
"""
import json
import sqlite3
import threading
import time

AL_SERVIDOR = {"pendiente": "recibido", "en_curso": "recibido",
               "introducido": "introducido", "error": "error", "revisar": "revisar"}


class Cola:
    def __init__(self, ruta):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(ruta), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("""CREATE TABLE IF NOT EXISTS pedidos (
            id TEXT PRIMARY KEY, recibido REAL NOT NULL, actualizado REAL NOT NULL, estado TEXT NOT NULL,
            pedido TEXT NOT NULL, detalle TEXT, ack_enviado TEXT)""")

    def guardar(self, pedido: dict) -> str:
        """Mete un pedido nuevo en la cola. Si ya estaba (reenvío del servidor), no lo duplica.
        Devuelve el estado que hay que contestar al servidor."""
        ahora = time.time()
        with self._lock:
            self._db.execute(
                "INSERT OR IGNORE INTO pedidos (id, recibido, actualizado, estado, pedido) VALUES (?,?,?,?,?)",
                (pedido["pedido_id"], ahora, ahora, "pendiente", json.dumps(pedido, ensure_ascii=False)))
            estado = self._db.execute("SELECT estado FROM pedidos WHERE id=?", (pedido["pedido_id"],)).fetchone()[0]
        return AL_SERVIDOR[estado]

    def siguiente(self) -> dict | None:
        """El pendiente más antiguo (los pedidos entran en PizzaGest en el orden en que llegaron)."""
        with self._lock:
            f = self._db.execute("SELECT pedido FROM pedidos WHERE estado='pendiente' ORDER BY recibido LIMIT 1").fetchone()
        return json.loads(f[0]) if f else None

    def marcar(self, pedido_id: str, estado: str, detalle: str | None = None):
        assert estado in AL_SERVIDOR, estado
        with self._lock:
            self._db.execute("UPDATE pedidos SET estado=?, detalle=?, actualizado=? WHERE id=?",
                             (estado, detalle, time.time(), pedido_id))

    def estado(self, pedido_id: str) -> tuple[str, str | None] | None:
        with self._lock:
            f = self._db.execute("SELECT estado, detalle FROM pedidos WHERE id=?", (pedido_id,)).fetchone()
        return (f[0], f[1]) if f else None

    def recuperar_en_curso(self) -> list[dict]:
        """Al arrancar: lo que estaba "en_curso" se quedó a medias (el conector se cerró o el PC se reinició).
        No se reintenta (podría duplicarse en PizzaGest): pasa a "revisar"."""
        with self._lock:
            filas = self._db.execute("SELECT pedido FROM pedidos WHERE estado='en_curso'").fetchall()
            self._db.execute("UPDATE pedidos SET estado='revisar', actualizado=?, "
                             "detalle='el conector se cerró mientras lo metía en PizzaGest' WHERE estado='en_curso'",
                             (time.time(),))
        return [json.loads(f[0]) for f in filas]

    def acks_pendientes(self, todos_desde: float | None = None) -> list[tuple[str, str, str | None]]:
        """(pedido_id, estado para el servidor, detalle) que aún no se han mandado.
        todos_desde: además, todos los actualizados desde ese instante (al reconectar se reenvían por si
        el último ack se perdió con la conexión; el servidor ignora los repetidos)."""
        with self._lock:
            filas = self._db.execute("SELECT id, estado, detalle, ack_enviado, actualizado FROM pedidos").fetchall()
        salida = []
        for pid, estado, detalle, ack, actualizado in filas:
            al_servidor = AL_SERVIDOR[estado]
            if ack != al_servidor or (todos_desde is not None and actualizado >= todos_desde):
                salida.append((pid, al_servidor, detalle))
        return salida

    def ack_enviado(self, pedido_id: str, estado_servidor: str):
        with self._lock:
            self._db.execute("UPDATE pedidos SET ack_enviado=? WHERE id=?", (estado_servidor, pedido_id))

    def resumen(self) -> dict[str, int]:
        with self._lock:
            return dict(self._db.execute("SELECT estado, COUNT(*) FROM pedidos GROUP BY estado").fetchall())
