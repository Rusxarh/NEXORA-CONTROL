"""
grados.py
Prompt 21c: trabajo diario a medianoche (hora de Bogotá) que marca
`actualizado_en` en las placas que ese día CAMBIAN de grado por tiempo
(cumplen 91 o 181 días en la lista, sin grado puesto a mano). Así le
aparecen al operador que ahora las puede ver en su siguiente
sincronización incremental, aunque la fila no haya cambiado en nada más.

- No toca fecha_ingreso ni ningún otro dato: solo actualizado_en.
- Recuerda el último día que corrió (tabla tareas_diarias, aditiva): si
  NEXORA estuvo apagado, al arrancar pone al día los días que faltaron.
- No arranca bajo pytest (las pruebas llaman a las funciones directo).
"""

import os
import sys
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Optional

import camara
import database as db

ZONA_BOGOTA = timezone(timedelta(hours=-5))  # Colombia no tiene horario de verano
NOMBRE_TAREA = "grados_por_tiempo"
_MAX_DIAS_PONER_AL_DIA = 30


def hoy_bogota() -> date:
    return datetime.now(ZONA_BOGOTA).date()


def _asegurar_tabla(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS tareas_diarias (
                        nombre      TEXT PRIMARY KEY,
                        ultimo_dia  TEXT NOT NULL
                    )""")


def marcar_cambios_de_grado(desde: date, hasta: date) -> int:
    """Marca las placas activas, sin grado manual, que pasaron de grado
    por tiempo en algún día de (desde, hasta]. Una placa cambia a grado 2
    el día en que cumple GRADO_1_HASTA_DIAS + 1 días y a grado 3 el día
    en que cumple GRADO_2_HASTA_DIAS + 1. Devuelve cuántas marcó."""
    if hasta <= desde:
        return 0
    rangos = []
    for dias in (camara.GRADO_1_HASTA_DIAS + 1, camara.GRADO_2_HASTA_DIAS + 1):
        # date(fecha_ingreso) + dias en (desde, hasta]  <=>  date(fecha_ingreso) en (desde - dias, hasta - dias]
        rangos.append(((desde - timedelta(days=dias)).isoformat(), (hasta - timedelta(days=dias)).isoformat()))
    condicion = " OR ".join("(date(fecha_ingreso) > ? AND date(fecha_ingreso) <= ?)" for _ in rangos)
    params = [v for r in rangos for v in r]
    with db.get_connection() as conn:
        return conn.execute(
            f"""UPDATE vehiculos SET actualizado_en = datetime('now', 'localtime')
                WHERE estado = 'activo' AND COALESCE(grado_asignado, 0) NOT IN (1, 2, 3)
                  AND ({condicion})""", params).rowcount


def ejecutar_tarea_diaria(hoy: Optional[date] = None) -> int:
    """Pone al día desde el último día que corrió hasta hoy (Bogotá)."""
    hoy = hoy or hoy_bogota()
    with db.get_connection() as conn:
        _asegurar_tabla(conn)
        fila = conn.execute("SELECT ultimo_dia FROM tareas_diarias WHERE nombre = ?", (NOMBRE_TAREA,)).fetchone()
    ultimo = date.fromisoformat(fila["ultimo_dia"]) if fila else hoy - timedelta(days=1)
    ultimo = max(ultimo, hoy - timedelta(days=_MAX_DIAS_PONER_AL_DIA))
    marcadas = marcar_cambios_de_grado(ultimo, hoy)
    with db.get_connection() as conn:
        conn.execute("INSERT INTO tareas_diarias (nombre, ultimo_dia) VALUES (?, ?) "
                     "ON CONFLICT(nombre) DO UPDATE SET ultimo_dia = excluded.ultimo_dia",
                     (NOMBRE_TAREA, hoy.isoformat()))
    return marcadas


def segundos_hasta_medianoche(ahora: Optional[datetime] = None) -> float:
    ahora = ahora or datetime.now(ZONA_BOGOTA)
    manana = datetime.combine(ahora.date() + timedelta(days=1), datetime.min.time(), ZONA_BOGOTA)
    return max((manana - ahora).total_seconds(), 1.0) + 5  # 5 s de margen


def _pruebas_activas() -> bool:
    return (os.environ.get("NEXORA_PRUEBAS") == "1" or "PYTEST_CURRENT_TEST" in os.environ
            or "pytest" in sys.modules)


def arrancar_hilo_medianoche(log=print):
    """Hilo daemon: pone al día al arrancar y luego corre cada medianoche
    de Bogotá. Nunca tumba el servidor."""
    if _pruebas_activas():
        return None

    def bucle():
        while True:
            try:
                n = ejecutar_tarea_diaria()
                if n:
                    log(f"Grados por tiempo: {n} placa(s) cambiaron de grado; los teléfonos las reciben en la próxima sincronización.")
            except Exception as e:
                log(f"AVISO: tarea diaria de grados falló: {e}")
            time.sleep(segundos_hasta_medianoche())

    hilo = threading.Thread(target=bucle, name="grados-medianoche", daemon=True)
    hilo.start()
    return hilo
