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
- Prompt 10 / 21c punto 2: la pantalla del estudio masivo (tarjetas,
  filtros, casillas, acciones de grupo, Excel, historial). El estudio en
  sí (consultas reales RGM/Judicial por rgm_cola, a ritmo) vive en
  estudio_masivo.py y corre en un hilo del servidor; estas rutas solo lo
  arrancan, lo pausan, lo reanudan, lo cancelan y muestran su avance.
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
from fastapi.responses import JSONResponse, RedirectResponse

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

POR_PAGINA_ESTUDIO = 100
MARCAR_PRIMERAS = (20, 50, 100)


def _filtros_de(periodo="toda", anio="", orden="reciente", q="", grado="", tarjeta="", sin_revisar="", acreedor=""):
    import estudio_masivo

    if periodo != "toda" and periodo not in PERIODOS:
        periodo = "toda"
    return estudio_masivo.filtros_desde(periodo, anio, orden, q, grado, tarjeta, sin_revisar, acreedor)


def _url_filtros(f: dict, **extra) -> str:
    from urllib.parse import urlencode
    partes = {"periodo": f["periodo"], "anio": f["anio"], "orden": f["orden"], "q": f["q"],
              "grado": f["grado"] or "", "tarjeta": f["tarjeta"], "sin_revisar": "1" if f["sin_revisar"] else "",
              "acreedor": f.get("acreedor") or ""}
    partes.update(extra)
    return "/gestion-masiva?" + urlencode({k: v for k, v in partes.items() if v not in ("", None)})


def _detalle_placa(placa: str) -> Optional[dict]:
    """Bloque estilo Consulta del panel derecho: vehículo, RGM y procesos
    en tarjetas (con "Ver proceso" y PDF)."""
    import vehiculos

    vehiculo = db.buscar_placa(placa)
    if not vehiculo:
        return None
    snapshot_rgm = db.obtener_ultimo_snapshot_por_fuente(vehiculo["placa"], "RGM")
    snapshot_judicial = db.obtener_ultimo_snapshot_por_fuente(vehiculo["placa"], "JUDICIAL")
    with db.get_connection() as conn:
        resumen = conn.execute("SELECT * FROM resumen_placa WHERE placa = ?", (vehiculo["placa"],)).fetchone()
    return {
        "vehiculo": vehiculo,
        "snapshot_rgm": snapshot_rgm,
        "rgm": _parsear_datos(snapshot_rgm),
        "snapshot_judicial": snapshot_judicial,
        "judicial": vehiculos._datos_judicial_para_vista(snapshot_judicial, snapshot_rgm),
        "resumen": dict(resumen) if resumen else None,
    }


def _contexto_lista(f: dict, pagina: int) -> dict:
    import estudio_masivo

    filas, total = estudio_masivo.listar(f, pagina, POR_PAGINA_ESTUDIO)
    total_paginas = max((total + POR_PAGINA_ESTUDIO - 1) // POR_PAGINA_ESTUDIO, 1)
    return {"filas": filas, "total_filtradas": total, "pagina": min(max(pagina, 1), total_paginas),
            "total_paginas": total_paginas, "paginas_numeros": _construir_paginas(pagina, total_paginas),
            "f": f, "url_filtros": _url_filtros}


@router.get("/gestion-masiva")
def gestion_masiva_vista(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_admin),
    periodo: str = "toda",
    anio: str = "",
    orden: str = "reciente",
    q: str = "",
    grado: str = "",
    tarjeta: str = "",
    sin_revisar: str = "",
    acreedor: str = "",
    pagina: int = 1,
    placa_seleccionada: str = "",
    mensaje: Optional[str] = None,
    tipo: str = "info",
):
    """
    Prompt 10 / 21c punto 2: "📚 Toda la base" primero y por defecto (100
    por página), año y orden, tarjetas (Sin RGM / Con RGM / Con RGM y sin
    Judicial / 🏦 Con demanda de la financiera / Con error), "Barridas X
    de Y" (también por año), filtro "Sin revisar", grado, casillas y
    acciones de grupo, el selector [RGM] [JUDICIAL] [RGM + JUDICIAL] y la
    barra en vivo del estudio.
    """
    import acreedores
    import estudio_masivo

    f = _filtros_de(periodo, anio, orden, q, grado, tarjeta, sin_revisar, acreedor)
    conteos = estudio_masivo.contar(f)
    barrido = estudio_masivo.barrido_por_anio()
    activo = estudio_masivo.estudio_activo()
    aviso_fin = estudio_masivo.terminado_sin_ver()
    if aviso_fin:
        estudio_masivo.marcar_aviso_visto()
    return templates.TemplateResponse(
        request,
        "gestion_masiva.html",
        {
            "request": request,
            "usuario_actual": usuario_actual,
            "periodos": {"toda": "📚 Toda la base", **PERIODOS},
            "anios": [b["anio"] for b in barrido if b["anio"]],
            "barrido_anios": barrido,
            "tarjetas": estudio_masivo.TARJETAS,
            "filtros_lista": estudio_masivo.FILTROS_LISTA,
            "alcances": estudio_masivo.ALCANCES,
            "lotes": estudio_masivo.LOTES_PERMITIDOS,
            "pausas": estudio_masivo.PAUSAS_PERMITIDAS_MIN,
            "marcar_primeras": MARCAR_PRIMERAS,
            "motivos_baja": db.MOTIVOS_BAJA,
            "conteos": conteos,
            "acreedores_tarjetas": [{**a, "detalle": acreedores.detalle_fuentes(a)}
                                    for a in estudio_masivo.contar_acreedores(f)],
            "acreedor_etiqueta": acreedores.etiqueta(f["acreedor"]) if f["acreedor"] else "",
            "estudio": estudio_masivo.progreso(activo["id"]) if activo else None,
            "aviso_fin": aviso_fin,
            "historial": estudio_masivo.historial(10),
            "placa_seleccionada": placa_seleccionada.strip().upper(),
            "detalle": _detalle_placa(placa_seleccionada) if placa_seleccionada else None,
            "ahora": datetime.now(),
            "mensaje": mensaje,
            "tipo_mensaje": tipo,
            "ruta_activa": "gestion_masiva",
            **_contexto_lista(f, pagina),
        },
    )


@router.get("/gestion-masiva/filas")
def gestion_masiva_filas(
    request: Request,
    usuario_actual: dict = Depends(usuarios.requerir_admin),
    periodo: str = "toda", anio: str = "", orden: str = "reciente", q: str = "", grado: str = "",
    tarjeta: str = "", sin_revisar: str = "", acreedor: str = "", pagina: int = 1,
):
    """Búsqueda en vivo: solo las filas, la paginación y los conteos."""
    import estudio_masivo

    f = _filtros_de(periodo, anio, orden, q, grado, tarjeta, sin_revisar, acreedor)
    ctx = _contexto_lista(f, pagina)
    html = templates.get_template("_gm_filas.html").render({**ctx, "request": request, "placa_seleccionada": ""})
    return JSONResponse({"html": html, "total": ctx["total_filtradas"], "conteos": estudio_masivo.contar(f)})


def _placas_seleccionadas(modo: str, placas: str, n: int, f: dict) -> list:
    """Las placas de una acción de grupo: las marcadas a mano, las N
    primeras del filtro, o todas las del filtro."""
    import estudio_masivo

    if modo == "filtro":
        return estudio_masivo.placas_del_filtro(f)
    if modo == "primeras":
        return estudio_masivo.placas_del_filtro(f, n if n in MARCAR_PRIMERAS else MARCAR_PRIMERAS[0])
    vistas = []
    for p in (placas or "").replace("\n", ",").split(","):
        p = p.strip().upper()
        if p and p not in vistas:
            vistas.append(p)
    return vistas


def _seleccion_desde_form(modo, placas, n, periodo, anio, orden, q, grado, tarjeta, sin_revisar, acreedor):
    f = _filtros_de(periodo, anio, orden, q, grado, tarjeta, sin_revisar, acreedor)
    return f, _placas_seleccionadas(modo, placas, n, f)


_CAMPOS_SELECCION = ("modo", "placas", "n", "periodo", "anio", "orden", "q", "grado", "tarjeta", "sin_revisar", "acreedor")


async def _leer_seleccion(request: Request) -> tuple:
    form = await request.form()
    datos = {k: form.get(k, "") for k in _CAMPOS_SELECCION}
    try:
        datos["n"] = int(datos["n"] or 0)
    except ValueError:
        datos["n"] = 0
    f, placas = _seleccion_desde_form(**datos)
    return form, f, placas


@router.post("/gestion-masiva/estudio/revisar")
async def revisar_estudio(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    """Antes de arrancar: cuántas, cuántas tienen datos de menos de 7 días
    (se omiten salvo la casilla) y, para JUDICIAL, cuántas necesitan
    primero su RGM."""
    import estudio_masivo

    form, _f, placas = await _leer_seleccion(request)
    alcance = form.get("alcance", "RGM")
    if alcance not in estudio_masivo.ALCANCES:
        return JSONResponse({"error": "Elige RGM, JUDICIAL o RGM + JUDICIAL."}, status_code=400)
    r = estudio_masivo.revisar_antes_de_iniciar(placas, alcance)
    return JSONResponse({"total": r["total"], "n_recientes": r["n_recientes"],
                         "sin_rgm_para_judicial": r["sin_rgm_para_judicial"],
                         "en_marcha": estudio_masivo.estudio_activo() is not None})


@router.post("/gestion-masiva/estudio/iniciar")
async def iniciar_estudio(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    form, f, placas = await _leer_seleccion(request)
    alcance = form.get("alcance", "RGM")
    if not placas:
        return RedirectResponse(_url_filtros(f, mensaje="No marcaste ninguna placa.", tipo="error"), status_code=303)
    try:
        lote = int(form.get("lote") or estudio_masivo.ESTUDIO_LOTE)
        pausa = int(form.get("pausa") or estudio_masivo.ESTUDIO_PAUSA_LOTE // 60)
    except ValueError:
        lote, pausa = estudio_masivo.ESTUDIO_LOTE, estudio_masivo.ESTUDIO_PAUSA_LOTE // 60
    try:
        r = estudio_masivo.iniciar(placas, alcance, usuario_actual["id"],
                                   incluir_recientes=form.get("incluir_recientes") == "1",
                                   lote=lote, pausa_min=pausa,
                                   descripcion=f"{len(placas)} placa(s) marcadas")
    except (estudio_masivo.EstudioEnMarcha, db.ValorInvalidoError) as e:
        return RedirectResponse(_url_filtros(f, mensaje=str(e), tipo="error"), status_code=303)
    return RedirectResponse(_url_filtros(f, mensaje=r["mensaje"], tipo="exito" if r["estudio_id"] else "info"),
                            status_code=303)


@router.get("/gestion-masiva/estudio/{estudio_id}/progreso")
def progreso_estudio(estudio_id: int, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    datos = estudio_masivo.progreso(estudio_id)
    if datos is None:
        return JSONResponse({"error": "El estudio no existe."}, status_code=404)
    return JSONResponse(datos)


def _accion_estudio(estudio_id: int, estados_validos: tuple, error: str):
    estudio = db.obtener_estudio(estudio_id)
    if estudio is None or estudio["estado"] not in estados_validos:
        return JSONResponse({"error": error}, status_code=400)
    return None


@router.post("/gestion-masiva/estudio/{estudio_id}/pausar")
def pausar_estudio(estudio_id: int, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    fallo = _accion_estudio(estudio_id, ("EN_PROGRESO",), "Solo se puede pausar un estudio en progreso.")
    if fallo:
        return fallo
    estudio_masivo.pausar(estudio_id, usuario_actual["id"])
    return JSONResponse(estudio_masivo.progreso(estudio_id))


@router.post("/gestion-masiva/estudio/{estudio_id}/reanudar")
def reanudar_estudio(estudio_id: int, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    fallo = _accion_estudio(estudio_id, ("PAUSADO",), "Solo se puede reanudar un estudio pausado.")
    if fallo:
        return fallo
    estudio_masivo.reanudar(estudio_id, usuario_actual["id"])
    return JSONResponse(estudio_masivo.progreso(estudio_id))


@router.post("/gestion-masiva/estudio/{estudio_id}/cancelar")
def cancelar_estudio(estudio_id: int, confirmar: str = Form(""),
                     usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    if confirmar != "SI":
        return JSONResponse({"error": "Falta confirmar la cancelación."}, status_code=400)
    fallo = _accion_estudio(estudio_id, ("EN_PROGRESO", "PAUSADO"), "Este estudio no se puede cancelar.")
    if fallo:
        return fallo
    estudio_masivo.cancelar(estudio_id, usuario_actual["id"])
    return JSONResponse(estudio_masivo.progreso(estudio_id))


@router.post("/gestion-masiva/placa/{placa}/priorizar")
def priorizar_placa(placa: str, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    """[Priorizar]: la placa pasa al frente del estudio en marcha (si no
    estaba en él, se agrega al frente)."""
    import estudio_masivo

    placa = placa.strip().upper()
    if db.buscar_placa(placa) is None:
        return JSONResponse({"error": f"La placa {placa} no existe."}, status_code=404)
    activo = estudio_masivo.estudio_activo()
    if activo is None:
        return JSONResponse({"error": "No hay ningún estudio en marcha. Márcala y pulsa «Consultar las marcadas»."},
                            status_code=400)
    resultado = estudio_masivo.priorizar(activo["id"], placa)
    db.registrar_log(usuario_actual["id"], "PLACA_PRIORIZADA", placa_afectada=placa,
                     observaciones=f"Placa {resultado} al frente del estudio #{activo['id']}.")
    return JSONResponse({"ok": True, "mensaje": f"{placa} pasa al frente del estudio."})


@router.post("/gestion-masiva/grupo/revisada")
async def grupo_marcar_revisada(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    _form, f, placas = await _leer_seleccion(request)
    n = estudio_masivo.marcar_revisadas(placas, usuario_actual["id"])
    return RedirectResponse(_url_filtros(f, mensaje=f"{n} placa(s) marcadas como revisadas.", tipo="exito"),
                            status_code=303)


@router.post("/gestion-masiva/grupo/baja")
async def grupo_dar_de_baja(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    """Dar de baja las marcadas (con confirmación y motivo, igual que la
    Baja masiva: copia de la base antes y un solo log)."""
    form, f, placas = await _leer_seleccion(request)
    if form.get("confirmar") != "SI":
        return RedirectResponse(_url_filtros(f, mensaje="Falta confirmar la baja.", tipo="error"), status_code=303)
    motivo = form.get("motivo") or ""
    if motivo not in db.MOTIVOS_BAJA:
        return RedirectResponse(_url_filtros(f, mensaje="Elige el motivo de la baja.", tipo="error"), status_code=303)
    resumen = ejecutar_operacion_masiva(placas, "baja", usuario_actual["id"], origen="Estudio masivo",
                                        motivo=motivo, detalle=(form.get("detalle") or "").strip() or None)
    return RedirectResponse(_url_filtros(f, mensaje=f"{len(resumen['aplicables'])} placa(s) dadas de baja.", tipo="exito"),
                            status_code=303)


def _respuesta_excel(contenido: bytes, nombre: str):
    from fastapi.responses import Response
    return Response(contenido, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f'attachment; filename="{nombre}"'})


@router.post("/gestion-masiva/grupo/excel")
async def grupo_excel(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    """Excel de las marcadas (o de todo el filtro con modo=filtro)."""
    import estudio_masivo

    _form, _f, placas = await _leer_seleccion(request)
    marca = datetime.now().strftime("%Y%m%d-%H%M")
    return _respuesta_excel(estudio_masivo.generar_excel(placas), f"estudio-masivo-{marca}.xlsx")


@router.get("/gestion-masiva/estudio/{estudio_id}/excel")
def estudio_excel(estudio_id: int, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    import estudio_masivo

    with db.get_connection() as conn:
        placas = [x["placa"] for x in conn.execute(
            "SELECT placa FROM cola_estudio WHERE estudio_id = ? ORDER BY prioridad DESC, orden", (estudio_id,))]
    return _respuesta_excel(estudio_masivo.generar_excel(placas), f"estudio-{estudio_id}.xlsx")


# ---------------------------------------------------------------------------
# Prompt 21c punto 3: acreedores (Excel por acreedor y tabla editable)
# ---------------------------------------------------------------------------

@router.get("/gestion-masiva/acreedor/excel")
def acreedor_excel(acreedor: str, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    """"Descargar Excel de <acreedor>" (solo Admin)."""
    import re as _re

    import acreedores

    nombre = _re.sub(r"[^A-Za-z0-9]+", "-", acreedores.etiqueta(acreedor)).strip("-").lower() or "acreedor"
    db.registrar_log(usuario_actual["id"], "EXCEL_ACREEDOR", observaciones=f"Excel de {acreedores.etiqueta(acreedor)}.")
    return _respuesta_excel(acreedores.excel_de(acreedor), f"placas-{nombre}-{datetime.now().strftime('%Y%m%d')}.xlsx")


@router.get("/gestion-masiva/acreedores")
def acreedores_vista(request: Request, usuario_actual: dict = Depends(usuarios.requerir_admin),
                     mensaje: Optional[str] = None, tipo: str = "info"):
    import acreedores

    with db.get_connection() as conn:
        originales = [dict(f) for f in conn.execute(
            """SELECT acreedor_original, acreedor, COUNT(*) AS n FROM resumen_placa
               WHERE acreedor_original IS NOT NULL GROUP BY acreedor_original, acreedor ORDER BY n DESC""")]
    return templates.TemplateResponse(request, "acreedores.html", {
        "request": request, "usuario_actual": usuario_actual, "ruta_activa": "gestion_masiva",
        "equivalencias": acreedores.listar_equivalencias(), "originales": originales,
        "mensaje": mensaje, "tipo_mensaje": tipo,
    })


@router.post("/gestion-masiva/acreedores/guardar")
def acreedores_guardar(contiene: str = Form(""), nombre: str = Form(""), equivalencia_id: str = Form(""),
                       usuario_actual: dict = Depends(usuarios.requerir_admin)):
    from urllib.parse import quote

    import acreedores

    try:
        cambios = acreedores.guardar_equivalencia(contiene, nombre, usuario_actual["id"],
                                                  int(equivalencia_id) if equivalencia_id.isdigit() else None)
        msg, tipo = f"Guardado. {cambios} placa(s) cambiaron de acreedor.", "exito"
    except db.ValorInvalidoError as e:
        msg, tipo = str(e), "error"
    return RedirectResponse(f"/gestion-masiva/acreedores?mensaje={quote(msg)}&tipo={tipo}", status_code=303)


@router.post("/gestion-masiva/acreedores/{equivalencia_id}/borrar")
def acreedores_borrar(equivalencia_id: int, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    from urllib.parse import quote

    import acreedores

    try:
        cambios = acreedores.borrar_equivalencia(equivalencia_id, usuario_actual["id"])
        msg, tipo = f"Quitada. {cambios} placa(s) cambiaron de acreedor.", "exito"
    except db.RegistroNoEncontradoError as e:
        msg, tipo = str(e), "error"
    return RedirectResponse(f"/gestion-masiva/acreedores?mensaje={quote(msg)}&tipo={tipo}", status_code=303)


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
                              al_avanzar=None, motivo: str = None, detalle: str = None,
                              por_placa: dict = None) -> dict:
    """Lógica pura (sin HTTP): copia de la base, lotes, un único log.
    `al_avanzar(procesadas)` se llama después de cada lote.
    Prompt 21b: `motivo`/`detalle` del lote (baja) y `por_placa` =
    {placa: {"motivo", "detalle", "origen"}} (motivo deducido del chat, o
    motivo de reactivación de cada placa)."""
    if operacion == "baja" and motivo is not None:
        motivo = db.validar_motivo_baja(motivo)
    resumen = {"aplicables": [], "ya_estaban": [], "no_existen": []}
    if not placas:
        return resumen
    marca = datetime.now().strftime("%Y%m%d-%H%M%S")
    db.respaldar_base(f"antes-{operacion}-masiva-{marca}")
    procesadas = 0
    for i in range(0, len(placas), TAMANO_LOTE_OPERACION_MASIVA):
        lote = placas[i:i + TAMANO_LOTE_OPERACION_MASIVA]
        parcial = db.aplicar_operacion_masiva(lote, operacion, usuario_id=usuario_id, motivo=motivo,
                                              detalle=detalle, por_placa=por_placa)
        for clave in resumen:
            resumen[clave].extend(parcial[clave])
        procesadas += len(lote)
        if al_avanzar:
            al_avanzar(procesadas)
    texto_log = _resumen_para_log(operacion, resumen, origen)
    if operacion == "baja":
        deducidas = [p for p in resumen["aplicables"] if p in (por_placa or {})]
        texto_log += f" Motivo: {motivo or db.SIN_MOTIVO_BAJA}" + (f" · Detalle: {detalle}" if detalle else "")
        if deducidas:
            texto_log += f" · {len(deducidas)} con el motivo tomado del mensaje (Importación WhatsApp)"
    else:
        con_motivo = {p: (por_placa or {}).get(p, {}).get("motivo") for p in resumen["aplicables"]}
        motivos = sorted({m for m in con_motivo.values() if m})
        if motivos:
            texto_log += " Motivo de reactivación: " + " / ".join(motivos)
    db.registrar_log(usuario_id, TEXTOS_OPERACION[operacion]["accion_log"], None, texto_log,
                     motivo=motivo if operacion == "baja" else None)
    return resumen


def _trabajo_en_segundo_plano(job_id: str, placas: list, operacion: str, usuario_id: int,
                              motivo: str = None, detalle: str = None, por_placa: dict = None):
    def al_avanzar(procesadas):
        with _LOCK_TRABAJOS_OPERACION_MASIVA:
            _TRABAJOS_OPERACION_MASIVA[job_id]["procesadas"] = procesadas

    try:
        resumen = ejecutar_operacion_masiva(placas, operacion, usuario_id, "web", al_avanzar,
                                            motivo=motivo, detalle=detalle, por_placa=por_placa)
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
# Prompt 21b: diálogo "Placa previamente dada de baja" (Carga masiva y
# Reactivación) -- quién, por qué, desde dónde, con fechas colombianas.
# ---------------------------------------------------------------------------

SUGERENCIAS_REACTIVACION = ("El banco la volvió a pedir", "Se dio de baja por error", "Nuevo proceso")


def _solo_fecha(valor) -> str:
    from templates import fecha_co

    texto = fecha_co(valor)
    return texto.split(",")[0] if texto and texto != "—" else "—"


def formatear_baja_para_dialogo(d: dict) -> dict:
    """De db.detalle_de_bajas a lo que muestra el diálogo, ya en formato
    colombiano (09/12/2026, 4:22 a. m.), nunca ISO."""
    from templates import fecha_co

    fuentes = d.get("fuentes") or {}
    orden = ("RGM", "Rama Judicial", "NEXCAM", "Telegram")
    partes = []
    for fuente in sorted(fuentes, key=lambda f: fuentes[f], reverse=True):
        conector = " del " if fuente in ("RGM", "Rama Judicial") else " "
        partes.append(f"{fuente}{conector}{_solo_fecha(fuentes[fuente])}")
    partes.sort(key=lambda t: next((i for i, f in enumerate(orden) if t.startswith(f)), 9))
    motivo = d.get("baja_motivo") or db.SIN_MOTIVO_BAJA
    por = d.get("baja_por") or (d.get("baja_origen") if d.get("baja_origen") in ("Sistema", "Importación WhatsApp", "NEXDOC") else None)
    return {
        "placa": d["placa"],
        "dada_de_baja": fecha_co(d.get("fecha_baja")),
        "por": por or "Sin registro",
        "motivo": motivo,
        "detalle": d.get("baja_detalle") or "",
        "origen": d.get("baja_origen") or "Sin registro",
        "en_lista_desde": _solo_fecha(d.get("fecha_ingreso")),
        "ultima_vista": " · ".join(partes) if partes else "Sin datos",
        "aviso": db.MOTIVOS_BAJA_CON_AVISO.get(motivo, ""),
    }


def _motivos_reactivacion(motivos_json: str) -> dict:
    """{"PLACA": "motivo", ...} del navegador -> por_placa de
    db.aplicar_operacion_masiva. Texto libre, recortado."""
    try:
        datos = json.loads(motivos_json or "{}")
    except ValueError:
        return {}
    if not isinstance(datos, dict):
        return {}
    return {str(p).strip().upper(): {"motivo": (str(m or "").strip()[:200] or None)} for p, m in datos.items()}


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


GRADO_AUTOMATICO_TEXTO = "Automático (por tiempo)"


def _grado_desde_form(grado: str) -> Optional[int]:
    """Prompt 21d: "auto" (lo que viene por defecto) = None -> no se guarda
    grado_asignado y la placa sube de grado con los días. Solo 1, 2 o 3
    elegidos a mano quedan fijos."""
    texto = str(grado or "").strip().lower().replace("grado", "").strip()
    return int(texto) if texto in ("1", "2", "3") else None


def texto_grado(grado: Optional[int]) -> str:
    return f"Grado {grado}" if grado in (1, 2, 3) else GRADO_AUTOMATICO_TEXTO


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
        "grado_texto": texto_grado(grado),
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
        "de_baja": ([formatear_baja_para_dialogo(d) for d in de_baja] if con_detalle
                    else [d["placa"] for d in de_baja[:MAXIMO_EN_LISTA]]),
        "sugerencias_reactivacion": SUGERENCIAS_REACTIVACION,
        "total_de_baja": len(de_baja),
    }


def _resumen_carga_para_log(resumen: dict, grado: int, origen: str) -> str:
    nuevas = resumen["nuevas"]
    muestra = ", ".join(nuevas[:50]) + (f"… y {len(nuevas) - 50} más" if len(nuevas) > 50 else "")
    return (
        f"Carga masiva ({origen}), {texto_grado(grado)}: {len(nuevas)} nuevas, {len(resumen['ya_existian'])} ya existían, "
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
    # `reactivar`: placas, o {placa: motivo de reactivación} (Prompt 21b).
    motivos_reactivar = dict(reactivar) if isinstance(reactivar, dict) else {p: None for p in reactivar}
    reactivar = set(motivos_reactivar)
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
        reactivadas = db.aplicar_operacion_masiva(
            [p for p in de_baja if p in reactivar], "reactivacion", usuario_id=usuario_id, origen="Carga masiva",
            por_placa={p: {"motivo": motivos_reactivar.get(p)} for p in de_baja if p in reactivar})["aplicables"]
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
        # Prompt 21c: el grado elegido queda fijo en las nuevas y reactivadas.
        db.asignar_grado(parcial["insertadas"] + reactivadas, grado)
        if actualizar_grado and clasificadas["con_otro_grado"]:
            resumen["grado_actualizado"] += db.asignar_grado([c["placa"] for c in clasificadas["con_otro_grado"]], grado)
        procesadas += len(lote)
        if al_avanzar:
            al_avanzar(procesadas)
    texto_log = _resumen_carga_para_log(resumen, grado, origen)
    motivos = sorted({motivos_reactivar.get(p) for p in resumen["reactivadas"]} - {None})
    if motivos:
        texto_log += " Motivo de reactivación: " + " / ".join(motivos)
    db.registrar_log(usuario_id, "CARGA_MASIVA", None, texto_log)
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
            "grado_texto": texto_grado(grado),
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
            "motivos_baja": db.MOTIVOS_BAJA,
            "ruta_activa": "gestion_masiva",
        },
    )


@router.post("/gestion-masiva/carga/revisar")
def revisar_carga_ruta(
    texto: str = Form(""),
    grado: str = Form("auto"),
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
    grado: str = Form("auto"),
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
    grado: str = Form("auto"),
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
    if reactivar.strip().startswith("{"):
        a_reactivar = {p: d["motivo"] for p, d in _motivos_reactivacion(reactivar).items()}
    else:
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
            "sugerencias_reactivacion": SUGERENCIAS_REACTIVACION,
            "ruta_activa": "gestion_masiva",
        },
    )


@router.post("/gestion-masiva/{operacion}/revisar")
def revisar_operacion_masiva(
    operacion: str,
    texto: str = Form(""),
    texto_original: str = Form(""),
    detalle: str = Form(""),
    usuario_actual: dict = Depends(usuarios.requerir_admin),
):
    import carga_archivos

    if not _operacion_valida(operacion):
        return _no_encontrada()
    respuesta = revisar_placas_para_operacion(carga_archivos.extraer_placas(texto), operacion)
    if operacion == "reactivacion" and detalle == "1":
        # Prompt 21b: el diálogo "Placa previamente dada de baja" recorre
        # todas las que se reactivarían, con quién/motivo/origen.
        aplicables = db.clasificar_placas_para_operacion(respuesta["placas"], operacion)["aplicables"]
        detalles = db.detalle_de_bajas(aplicables)
        respuesta["de_baja"] = [formatear_baja_para_dialogo({"placa": p, **detalles.get(p, {})})
                                for p in aplicables]
    if operacion == "baja":
        deducidas = carga_archivos.extraer_bajas_de_texto(texto_original or texto)
        aplicables = set(db.clasificar_placas_para_operacion(respuesta["placas"], operacion)["aplicables"])
        con_motivo = {p: d for p, d in deducidas.items() if p in aplicables}
        respuesta["total_con_motivo_del_mensaje"] = len(con_motivo)
        respuesta["motivos_del_mensaje"] = _contar_motivos(con_motivo)
    return respuesta


def _contar_motivos(por_placa: dict) -> dict:
    cuenta = {}
    for d in por_placa.values():
        cuenta[d["motivo"]] = cuenta.get(d["motivo"], 0) + 1
    return cuenta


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
    motivo: str = Form(""),
    detalle: str = Form(""),
    texto_original: str = Form(""),
    motivos_json: str = Form(""),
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
    por_placa = None
    motivo_lote = None
    if operacion == "baja":
        # Prompt 21b: un motivo para todo el lote (obligatorio); las placas
        # cuya línea del mensaje dice el motivo (CANCELAR, CAPTURADO...)
        # quedan con ese motivo y la línea como detalle.
        try:
            motivo_lote = db.validar_motivo_baja(motivo)
        except db.ValorInvalidoError as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
        por_placa = {p: {**d, "origen": "Importación WhatsApp"}
                     for p, d in carga_archivos.extraer_bajas_de_texto(texto_original or texto).items()}
    elif motivos_json:
        por_placa = _motivos_reactivacion(motivos_json)

    job_id = uuid.uuid4().hex
    with _LOCK_TRABAJOS_OPERACION_MASIVA:
        _TRABAJOS_OPERACION_MASIVA[job_id] = {
            "operacion": operacion, "total": len(placas), "procesadas": 0,
            "estado": "en_curso", "resumen": None, "error": None,
        }
    threading.Thread(
        target=_trabajo_en_segundo_plano,
        args=(job_id, placas, operacion, usuario_actual["id"], motivo_lote, detalle.strip() or None, por_placa),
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
