# Conector PizzaGest (PC de la pizzería)

Recibe los pedidos confirmados por el agente y los mete en PizzaGest, de uno en uno.

```
Servidor (casa)  ──Tailscale / WebSocket──►  conector_tpv.py  ──►  cola.sqlite  ──►  PizzaGest
  cola_tpv.sqlite  ◄── acks (recibido / introducido / error / revisar)
```

## Ficheros

| Fichero | Qué es |
|---|---|
| `conector_tpv.py` | Programa principal (conexión + cola + worker) |
| `pizzagest.py` | Cómo se mete un pedido en PizzaGest (pywinauto + teclas). Se puede probar suelto |
| `cola.py` | Cola local en SQLite |
| `config.json` | Calibración de PizzaGest (la genera `calibrar.py`) |
| `ajustes.json` | Servidor y token (copiar de `ajustes.ejemplo.json`) |
| `PAUSA` | Si existe este fichero, el conector no mete pedidos (siguen llegando a la cola) |
| `conector.log` | Registro |

## Instalación

1. Instalar Tailscale en el PC de la pizzería y entrar con la misma cuenta que el servidor.
2. Copiar esta carpeta, junto con `calibrar.py`, al PC.
3. `py -3.14-32 -m pip install -r requirements.txt`
4. `py -3.14-32 calibrar.py`. Además de lo que ya calibraba, `config.json` necesita la posición del botón
   **Recoger**: `recoger_dx` / `recoger_dy` (igual que `domicilio_dx` / `domicilio_dy`).
5. Copiar `ajustes.ejemplo.json` a `ajustes.json`, poner el nombre del servidor en Tailscale y el token.
6. Probar sin servidor: `py -3.14-32 pizzagest.py 332233 PMPR LCC` (añadir `recoger` para recoger).
7. Arrancar: `py -3.14-32 conector_tpv.py`

Cómo mete cada pedido (el mismo flujo en la prueba suelta y en el conector): Teléfono → teléfono → Domicilio/Recoger →
por cada producto, su código + ENTER (2 ENTER en pizzas, 1 en el resto) → `{END}` (abre pagar) → a los 3 s ENTER →
1 s → ENTER.

## Para que funcione solo

- **El escritorio no puede estar bloqueado.** pywinauto no puede hacer clic ni teclear con la pantalla
  bloqueada, como servicio de Windows ni con una sesión de Escritorio remoto minimizada. Hay que activar el
  inicio de sesión automático, desactivar el bloqueo de pantalla y el salvapantallas con contraseña, y poner
  un acceso directo a `conector_tpv.py` en `shell:startup`.
- PizzaGest tiene que estar abierto, maximizado y en la pantalla de Pedidos. Si no lo está, el conector espera
  y lo reintenta (el servidor manda un email si un pedido lleva más de 3 minutos sin entrar).

## Qué pasa cuando algo falla

| Situación | Qué hace |
|---|---|
| Alguien usando PizzaGest u otra pantalla abierta | Espera y reintenta. No toca nada |
| Teclado o ratón usados en los últimos 5 s | Espera |
| Cliente nuevo (no existe el teléfono) | Deja abierta su ficha y saca un aviso: alta y pedido a mano |
| Falla a mitad (sale otra pantalla, se pierde el foco...) | Para, avisa y marca **revisar**. No reintenta, para no duplicar el pedido |
| El conector se cierra a mitad de un pedido | Al arrancar, marca ese pedido como **revisar** y avisa |
| Se corta Tailscale o internet | Los pedidos esperan en el servidor y llegan al reconectar |
| Extras, quitar ingredientes, mitad y mitad, masa, dirección, "paga con" | Mete los productos base y saca un aviso con lo que hay que añadir a mano |

Mientras hay un aviso abierto no se mete el siguiente pedido, para que la ventana no tape PizzaGest.
