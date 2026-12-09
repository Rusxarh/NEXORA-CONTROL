"""
gestion_masiva.py
Módulo de Gestión Masiva (Etapa 5): estudio de placas por período de
antigüedad, ficha de información local, y cola de trabajo (Job Manager)
para futuras consultas externas (RGM, Rama Judicial) que todavía no
existen.

Responsabilidades:
- Interpretar los 5 botones de período en condiciones concretas sobre
  `fecha_ingreso` (que nunca se modifica).
- Calcular el estado de información de cada placa (ACTUALIZADA/PENDIENTE/
  SIN_DATOS) a partir de sus snapshots_placa (ver database.py).
- Orquestar la cola de un estudio masivo: crear, priorizar, procesar por
  lotes acotados, pausar, reanudar, cancelar — sin ningún loop gigante
  dentro de una petición HTTP ni ningún proceso en segundo plano (Etapa 5
  §25): el progreso avanza porque el navegador reenvía el "siguiente
  lote" automáticamente (ver el bloque `scripts` de la plantilla).
- Exclusivo para Admin: todas las rutas dependen de
  usuarios.requerir_admin. Desde la Etapa 4.6, requerir_autenticacion ya
  bloquea a cualquier Operador de TODA la web, así que este módulo hereda
  ese bloqueo de raíz además de exigir explícitamente el rol Admin.

REGLA DE SEGURIDAD (Etapa 5 §2/§37): la información sensible (deudor,
documento, acreedor, radicado, proceso judicial) solo se renderiza aquí,
una interfaz ya 100% Admin-only en backend — nunca se expone a través de
ninguna ruta accesible a Operador.

RADICADOS (Etapa 5 §20): `datos` en snapshots_placa es un TEXT con JSON
serializado por este módulo. El radicado SIEMPRE se maneja como string
Python de principio a fin (json.dumps/json.loads no lo tocan si nunca se
construye como int/float); nunca se le aplica ninguna conversión numérica.
"""

import calendar
import json
import threading
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import JSONResponse

import database as db
import usuarios
from templates import templates

router = APIRouter()

POR_PAGINA = 10
TAMANO_LOTE_ESTUDIO = 20

PERIODOS = {
    "ultimo_dia": "Último día",
    "ultima_semana": "Última semana",
    "ultimos_15_dias": "Últimos 15 días",
    "ultimos_3_meses": "Últimos 3 meses+",
    "ultimos_6_meses": "Últimos 6 meses+",
}
PERIODO_POR_DEFECTO = "ultimos_15_dias"


# ---------------------------------------------------------------------------
# Períodos (Etapa 5 §7-8)
# ---------------------------------------------------------------------------

def _restar_meses(fecha: date, meses: int) -> date:
    """Resta `meses` meses calendario a `fecha`, recortando el día si el
    mes destino tiene menos días (ej. 31 mar - 1 mes -> 28/29 feb)."""
    mes_total = fecha.month - 1 - meses
    anio = fecha.year + mes_total // 12
    mes = mes_total % 12 + 1
    dia = min(fecha.day, calendar.monthrange(anio, mes)[1])
    return date(anio, mes, dia)


def calcular_condicion_periodo(periodo: str, ahora: Optional[datetime] = None):
    """
    Traduce un período (botón) en (mayor_o_igual: bool, fecha_referencia: str)
    para usar contra `vehiculos.fecha_ingreso`.

    INTERPRETACIÓN DOCUMENTADA (Etapa 5 §7-8, analizada antes de
    implementar tal como pidió el enunciado, en vez de adivinar):

    - "Último día" / "Última semana" / "Últimos 15 días": placas
      INGRESADAS RECIENTEMENTE, es decir fecha_ingreso >= (hoy - N días).
      Esto coincide exactamente con los ejemplos del enunciado (hoy
      13/09/2026: último día -> desde 12/09; semana -> desde 06/09;
      15 días -> desde 29/08/2026).

    - "Últimos 3 meses+" / "Últimos 6 meses+": el símbolo "+" cambia el
      sentido de la comparación. Si significaran "ingresadas en los
      últimos 3/6 meses" serían redundantes con los tres botones
      anteriores (y el "+" no tendría ningún propósito). Se interpretan
      como "placas con 3+ / 6+ MESES DE ANTIGÜEDAD", es decir
      fecha_ingreso <= (hoy - 3 meses) / (hoy - 6 meses): placas viejas
      que probablemente necesiten revisión o estudio pendiente. Esta
      lectura es la más consistente con el objetivo funcional declarado
      ("permitir al Admin estudiar placas según antigüedad") porque hace
      que los 5 botones cubran el espectro completo (recientes vs.
      maduras) sin solaparse. Si esta interpretación no es la deseada,
      es un cambio de una sola función (`calcular_condicion_periodo`),
      sin ninguna migración de datos de por medio.
    """
    ahora = ahora or datetime.now()
    hoy = ahora.date()

    if periodo == "ultimo_dia":
        return True, f"{(hoy - timedelta(days=1)).isoformat()} 00:00:00"
    if periodo == "ultima_semana":
        return True, f"{(hoy - timedelta(days=7)).isoformat()} 00:00:00"
    if periodo == "ultimos_15_dias":
        return True, f"{(hoy - timedelta(days=15)).isoformat()} 00:00:00"
    if periodo == "ultimos_3_meses":
        return False, f"{_restar_meses(hoy, 3).isoformat()} 23:59:59"
    if periodo == "ultimos_6_meses":
        return False, f"{_restar_meses(hoy, 6).isoformat()} 23:59:59"

    raise db.ValorInvalidoError(f"Período inválido: {periodo}. Usa uno de {tuple(PERIODOS)}")


def _periodo_valido(periodo: str) -> str:
    return periodo if periodo in PERIODOS else PERIODO_POR_DEFECTO


def _construir_paginas(pagina_actual: int, total_paginas: int, ventana: int = 2):
    """
    Lista de números de página a mostrar en la paginación (Etapa 5A §20:
    [1][2][3][4][5][...][14]), con `None` como marcador de "...". Siempre
    incluye la primera y la última página, más una ventana alrededor de
    la actual.
    """
    if total_paginas <= 1:
        return [1]
    paginas = {1, total_paginas}
    for p in range(pagina_actual - ventana, pagina_actual + ventana + 1):
        if 1 <= p <= total_paginas:
            paginas.add(p)
    ordenadas = sorted(paginas)
    resultado = []
    anterior = None
    for p in ordenadas:
        if anterior is not None and p - anterior > 1:
            resultado.append(None)
        resultado.append(p)
        anterior = p
    return resultado


# ---------------------------------------------------------------------------
# Estado de información de una placa (Etapa 5 §11, §21-23)
# ---------------------------------------------------------------------------

def calcular_estado_informacion(placa: str, ahora: Optional[datetime] = None):
    """(estado, snapshot_dict_o_None) para UNA placa. SIN_DATOS si nunca
    tuvo snapshot; ACTUALIZADA si el más reciente tiene menos de
    VIGENCIA_INFORMACION_DIAS; PENDIENTE si es más viejo."""
    ahora = ahora or datetime.now()
    snapshot = db.obtener_ultimo_snapshot(placa)
    if snapshot is None:
        return "SIN_DATOS", None

    creado = datetime.strptime(snapshot["creado_en"][:19], "%Y-%m-%d %H:%M:%S")
    edad_dias = (ahora - creado).days
    estado = "ACTUALIZADA" if edad_dias <= db.VIGENCIA_INFORMACION_DIAS else "PENDIENTE"
    return estado, snapshot


def _parsear_datos(snapshot: Optional[dict]) -> dict:
    if not snapshot or not snapshot.get("datos"):
        return {}
    try:
        return json.loads(snapshot["datos"])
    except (ValueError, TypeError):
        return {}


# ---------------------------------------------------------------------------
# Rutas
# ---------------------------------------------------------------------------

@router.get("/gestion-masiva")
def gestion_masiva_vista(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_admin),
    periodo: str = PERIODO_POR_DEFECTO,
    q: str = "",
    estado: str = "",
    pagina: int = 1,
    placa_seleccionada: str = "",
    mensaje: Optional[str] = None,
    tipo: str = "info",
):
    periodo = _periodo_valido(periodo)
    mayor_o_igual, fecha_referencia = calcular_condicion_periodo(periodo)

    metricas = db.obtener_metricas_gestion_masiva(fecha_referencia, mayor_o_igual, q)
    total_metricas = metricas["total"] or 0
    metricas["pct_actualizadas"] = round(metricas["actualizadas"] / total_metricas * 100, 1) if total_metricas else 0
    metricas["pct_pendientes"] = round(metricas["pendientes"] / total_metricas * 100, 1) if total_metricas else 0
    metricas["pct_sin_datos"] = round(metricas["sin_datos"] / total_metricas * 100, 1) if total_metricas else 0

    placas, total = db.listar_placas_gestion_masiva(
        fecha_referencia, mayor_o_igual, q=q, filtro_estado=estado, pagina=pagina, por_pagina=POR_PAGINA
    )
    total_paginas = max((total + POR_PAGINA - 1) // POR_PAGINA, 1)
    paginas_numeros = _construir_paginas(pagina, total_paginas)

    ahora = datetime.now()
    for p in placas:
        ingreso = datetime.strptime(p["fecha_ingreso"][:19], "%Y-%m-%d %H:%M:%S")
        p["antiguedad_dias"] = (ahora - ingreso).days

    estudio = db.obtener_estudio_mas_reciente()
    if estudio:
        estudio["pendientes"] = max(estudio["total_placas"] - estudio["procesadas"], 0)
        estudio["progreso_pct"] = (
            round(estudio["procesadas"] / estudio["total_placas"] * 100, 1)
            if estudio["total_placas"] else 0
        )
    cola_estudio = db.listar_cola_estudio(estudio["id"]) if estudio else []

    detalle = None
    if placa_seleccionada:
        vehiculo = db.buscar_placa(placa_seleccionada)
        if vehiculo:
            estado_info, snapshot = calcular_estado_informacion(vehiculo["placa"])
            detalle = {
                "vehiculo": vehiculo,
                "estado_informacion": estado_info,
                "snapshot": snapshot,
                "datos": _parsear_datos(snapshot),
            }

    return templates.TemplateResponse(
        request,
        "gestion_masiva.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "periodos": PERIODOS,
            "periodo_actual": periodo,
            "q": q,
            "estado_filtro": estado,
            "pagina": pagina,
            "por_pagina": POR_PAGINA,
            "total_paginas": total_paginas,
            "paginas_numeros": paginas_numeros,
            "metricas": metricas,
            "placas": placas,
            "total_encontradas": total,
            "estudio": estudio,
            "cola_estudio": cola_estudio,
            "placa_seleccionada": placa_seleccionada,
            "detalle": detalle,
            "ahora": datetime.now(),
            "mensaje": mensaje,
            "tipo_mensaje": tipo,
            "ruta_activa": "gestion_masiva",
        },
    )


def _volver_con_filtros(periodo, q, estado, pagina, placa_seleccionada, mensaje, tipo):
    from urllib.parse import quote
    partes = [f"periodo={quote(periodo)}"]
    if q:
        partes.append(f"q={quote(q)}")
    if estado:
        partes.append(f"estado={quote(estado)}")
    if pagina and pagina != 1:
        partes.append(f"pagina={pagina}")
    if placa_seleccionada:
        partes.append(f"placa_seleccionada={quote(placa_seleccionada)}")
    partes.append(f"mensaje={quote(mensaje)}")
    partes.append(f"tipo={quote(tipo)}")
    from fastapi.responses import RedirectResponse
    from starlette.status import HTTP_303_SEE_OTHER
    return RedirectResponse(url="/gestion-masiva?" + "&".join(partes), status_code=HTTP_303_SEE_OTHER)


@router.post("/gestion-masiva/placa/{placa}/priorizar")
def priorizar_placa(
    placa: str,
    periodo: str = Form(PERIODO_POR_DEFECTO),
    q: str = Form(""),
    estado: str = Form(""),
    pagina: int = Form(1),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    """
    Etapa 5 §21-24: da prioridad alta a una placa sobre la cola del
    estudio más reciente. Si esa placa no tiene información local
    (SIN_DATOS) o está desactualizada, esto es también lo que hoy
    representa "ejecutar consulta prioritaria" (§23): no hay ninguna
    fuente externa real todavía, así que priorizarla en la cola es toda
    la preparación de arquitectura que corresponde a esta etapa.
    """
    placa = placa.strip().upper()
    vehiculo = db.buscar_placa(placa)
    if vehiculo is None:
        return _volver_con_filtros(periodo, q, estado, pagina, "", f"La placa {placa} no existe.", "error")

    estudio = db.obtener_estudio_mas_reciente()
    if estudio is None or estudio["estado"] in ("CANCELADO", "COMPLETADO"):
        return _volver_con_filtros(
            periodo, q, estado, pagina, placa,
            "No hay ningún estudio masivo en curso para priorizar esta placa. Inicia un estudio primero.",
            "error",
        )

    resultado = db.priorizar_placa_en_cola(estudio["id"], placa)
    db.registrar_log(
        usuario_actual["id"], "PLACA_PRIORIZADA", placa_afectada=placa,
        observaciones=f"Placa {resultado} con prioridad alta en el estudio #{estudio['id']}.",
    )
    return _volver_con_filtros(periodo, q, estado, pagina, placa, f"La placa {placa} quedó con prioridad alta.", "exito")


@router.post("/gestion-masiva/estudio/iniciar")
def iniciar_estudio(
    periodo: str = Form(PERIODO_POR_DEFECTO),
    q: str = Form(""),
    estado: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    periodo = _periodo_valido(periodo)
    mayor_o_igual, fecha_referencia = calcular_condicion_periodo(periodo)
    placas = db.listar_todas_las_placas_periodo(fecha_referencia, mayor_o_igual, q=q, filtro_estado=estado)

    if not placas:
        return _volver_con_filtros(periodo, q, estado, 1, "", "No hay placas para estudiar con estos filtros.", "error")

    estudio_id = db.crear_estudio(usuario_actual["id"], periodo, estado, q, placas)
    db.registrar_log(
        usuario_actual["id"], "ESTUDIO_INICIADO",
        observaciones=(
            f"Estudio #{estudio_id} iniciado. Período: {PERIODOS[periodo]}. "
            f"Placas encoladas: {len(placas)}. Filtro estado: {estado or 'todos'}. Búsqueda: '{q}'."
        ),
    )
    return _volver_con_filtros(periodo, q, estado, 1, "", f"Estudio masivo iniciado con {len(placas)} placa(s).", "exito")


@router.post("/gestion-masiva/estudio/{estudio_id}/procesar-lote")
def procesar_lote_estudio(
    estudio_id: int,
    periodo: str = Form(PERIODO_POR_DEFECTO),
    q: str = Form(""),
    estado: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    """
    Procesa un LOTE ACOTADO (TAMANO_LOTE_ESTUDIO) de la cola, nunca todo
    de una vez (Etapa 5 §25: nada de loops gigantes dentro de una
    petición HTTP). El frontend reenvía este POST automáticamente hasta
    que el estudio se completa, se pausa o se cancela.

    "Procesar" en esta etapa significa resolver el estado de información
    LOCAL de cada placa (sin inventar ni llamar a ninguna fuente
    externa real, que todavía no existe): es exactamente lo que ya se
    haría al mostrar su ficha, solo que aquí se hace en lote y se marca
    el ítem de cola como COMPLETADO para que el progreso avance.
    """
    estudio = db.obtener_estudio(estudio_id)
    if estudio is None:
        return _volver_con_filtros(periodo, q, estado, 1, "", "El estudio indicado no existe.", "error")

    if estudio["estado"] != "EN_PROGRESO":
        return _volver_con_filtros(periodo, q, estado, 1, "", "El estudio no está en progreso: no se procesó ningún lote.", "info")

    lote = db.tomar_siguiente_lote(estudio_id, TAMANO_LOTE_ESTUDIO)

    if not lote:
        db.cambiar_estado_estudio(estudio_id, "COMPLETADO")
        db.registrar_log(usuario_actual["id"], "ESTUDIO_COMPLETADO", observaciones=f"Estudio #{estudio_id} completado.")
        return _volver_con_filtros(periodo, q, estado, 1, "", "Estudio masivo completado.", "exito")

    procesadas_lote, errores_lote = 0, 0
    for item in lote:
        vehiculo = db.buscar_placa(item["placa"])
        if vehiculo is None:
            db.marcar_item_cola(item["id"], "ERROR", error_detalle="La placa ya no existe en el inventario.")
            errores_lote += 1
            continue
        calcular_estado_informacion(item["placa"])  # resuelve/toca el estado local, no inventa datos
        db.marcar_item_cola(item["id"], "COMPLETADO")
        procesadas_lote += 1

    db.incrementar_contadores_estudio(estudio_id, procesadas_delta=procesadas_lote, con_error_delta=errores_lote)
    db.registrar_log(
        usuario_actual["id"], "ESTUDIO_LOTE_PROCESADO",
        observaciones=f"Estudio #{estudio_id}: lote de {len(lote)} procesado ({procesadas_lote} ok, {errores_lote} con error).",
    )
    return _volver_con_filtros(periodo, q, estado, 1, "", "", "info")


@router.post("/gestion-masiva/estudio/{estudio_id}/pausar")
def pausar_estudio(
    estudio_id: int,
    periodo: str = Form(PERIODO_POR_DEFECTO),
    q: str = Form(""),
    estado: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    estudio = db.obtener_estudio(estudio_id)
    if estudio is None or estudio["estado"] != "EN_PROGRESO":
        return _volver_con_filtros(periodo, q, estado, 1, "", "Solo se puede pausar un estudio en progreso.", "error")

    db.cambiar_estado_estudio(estudio_id, "PAUSADO")
    db.registrar_log(usuario_actual["id"], "ESTUDIO_PAUSADO", observaciones=f"Estudio #{estudio_id} pausado.")
    return _volver_con_filtros(periodo, q, estado, 1, "", "Estudio pausado.", "info")


@router.post("/gestion-masiva/estudio/{estudio_id}/reanudar")
def reanudar_estudio(
    estudio_id: int,
    periodo: str = Form(PERIODO_POR_DEFECTO),
    q: str = Form(""),
    estado: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    estudio = db.obtener_estudio(estudio_id)
    if estudio is None or estudio["estado"] != "PAUSADO":
        return _volver_con_filtros(periodo, q, estado, 1, "", "Solo se puede reanudar un estudio pausado.", "error")

    db.cambiar_estado_estudio(estudio_id, "EN_PROGRESO")
    db.registrar_log(usuario_actual["id"], "ESTUDIO_REANUDADO", observaciones=f"Estudio #{estudio_id} reanudado.")
    return _volver_con_filtros(periodo, q, estado, 1, "", "Estudio reanudado.", "exito")


@router.post("/gestion-masiva/estudio/{estudio_id}/cancelar")
def cancelar_estudio(
    estudio_id: int,
    confirmar: str = Form(""),
    periodo: str = Form(PERIODO_POR_DEFECTO),
    q: str = Form(""),
    estado: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    if confirmar != "SI":
        return _volver_con_filtros(periodo, q, estado, 1, "", "Cancelación rechazada: falta confirmación manual explícita.", "error")

    estudio = db.obtener_estudio(estudio_id)
    if estudio is None or estudio["estado"] not in ("EN_PROGRESO", "PAUSADO"):
        return _volver_con_filtros(periodo, q, estado, 1, "", "Este estudio no se puede cancelar.", "error")

    # Cancelar NUNCA borra cola_estudio ni sus resultados/errores (Etapa 5 §29).
    db.cambiar_estado_estudio(estudio_id, "CANCELADO")
    db.registrar_log(usuario_actual["id"], "ESTUDIO_CANCELADO", observaciones=f"Estudio #{estudio_id} cancelado por el Admin.")
    return _volver_con_filtros(periodo, q, estado, 1, "", "Estudio cancelado. Los resultados obtenidos se conservan.", "info")


# ---------------------------------------------------------------------------
# Prompt 11 punto 4 (Prompt 10 punto 0): Baja masiva y Reactivación masiva.
#
# Flujo (igual para las dos): pegar texto en cualquier formato o subir un
# .txt/.csv/.xlsx -> "revisar" cuenta placas detectadas, omitidos y
# cuántas cambiarían (y cuáles no existen o ya estaban así) -> modal de
# confirmación con el conteo ("Vas a dar de baja 30 placas") -> "aplicar"
# (exige confirmar=SI, igual que la baja individual) en un hilo aparte,
# por lotes, con barra de avance. Antes de tocar nada, copia de
# MasterPlacas.db (db.respaldar_base). Al final, UN solo registro de
# auditoría con el resumen. La baja solo cambia el estado: nunca borra.
#
# Los trabajos viven en memoria, como los de Carga masiva desde archivo
# (vehiculos._TRABAJOS_CARGA_ARCHIVO): es algo que el Admin mira en
# pantalla, no debe sobrevivir un reinicio.
# ---------------------------------------------------------------------------

TAMANO_LOTE_OPERACION_MASIVA = 500
MAXIMO_EN_LISTA = 200  # listas que viajan al navegador para "Ver"; los conteos son siempre los reales

TEXTOS_OPERACION = {
    "baja": {
        "titulo": "📤 Baja masiva",
        "verbo": "dar de baja",
        "boton": "Dar de baja",
        "hecho": "dadas de baja",
        "ya_estaban": "ya estaban de baja",
        "accion_log": "BAJA_MASIVA",
    },
    "reactivacion": {
        "titulo": "🔄 Reactivación masiva",
        "verbo": "reactivar",
        "boton": "Reactivar",
        "hecho": "reactivadas",
        "ya_estaban": "ya estaban activas",
        "accion_log": "REACTIVACION_MASIVA",
    },
}

_TRABAJOS_OPERACION_MASIVA: dict = {}
_LOCK_TRABAJOS_OPERACION_MASIVA = threading.Lock()


def _operacion_valida(operacion: str) -> bool:
    return operacion in db.OPERACIONES_MASIVAS


def _no_encontrada():
    return JSONResponse({"ok": False, "error": "Operación no reconocida."}, status_code=404)


def revisar_placas_para_operacion(extraido: dict, operacion: str) -> dict:
    """Respuesta de "revisar": conteos reales y listas recortadas para la
    pantalla. `placas` va completa: es lo que "Alistar" escribe en la caja."""
    clasificadas = db.clasificar_placas_para_operacion(extraido["placas"], operacion)
    return {
        "ok": True,
        "placas": extraido["placas"],
        "omitidos": extraido["omitidos"][:MAXIMO_EN_LISTA],
        "total_omitidos": len(extraido["omitidos"]),
        **{clave: lista[:MAXIMO_EN_LISTA] for clave, lista in clasificadas.items()},
        **{f"total_{clave}": len(lista) for clave, lista in clasificadas.items()},
    }


def _resumen_para_log(operacion: str, resumen: dict, origen: str) -> str:
    textos = TEXTOS_OPERACION[operacion]
    aplicadas = resumen["aplicables"]
    muestra = ", ".join(aplicadas[:50]) + (f"… y {len(aplicadas) - 50} más" if len(aplicadas) > 50 else "")
    return (
        f"{textos['titulo'][2:]} ({origen}): {len(aplicadas)} {textos['hecho']}, "
        f"{len(resumen['ya_estaban'])} {textos['ya_estaban']}, {len(resumen['no_existen'])} no existen en la base"
        + (f". Placas: {muestra}" if aplicadas else ".")
    )


def ejecutar_operacion_masiva(placas: list, operacion: str, usuario_id: int, origen: str = "web",
                              al_avanzar=None) -> dict:
    """Lógica pura (sin HTTP): copia de la base, lotes, un único log.
    `al_avanzar(procesadas)` se llama después de cada lote."""
    resumen = {"aplicables": [], "ya_estaban": [], "no_existen": []}
    if not placas:
        return resumen
    marca = datetime.now().strftime("%Y%m%d-%H%M%S")
    db.respaldar_base(f"antes-{operacion}-masiva-{marca}")
    procesadas = 0
    for i in range(0, len(placas), TAMANO_LOTE_OPERACION_MASIVA):
        lote = placas[i:i + TAMANO_LOTE_OPERACION_MASIVA]
        parcial = db.aplicar_operacion_masiva(lote, operacion)
        for clave in resumen:
            resumen[clave].extend(parcial[clave])
        procesadas += len(lote)
        if al_avanzar:
            al_avanzar(procesadas)
    db.registrar_log(usuario_id, TEXTOS_OPERACION[operacion]["accion_log"], None,
                     _resumen_para_log(operacion, resumen, origen))
    return resumen


def _trabajo_en_segundo_plano(job_id: str, placas: list, operacion: str, usuario_id: int):
    def al_avanzar(procesadas):
        with _LOCK_TRABAJOS_OPERACION_MASIVA:
            _TRABAJOS_OPERACION_MASIVA[job_id]["procesadas"] = procesadas

    try:
        resumen = ejecutar_operacion_masiva(placas, operacion, usuario_id, "web", al_avanzar)
    except Exception as e:
        with _LOCK_TRABAJOS_OPERACION_MASIVA:
            _TRABAJOS_OPERACION_MASIVA[job_id].update(estado="error", error=str(e))
        return
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        _TRABAJOS_OPERACION_MASIVA[job_id].update(estado="listo", resumen={
            "aplicadas": len(resumen["aplicables"]),
            "ya_estaban": len(resumen["ya_estaban"]),
            "no_existen": len(resumen["no_existen"]),
        })


# ---------------------------------------------------------------------------
# Prompt 21: Carga masiva "limpieza de placas" (como Orion). Una sola
# pantalla con dos modos: CARGAR (alta/actualización, con "Grado de las
# placas") y BORRAR (la Baja masiva de arriba, solo cambia el estado).
# Reusa la caja inteligente del Prompt 11 (carga_archivos.extraer_placas)
# y el mismo esquema de trabajo: copia de la base, lotes con barra de
# avance y UN solo registro de auditoría "CARGA_MASIVA".
# ---------------------------------------------------------------------------

TAMANO_LOTE_CARGA = 500
_EXTRAS_DE_ARCHIVO: dict = {}  # token -> {placa: campos extra del archivo}; los últimos pocos
_MAXIMO_EXTRAS_GUARDADOS = 5


def _grado_desde_form(grado: str) -> int:
    try:
        numero = int(str(grado).strip().replace("Grado", "").strip() or 1)
    except ValueError:
        numero = 1
    return min(max(numero, 1), 3)


def _placas_para_carga(extraido: dict, incluir_motos: bool) -> tuple:
    import carga_archivos

    carros, motos = carga_archivos.separar_motos(extraido["placas"])
    return (carros + motos if incluir_motos else carros), carros, motos


def revisar_carga(extraido: dict, grado: int, incluir_motos: bool, con_detalle: bool = False) -> dict:
    """Lo que la pantalla muestra debajo de la caja y en la confirmación:
    placas válidas (carros), motos aparte, omitidos, repetidas y, contra la
    base, cuántas son nuevas, cuántas ya están activas, cuántas tienen
    otro grado y cuáles estaban dadas de baja. Conteos siempre reales;
    las listas que viajan al navegador, recortadas (salvo "placas", que es
    lo que ALISTAR escribe en la caja, y las dadas de baja con detalle,
    que el diálogo recorre una por una)."""
    a_cargar, carros, motos = _placas_para_carga(extraido, incluir_motos)
    clasificadas = db.clasificar_placas_para_carga(a_cargar, grado, con_detalle=con_detalle)
    de_baja = clasificadas["de_baja"]
    return {
        "ok": True,
        "grado": grado,
        "placas": carros,
        "motos": motos,
        "a_cargar": a_cargar,
        "total_a_cargar": len(a_cargar),
        "omitidos": extraido["omitidos"][:MAXIMO_EN_LISTA],
        "total_omitidos": len(extraido["omitidos"]),
        "repetidas": extraido.get("repetidas", 0),
        "total_nuevas": len(clasificadas["nuevas"]),
        "total_ya_activas": len(clasificadas["ya_activas"]),
        "con_otro_grado": clasificadas["con_otro_grado"][:MAXIMO_EN_LISTA],
        "total_con_otro_grado": len(clasificadas["con_otro_grado"]),
        "de_baja": de_baja if con_detalle else [d["placa"] for d in de_baja[:MAXIMO_EN_LISTA]],
        "total_de_baja": len(de_baja),
    }


def _resumen_carga_para_log(resumen: dict, grado: int, origen: str) -> str:
    nuevas = resumen["nuevas"]
    muestra = ", ".join(nuevas[:50]) + (f"… y {len(nuevas) - 50} más" if len(nuevas) > 50 else "")
    return (
        f"Carga masiva ({origen}), Grado {grado}: {len(nuevas)} nuevas, {len(resumen['ya_existian'])} ya existían, "
        f"{len(resumen['reactivadas'])} reactivadas, {len(resumen['omitidas'])} omitidas, "
        f"{resumen['grado_actualizado']} con grado actualizado"
        + (f". Nuevas: {muestra}" if nuevas else ".")
    )


def ejecutar_carga_masiva(placas: list, grado: int, usuario_id: int, reactivar=(), actualizar_grado: bool = False,
                          extras: Optional[dict] = None, origen: str = "web", al_avanzar=None) -> dict:
    """Lógica pura (sin HTTP). Copia de la base, lotes de
    TAMANO_LOTE_CARGA y un único log CARGA_MASIVA. Por lote:
    - dadas de baja que están en `reactivar`: se reactivan (misma lógica
      que la Reactivación masiva: conservan fecha de ingreso e historial);
      las demás dadas de baja se omiten.
    - el resto va a db.aplicar_carga_masiva: nuevas se insertan, activas
      se actualizan solo con los campos extra del archivo (si los hay).
    - nuevas y reactivadas quedan con `grado`; las activas con otro grado
      solo cambian si `actualizar_grado`.
    `extras` = {placa: campos del archivo} (fecha de ingreso, banco...)."""
    import carga_archivos

    extras = extras or {}
    reactivar = set(reactivar)
    resumen = {"nuevas": [], "ya_existian": [], "reactivadas": [], "omitidas": [], "grado_actualizado": 0}
    if not placas:
        return resumen
    marca = datetime.now().strftime("%Y%m%d-%H%M%S")
    db.respaldar_base(f"antes-carga-masiva-{marca}")
    procesadas = 0
    for i in range(0, len(placas), TAMANO_LOTE_CARGA):
        lote = placas[i:i + TAMANO_LOTE_CARGA]
        clasificadas = db.clasificar_placas_para_carga(lote, grado)
        de_baja = [d["placa"] for d in clasificadas["de_baja"]]
        reactivadas = db.aplicar_operacion_masiva([p for p in de_baja if p in reactivar], "reactivacion")["aplicables"]
        omitir = set(de_baja) - set(reactivadas)
        items = []
        for placa in lote:
            if placa in omitir:
                continue
            item = {"placa": placa, "tipo_vehiculo": "moto" if carga_archivos.es_moto(placa) else "carro"}
            item.update({k: v for k, v in extras.get(placa, {}).items() if k not in ("placa", "tipo_vehiculo")})
            items.append(item)
        parcial = db.aplicar_carga_masiva(items, usuario_id, registrar_auditoria_individual=False)
        ya_reactivadas = set(reactivadas)
        resumen["nuevas"].extend(parcial["insertadas"])
        resumen["ya_existian"].extend(p for p in parcial["actualizadas"] + parcial["sin_cambios"] if p not in ya_reactivadas)
        resumen["reactivadas"].extend(reactivadas)
        resumen["omitidas"].extend([p for p in lote if p in omitir] + parcial["invalidas"] + parcial["de_baja_no_tocadas"])
        if grado > 1:
            db.asignar_grado(parcial["insertadas"] + reactivadas, grado)
        if actualizar_grado and clasificadas["con_otro_grado"]:
            resumen["grado_actualizado"] += db.asignar_grado([c["placa"] for c in clasificadas["con_otro_grado"]], grado)
        procesadas += len(lote)
        if al_avanzar:
            al_avanzar(procesadas)
    db.registrar_log(usuario_id, "CARGA_MASIVA", None, _resumen_carga_para_log(resumen, grado, origen))
    try:
        import vehiculos

        vehiculos._avisar_ya_vistas_de_carga(resumen["nuevas"] + resumen["reactivadas"])
    except Exception:
        pass
    return resumen


def _trabajo_carga_en_segundo_plano(job_id: str, placas: list, grado: int, usuario_id: int, reactivar,
                                    actualizar_grado: bool, extras: dict):
    def al_avanzar(procesadas):
        with _LOCK_TRABAJOS_OPERACION_MASIVA:
            _TRABAJOS_OPERACION_MASIVA[job_id]["procesadas"] = procesadas

    try:
        resumen = ejecutar_carga_masiva(placas, grado, usuario_id, reactivar, actualizar_grado, extras,
                                        "web", al_avanzar)
    except Exception as e:
        with _LOCK_TRABAJOS_OPERACION_MASIVA:
            _TRABAJOS_OPERACION_MASIVA[job_id].update(estado="error", error=str(e))
        return
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        _TRABAJOS_OPERACION_MASIVA[job_id].update(estado="listo", resumen={
            "nuevas": len(resumen["nuevas"]),
            "ya_existian": len(resumen["ya_existian"]),
            "reactivadas": len(resumen["reactivadas"]),
            "omitidas": len(resumen["omitidas"]),
            "grado_actualizado": resumen["grado_actualizado"],
            "grado": grado,
        })


def vista_carga_unificada(request: Request, usuario_actual: dict, modo: str):
    """Página única CARGAR / BORRAR (GET /vehiculos/carga-masiva y
    GET /gestion-masiva/baja)."""
    return templates.TemplateResponse(
        request,
        "carga_unificada.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "modo": modo,
            "grados": db.GRADOS_OPERATIVOS,
            "ruta_activa": "gestion_masiva",
        },
    )


@router.post("/gestion-masiva/carga/revisar")
def revisar_carga_ruta(
    texto: str = Form(""),
    grado: str = Form("1"),
    incluir_motos: str = Form(""),
    detalle: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    import carga_archivos

    return revisar_carga(carga_archivos.extraer_placas(texto), _grado_desde_form(grado),
                         incluir_motos == "1", con_detalle=detalle == "1")


@router.post("/gestion-masiva/carga/archivo")
def archivo_carga_ruta(
    archivo: UploadFile = File(...),
    grado: str = Form("1"),
    incluir_motos: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    """Las placas del archivo se escriben en la caja (mismo camino que el
    texto pegado). Si es el CSV/Excel consolidado (fecha de ingreso,
    banco, deudor...), esos datos se guardan aparte con un `extras_token`
    que vuelve en "aplicar": así se respeta la fecha de ingreso original."""
    import carga_archivos

    nombre = archivo.filename or ""
    contenido = archivo.file.read()
    try:
        extraido = carga_archivos.extraer_placas_de_archivo(nombre, contenido)
    except carga_archivos.FormatoArchivoNoReconocido as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"No se pudo leer el archivo: {e}"}, status_code=400)

    extras = {}
    try:
        for item in carga_archivos.leer_items_de_archivo(nombre, contenido)["items"]:
            campos = {k: v for k, v in item.items() if k not in ("placa", "tipo_vehiculo") and v}
            if campos:
                extras[item["placa"]] = campos
    except Exception:
        extras = {}
    respuesta = revisar_carga(extraido, _grado_desde_form(grado), incluir_motos == "1")
    if extras:
        token = uuid.uuid4().hex
        with _LOCK_TRABAJOS_OPERACION_MASIVA:
            _EXTRAS_DE_ARCHIVO[token] = extras
            while len(_EXTRAS_DE_ARCHIVO) > _MAXIMO_EXTRAS_GUARDADOS:
                _EXTRAS_DE_ARCHIVO.pop(next(iter(_EXTRAS_DE_ARCHIVO)))
        respuesta["extras_token"] = token
        respuesta["total_con_datos"] = len(extras)
        respuesta["total_con_fecha"] = sum(1 for c in extras.values() if c.get("fecha_ingreso_original"))
    return respuesta


@router.post("/gestion-masiva/carga/aplicar")
def aplicar_carga_ruta(
    texto: str = Form(""),
    grado: str = Form("1"),
    incluir_motos: str = Form(""),
    confirmar: str = Form(""),
    reactivar: str = Form(""),
    actualizar_grado: str = Form(""),
    extras_token: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    import carga_archivos

    if confirmar != "SI":
        return JSONResponse({"ok": False, "error": "Falta la confirmación."}, status_code=400)
    placas, _, _ = _placas_para_carga(carga_archivos.extraer_placas(texto), incluir_motos == "1")
    if not placas:
        return JSONResponse({"ok": False, "error": "No se encontró ninguna placa válida."}, status_code=400)
    numero_grado = _grado_desde_form(grado)
    a_reactivar = carga_archivos.extraer_placas(reactivar)["placas"]
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        extras = _EXTRAS_DE_ARCHIVO.get(extras_token, {}) if extras_token else {}

    job_id = uuid.uuid4().hex
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        _TRABAJOS_OPERACION_MASIVA[job_id] = {
            "operacion": "carga", "total": len(placas), "procesadas": 0,
            "estado": "en_curso", "resumen": None, "error": None,
        }
    threading.Thread(
        target=_trabajo_carga_en_segundo_plano,
        args=(job_id, placas, numero_grado, usuario_actual["id"], a_reactivar, actualizar_grado == "1", extras),
        daemon=True,
    ).start()
    return {"ok": True, "job_id": job_id}


@router.get("/gestion-masiva/baja")
def baja_masiva_vista(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    # Prompt 21: la Baja masiva es el modo BORRAR de la pantalla única.
    return vista_carga_unificada(request, usuario_actual, "borrar")


@router.get("/gestion-masiva/reactivacion")
def reactivacion_masiva_vista(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    return _vista_operacion_masiva(request, usuario_actual, "reactivacion")


def _vista_operacion_masiva(request: Request, usuario_actual: dict, operacion: str):
    return templates.TemplateResponse(
        request,
        "operacion_masiva.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "operacion": operacion,
            "textos": TEXTOS_OPERACION[operacion],
            "ruta_activa": "gestion_masiva",
        },
    )


@router.post("/gestion-masiva/{operacion}/revisar")
def revisar_operacion_masiva(
    operacion: str,
    texto: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    import carga_archivos

    if not _operacion_valida(operacion):
        return _no_encontrada()
    return revisar_placas_para_operacion(carga_archivos.extraer_placas(texto), operacion)


@router.post("/gestion-masiva/{operacion}/archivo")
def archivo_operacion_masiva(
    operacion: str,
    archivo: UploadFile = File(...),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    """Lee el archivo y devuelve lo mismo que "revisar": la página escribe
    las placas en la caja y sigue el mismo camino de confirmación."""
    import carga_archivos

    if not _operacion_valida(operacion):
        return _no_encontrada()
    try:
        extraido = carga_archivos.extraer_placas_de_archivo(archivo.filename or "", archivo.file.read())
    except carga_archivos.FormatoArchivoNoReconocido as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    except Exception as e:
        return JSONResponse({"ok": False, "error": f"No se pudo leer el archivo: {e}"}, status_code=400)
    return revisar_placas_para_operacion(extraido, operacion)


@router.post("/gestion-masiva/{operacion}/aplicar")
def aplicar_operacion_masiva_ruta(
    operacion: str,
    texto: str = Form(""),
    confirmar: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    import carga_archivos

    if not _operacion_valida(operacion):
        return _no_encontrada()
    # Misma regla que la baja individual: nada se aplica sin la
    # confirmación explícita del modal.
    if confirmar != "SI":
        return JSONResponse({"ok": False, "error": "Falta la confirmación."}, status_code=400)
    placas = carga_archivos.extraer_placas(texto)["placas"]
    if not placas:
        return JSONResponse({"ok": False, "error": "No se encontró ninguna placa."}, status_code=400)

    job_id = uuid.uuid4().hex
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        _TRABAJOS_OPERACION_MASIVA[job_id] = {
            "operacion": operacion, "total": len(placas), "procesadas": 0,
            "estado": "en_curso", "resumen": None, "error": None,
        }
    threading.Thread(
        target=_trabajo_en_segundo_plano,
        args=(job_id, placas, operacion, usuario_actual["id"]),
        daemon=True,
    ).start()
    return {"ok": True, "job_id": job_id}


@router.get("/gestion-masiva/{operacion}/progreso/{job_id}")
def progreso_operacion_masiva(operacion: str, job_id: str, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        trabajo = _TRABAJOS_OPERACION_MASIVA.get(job_id)
        trabajo = dict(trabajo) if trabajo else None
    if trabajo is None or trabajo["operacion"] != operacion:
        return JSONResponse({"ok": False, "error": "Trabajo no encontrado."}, status_code=404)
    return {"ok": True, **trabajo}
