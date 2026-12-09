"""
inicio_web.py
Rediseño (parte 2): GET pequeño de solo lectura para la tarjeta "Actividad"
del Inicio. Cambiar Hoy / 7 días / 30 días pide aquí los datos sin recargar
la página. Misma autenticación que el resto de la web.
"""

from fastapi import APIRouter, Depends

import inicio_datos
import usuarios

router = APIRouter()


@router.get("/inicio/actividad")
def inicio_actividad(rango: str = "7d", usuario_actual: dict = Depends(usuarios.requerir_autenticacion)):
    return inicio_datos.actividad(rango)
