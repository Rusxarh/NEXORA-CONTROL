"""
entrenamiento.py — Prompt 29: fotos de NEXCAM listas para entrenar el detector
de placas (EfficientDet-Lite0 con MediaPipe Model Maker). SOLO prepara los
datos: no entrena nada y no toca la app.

- inventario(): cifras de lo que hay (solo lectura).
- exportar_lote(): genera Documents\\NEXORA\\entrenamiento\\lote-AAAA-MM-DD\\
    entrenamiento\\images + Annotations   (Pascal VOC, lo que lee Model Maker)
    prueba\\images + Annotations           (15 %, NUNCA para entrenar)
    revisar\\images + Annotations          (en duda si es foto de pantalla)
    lecturas.csv, tareas-label-studio.json, configuracion-etiquetas.xml,
    COMO-ETIQUETAR.md, resumen.json
  y deja en Documents\\NEXORA\\entrenamiento\\ etiquetar.bat e
  importar_label_studio.py (Label Studio local en el puerto 8080).

Reglas: las fotos originales NUNCA se mueven ni se borran (solo se COPIAN,
re-codificadas sin EXIF/GPS y con nombre neutro). Nada de deudor, acreedor,
documento, radicado, dirección, operador ni ubicación GPS en el lote.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import shutil
import threading
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from xml.sax.saxutils import escape

import database as db
import nexcam_db

# ---------------------------------------------------------------------------
# Configuración
# ---------------------------------------------------------------------------

CARPETA_ENTRENAMIENTO = Path(
    os.environ.get("NEXORA_ENTRENAMIENTO_DIR", str(Path(__file__).resolve().parent.parent / "entrenamiento"))
)
PLANTILLAS = Path(__file__).parent / "entrenamiento_plantillas"
# Fotos ya revisadas a ojo (solo números de lectura, nada personal).
REVISADAS = Path(__file__).parent / "entrenamiento_revisadas.json"

# Del 17/11 al 21/11/2026 se probó apuntando a la pantalla de la PC (listas de
# WhatsApp con cédulas, Google Imágenes, la web): NO sirven y tienen datos
# personales. Esas fotos NUNCA salen en un lote.
FECHA_INICIO_CALLE = "2026-12-03"
MAX_FOTOS = 600
FRACCION_PRUEBA = 0.15
# Misma placa en segundos seguidos = casi la misma foto: se queda con 1-2.
SEGUNDOS_CASI_DUPLICADA = 20
MAX_POR_RAFAGA = 2
HORA_DIA = (6, 18)  # de 6 a. m. a 6 p. m. es "día"
CALIDAD_JPEG = 92

COLUMNAS_CSV = [
    "archivo", "conjunto", "placa_leida", "placa_corregida", "corregida_por", "confianza", "telefono",
    "fecha", "dia_noche", "zoom", "rotacion_aplicada", "como_se_enderezo", "premarcas", "recuadro_del_telefono",
    "puntos_pantalla",
]
# Lo que NUNCA puede aparecer en el CSV (lo revisan las pruebas).
COLUMNAS_PROHIBIDAS = {
    "deudor", "acreedor", "documento", "cedula", "radicado", "direccion", "lat", "lng", "latitud", "longitud",
    "gps", "operador", "usuario", "motivo", "device_uuid",
}

ETIQUETAS = ("placa", "placa_pintada")


# ---------------------------------------------------------------------------
# Inventario (solo lectura)
# ---------------------------------------------------------------------------

def _revisadas() -> dict:
    try:
        datos = json.loads(REVISADAS.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        datos = {}
    return {"pantalla": {int(i) for i in datos.get("pantalla", [])}}


def inventario() -> dict:
    """Cifras de las fotos de lecturas de NEXCAM (no escribe nada)."""
    with db.get_connection() as conn:
        cols = {f["name"] for f in conn.execute("PRAGMA table_info(nexcam_avistamientos)")}
        tot = conn.execute(
            """SELECT COUNT(*) AS n, MIN(recibido_en) AS desde, MAX(recibido_en) AS hasta,
                      SUM(foto_vehiculo IS NOT NULL) AS con_vehiculo, SUM(foto_placa IS NOT NULL) AS con_placa,
                      COUNT(DISTINCT CASE WHEN foto_vehiculo IS NOT NULL THEN placa END) AS placas_distintas,
                      SUM(leida IS NOT NULL AND leida <> placa) AS corregidas_lista,
                      SUM(en_lista = 1) AS en_lista,
                      SUM(match_type = 'exacta') AS exactas
               FROM nexcam_avistamientos"""
        ).fetchone()
        telefonos = [
            dict(r) for r in conn.execute(
                """SELECT COALESCE(NULLIF(d.cam_modelo, ''), TRIM(COALESCE(d.brand, '') || ' ' || COALESCE(d.model, '')),
                                   'desconocido') AS telefono, COUNT(*) AS fotos
                   FROM nexcam_avistamientos a LEFT JOIN nexcam_dispositivos d ON d.device_uuid = a.device_uuid
                   WHERE a.foto_vehiculo IS NOT NULL GROUP BY 1 ORDER BY 2 DESC"""
            )
        ]
        dias = [
            dict(r) for r in conn.execute(
                """SELECT SUBSTR(foto_vehiculo, 1, 10) AS dia, COUNT(*) AS fotos FROM nexcam_avistamientos
                   WHERE foto_vehiculo IS NOT NULL GROUP BY 1 ORDER BY 1"""
            )
        ]
        fb = conn.execute(
            "SELECT COUNT(*) AS n, COALESCE(SUM(signo > 0), 0) AS si, COALESCE(SUM(signo < 0), 0) AS no FROM nexcam_feedback"
        ).fetchone()
        conf = conn.execute("SELECT COUNT(*) AS n, COALESCE(SUM(n), 0) AS veces FROM nexcam_confusiones").fetchone()
        con_recuadro = (
            conn.execute("SELECT COUNT(*) FROM nexcam_avistamientos WHERE placa_ancho IS NOT NULL").fetchone()[0]
            if "placa_ancho" in cols else 0
        )
        con_rotacion = (
            conn.execute("SELECT COUNT(*) FROM nexcam_avistamientos WHERE foto_rotacion IS NOT NULL").fetchone()[0]
            if "foto_rotacion" in cols else 0
        )
    tam = {"vehiculo": [0, 0], "placa": [0, 0]}
    carpeta = nexcam_db.NEXCAM_FOTOS_DIR
    if carpeta.is_dir():
        for f in carpeta.rglob("*.jpg"):
            clase = "vehiculo" if f.name.endswith("_vehiculo.jpg") else "placa" if f.name.endswith("_placa.jpg") else None
            if clase:
                tam[clase][0] += 1
                tam[clase][1] += f.stat().st_size
    calle = sum(d["fotos"] for d in dias if d["dia"] and d["dia"] >= FECHA_INICIO_CALLE)
    return {
        "carpeta": str(carpeta),
        "lecturas": tot["n"],
        "desde": tot["desde"],
        "hasta": tot["hasta"],
        "con_foto_vehiculo": tot["con_vehiculo"] or 0,
        "con_foto_placa": tot["con_placa"] or 0,
        "placas_distintas": tot["placas_distintas"] or 0,
        "archivos_vehiculo": tam["vehiculo"][0],
        "archivos_placa": tam["placa"][0],
        "mb_total": round((tam["vehiculo"][1] + tam["placa"][1]) / 1e6, 1),
        "telefonos": telefonos,
        "dias": dias,
        "desde_calle": FECHA_INICIO_CALLE,
        "fotos_calle": calle,
        "fotos_pruebas_pantalla": sum(d["fotos"] for d in dias if d["dia"] and d["dia"] < FECHA_INICIO_CALLE),
        "pantallas_revisadas": len(_revisadas()["pantalla"]),
        "corregidas_por_lista": tot["corregidas_lista"] or 0,
        "respuestas_operador": fb["n"],
        "operador_si": fb["si"],
        "operador_no": fb["no"],
        "confusiones_aprendidas": conf["n"],
        "en_lista": tot["en_lista"] or 0,
        "exactas": tot["exactas"] or 0,
        "con_recuadro": con_recuadro,
        "con_rotacion": con_rotacion,
        "guarda_recuadro": "placa_ancho" in cols,
    }


# ---------------------------------------------------------------------------
# Selección
# ---------------------------------------------------------------------------

def _lecturas_candidatas() -> list[dict]:
    """Lecturas de calle (desde FECHA_INICIO_CALLE) con foto del vehículo."""
    with db.get_connection() as conn:
        cols = {f["name"] for f in conn.execute("PRAGMA table_info(nexcam_avistamientos)")}
        extra = ", ".join(f"a.{c}" for c in nexcam_db.COLUMNAS_RECUADRO if c in cols)
        filas = conn.execute(
            f"""SELECT a.id, a.placa, a.leida, a.match_type, a.confidence, a.ts, a.foto_vehiculo,
                       COALESCE(NULLIF(d.cam_modelo, ''), TRIM(COALESCE(d.brand, '') || ' ' || COALESCE(d.model, '')),
                                'desconocido') AS telefono
                       {', ' + extra if extra else ''}
                FROM nexcam_avistamientos a LEFT JOIN nexcam_dispositivos d ON d.device_uuid = a.device_uuid
                WHERE a.foto_vehiculo IS NOT NULL AND SUBSTR(a.foto_vehiculo, 1, 10) >= ?
                ORDER BY a.ts""",
            (FECHA_INICIO_CALLE,),
        ).fetchall()
        feedback = {}
        for r in conn.execute("SELECT leida, real, signo FROM nexcam_feedback ORDER BY id"):
            feedback[(r["leida"], r["real"])] = r["signo"]
    out = []
    for r in filas:
        d = dict(r)
        leida = d["leida"] or d["placa"]
        d["placa_leida"] = leida
        d["placa_corregida"] = ""
        d["corregida_por"] = ""
        signo = feedback.get((leida, d["placa"]))
        if leida != d["placa"]:
            if signo is not None and signo < 0:
                # El operador dijo "no era esa": la buena es la que se leyó.
                d["corregida_por"] = "operador (no era la de la lista)"
            else:
                d["placa_corregida"] = d["placa"]
                d["corregida_por"] = "operador" if signo and signo > 0 else "lista"
        out.append(d)
    return out


def quitar_casi_duplicadas(lecturas: list[dict]) -> tuple[list[dict], int]:
    """Misma placa en segundos seguidos: se quedan las MAX_POR_RAFAGA de más confianza."""
    por_placa: dict[str, list[dict]] = {}
    for d in lecturas:
        por_placa.setdefault(d["placa"], []).append(d)
    quedan, quitadas = [], 0
    for grupo in por_placa.values():
        grupo.sort(key=lambda x: x["ts"] or 0)
        rafaga = [grupo[0]]
        for d in grupo[1:] + [None]:
            if d is not None and (d["ts"] or 0) - (rafaga[-1]["ts"] or 0) <= SEGUNDOS_CASI_DUPLICADA * 1000:
                rafaga.append(d)
                continue
            rafaga.sort(key=lambda x: -(x["confidence"] or 0))
            quedan.extend(rafaga[:MAX_POR_RAFAGA])
            quitadas += max(0, len(rafaga) - MAX_POR_RAFAGA)
            if d is not None:
                rafaga = [d]
    quedan.sort(key=lambda x: x["ts"] or 0)
    return quedan, quitadas


def dia_o_noche(ts_ms: Optional[int]) -> str:
    if not ts_ms:
        return ""
    h = datetime.fromtimestamp(ts_ms / 1000).hour
    return "dia" if HORA_DIA[0] <= h < HORA_DIA[1] else "noche"


def elegir_variadas(lecturas: list[dict], n_max: int) -> list[dict]:
    """
    Todas si caben; si no, se reparten por (teléfono, día/noche), primero las
    corregidas (las difíciles valen más) y luego las de menos confianza.
    """
    if len(lecturas) <= n_max:
        return list(lecturas)
    grupos: dict[tuple, list[dict]] = {}
    for d in lecturas:
        grupos.setdefault((d["telefono"], dia_o_noche(d["ts"])), []).append(d)
    for g in grupos.values():
        g.sort(key=lambda x: (0 if x["corregida_por"] else 1, x["confidence"] or 0))
    elegidas = []
    while len(elegidas) < n_max and any(grupos.values()):
        for clave in list(grupos):
            if grupos[clave] and len(elegidas) < n_max:
                elegidas.append(grupos[clave].pop(0))
    elegidas.sort(key=lambda x: x["ts"] or 0)
    return elegidas


def es_de_prueba(placa: str) -> bool:
    """
    15 % de PRUEBA, decidido por la PLACA (no por la foto): la misma placa nunca
    queda en prueba y en entrenamiento a la vez, y sigue en prueba en los lotes
    siguientes. Así la comparación de modelos es honesta.
    """
    h = int(hashlib.sha256(f"nexora-prueba:{placa}".encode()).hexdigest()[:8], 16)
    return (h % 10_000) < FRACCION_PRUEBA * 10_000


# ---------------------------------------------------------------------------
# Archivos del lote
# ---------------------------------------------------------------------------

def voc_xml(nombre: str, carpeta: str, ancho: int, alto: int, cajas: list[dict]) -> str:
    objetos = "".join(
        f"""
  <object>
    <name>{escape(c.get('etiqueta', 'placa'))}</name>
    <pose>Unspecified</pose>
    <truncated>0</truncated>
    <difficult>0</difficult>
    <bndbox>
      <xmin>{int(c['x'])}</xmin>
      <ymin>{int(c['y'])}</ymin>
      <xmax>{int(c['x'] + c['ancho'])}</xmax>
      <ymax>{int(c['y'] + c['alto'])}</ymax>
    </bndbox>
  </object>"""
        for c in cajas
    )
    return f"""<annotation>
  <folder>{escape(carpeta)}</folder>
  <filename>{escape(nombre)}</filename>
  <size>
    <width>{ancho}</width>
    <height>{alto}</height>
    <depth>3</depth>
  </size>
  <segmented>0</segmented>{objetos}
</annotation>
"""


def configuracion_etiquetas() -> str:
    return """<View>
  <Header value="Marca cada placa legible con un rectángulo ajustado a su borde"/>
  <Image name="imagen" value="$image" zoom="true" zoomControl="true" rotateControl="false"/>
  <RectangleLabels name="etiqueta" toName="imagen" strokeWidth="2">
    <Label value="placa" background="#FFD400" hotkey="1"/>
    <Label value="placa_pintada" background="#FF6B00" hotkey="2"/>
  </RectangleLabels>
  <Text name="leida" value="Leída por NEXCAM: $placa_leida · $conjunto"/>
</View>
"""


def tarea_label_studio(ruta_relativa: str, ancho: int, alto: int, cajas: list[dict], datos: dict) -> dict:
    resultado = [
        {
            "id": f"pre{i}",
            "from_name": "etiqueta",
            "to_name": "imagen",
            "type": "rectanglelabels",
            "original_width": ancho,
            "original_height": alto,
            "image_rotation": 0,
            "value": {
                "x": round(100 * c["x"] / ancho, 3),
                "y": round(100 * c["y"] / alto, 3),
                "width": round(100 * c["ancho"] / ancho, 3),
                "height": round(100 * c["alto"] / alto, 3),
                "rotation": 0,
                "rectanglelabels": [c.get("etiqueta", "placa")],
            },
        }
        for i, c in enumerate(cajas)
    ]
    tarea = {"data": {"image": "/data/local-files/?d=" + ruta_relativa.replace("\\", "/"), **datos}}
    if resultado:
        tarea["predictions"] = [{"model_version": "premarca-opencv", "score": 0.5, "result": resultado}]
    return tarea


def _carpeta_lote(base: Path, hoy: datetime) -> Path:
    nombre = f"lote-{hoy:%Y-%m-%d}"
    destino = base / nombre
    n = 2
    while destino.exists():
        destino = base / f"{nombre}-{n}"
        n += 1
    return destino


def _caja_del_telefono(d: dict, ancho_foto: int, alto_foto: int) -> Optional[dict]:
    """Recuadro que mandó el teléfono (px de la foto enviada), si lo mandó."""
    if d.get("placa_ancho") and d.get("placa_alto") and d.get("placa_x") is not None and d.get("placa_y") is not None:
        x, y = int(d["placa_x"]), int(d["placa_y"])
        w, h = int(d["placa_ancho"]), int(d["placa_alto"])
        x, y = max(0, min(x, ancho_foto - 1)), max(0, min(y, alto_foto - 1))
        return {"x": x, "y": y, "ancho": min(w, ancho_foto - x), "alto": min(h, alto_foto - y), "de_pie": False}
    return None


def _girar_caja(c: dict, grados: int, ancho: int, alto: int) -> dict:
    """Caja en la foto original → caja en la foto girada `grados` en sentido antihorario."""
    x, y, w, h = c["x"], c["y"], c["ancho"], c["alto"]
    if grados == 90:
        return dict(c, x=y, y=ancho - (x + w), ancho=h, alto=w)
    if grados == 270:
        return dict(c, x=alto - (y + h), y=x, ancho=h, alto=w)
    if grados == 180:
        return dict(c, x=ancho - (x + w), y=alto - (y + h))
    return dict(c)


def _guardar_jpeg_sin_exif(img_bgr, destino: Path) -> bytes:
    """Re-codifica la imagen: la copia sale SIN EXIF ni GPS (no se copian bytes del original)."""
    from PIL import Image

    rgb = img_bgr[:, :, ::-1]
    im = Image.fromarray(rgb)
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=CALIDAD_JPEG, optimize=True)  # sin exif=
    datos = buf.getvalue()
    destino.write_bytes(datos)
    return datos


# ---------------------------------------------------------------------------
# Exportar
# ---------------------------------------------------------------------------

def exportar_lote(n_max: int = MAX_FOTOS, base: Optional[Path] = None, hoy: Optional[datetime] = None,
                  progreso: Optional[Callable[[int, int], None]] = None) -> dict:
    """
    Genera un lote nuevo (nunca sobrescribe uno anterior). Devuelve el resumen.
    """
    import cv2
    import numpy as np

    import entrenamiento_vision as vision

    base = Path(base or CARPETA_ENTRENAMIENTO)
    hoy = hoy or datetime.now()
    n_max = max(1, int(n_max or MAX_FOTOS))
    revisadas = _revisadas()

    todas = _lecturas_candidatas()
    por_revision = [d for d in todas if d["id"] in revisadas["pantalla"]]
    lecturas = [d for d in todas if d["id"] not in revisadas["pantalla"]]
    lecturas, casi_duplicadas = quitar_casi_duplicadas(lecturas)

    base.mkdir(parents=True, exist_ok=True)
    lote = _carpeta_lote(base, hoy)
    for conjunto in ("entrenamiento", "prueba", "revisar"):
        (lote / conjunto / "images").mkdir(parents=True, exist_ok=True)
        (lote / conjunto / "Annotations").mkdir(parents=True, exist_ok=True)

    resumen = {
        "lote": str(lote), "creado": hoy.strftime("%Y-%m-%d %H:%M"), "lecturas_de_calle": len(todas),
        "pantalla_revisada_a_ojo": len(por_revision), "casi_duplicadas": casi_duplicadas,
        "pantalla_automatica": 0, "revisar": 0, "entrenamiento": 0, "prueba": 0, "premarcadas": 0,
        "premarcas": 0, "enderezadas": 0, "sin_foto": 0, "con_recuadro_del_telefono": 0, "fuera_por_limite": 0,
        "n_max": n_max,
    }
    filas_csv, tareas, vistos = [], [], set()
    # Primera pasada: se analizan todas (para saber cuáles son de pantalla) sin
    # guardarlas en memoria; se eligen al final y se vuelven a leer para copiarlas.
    procesadas = []
    total = len(lecturas)
    for k, d in enumerate(lecturas, 1):
        if progreso:
            progreso(k, total)
        ruta = nexcam_db.ruta_foto_segura(d["foto_vehiculo"])
        if ruta is None:
            resumen["sin_foto"] += 1
            continue
        original = ruta.read_bytes()  # se LEE: el original queda intacto
        img = cv2.imdecode(np.frombuffer(original, dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            resumen["sin_foto"] += 1
            continue
        alto0, ancho0 = img.shape[:2]
        cajas = vision.premarcar(img)
        caja_tel = _caja_del_telefono(d, ancho0, alto0)
        # Giro: el que mandó el teléfono manda; si no, se deduce de las placas.
        if d.get("foto_rotacion") in (0, 90, 180, 270):
            grados, como = int(d["foto_rotacion"]), "giro informado por el teléfono"
        else:
            grados, como = vision.orientacion(img, cajas)
        clase, rasgos = vision.es_pantalla(img, n_placas=len(cajas))
        procesadas.append({"d": d, "ruta": ruta, "cajas": cajas, "caja_tel": caja_tel, "grados": grados,
                           "como": como, "clase": clase, "rasgos": rasgos, "hash": hashlib.sha256(original).hexdigest()[:20],
                           "ancho0": ancho0, "alto0": alto0})

    de_calle = [p for p in procesadas if p["clase"] == "calle"]
    resumen["pantalla_automatica"] = sum(1 for p in procesadas if p["clase"] == "pantalla")
    elegidas_ids = {p["d"]["id"] for p in de_calle} if len(de_calle) <= n_max else {
        d["id"] for d in elegir_variadas([p["d"] for p in de_calle], n_max)
    }
    resumen["fuera_por_limite"] = len(de_calle) - len(elegidas_ids)

    for p in procesadas:
        d = p["d"]
        if p["clase"] == "pantalla" or p["hash"] in vistos:
            continue
        if p["clase"] == "calle" and d["id"] not in elegidas_ids:
            continue
        vistos.add(p["hash"])
        conjunto = "revisar" if p["clase"] == "revisar" else ("prueba" if es_de_prueba(d["placa"]) else "entrenamiento")
        grados = p["grados"]
        img = cv2.imdecode(np.frombuffer(p["ruta"].read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR)
        img = vision.girar(img, grados)
        alto, ancho = img.shape[:2]
        cajas = [_girar_caja(c, grados, p["ancho0"], p["alto0"]) for c in p["cajas"]]
        if p["caja_tel"]:
            caja_tel = _girar_caja(p["caja_tel"], grados, p["ancho0"], p["alto0"])
            cajas = [caja_tel] + [c for c in cajas if vision._solapa(c, caja_tel) < 0.3]
            resumen["con_recuadro_del_telefono"] += 1
        for c in cajas:
            c["etiqueta"] = "placa"
        nombre = f"{p['hash']}.jpg"
        _guardar_jpeg_sin_exif(img, lote / conjunto / "images" / nombre)
        (lote / conjunto / "Annotations" / f"{p['hash']}.xml").write_text(
            voc_xml(nombre, "images", ancho, alto, cajas), encoding="utf-8")
        resumen[conjunto] += 1
        if grados:
            resumen["enderezadas"] += 1
        if cajas:
            resumen["premarcadas"] += 1
            resumen["premarcas"] += len(cajas)
        fila = {
            "archivo": f"{conjunto}/images/{nombre}",
            "conjunto": conjunto,
            "placa_leida": d["placa_leida"],
            "placa_corregida": d["placa_corregida"],
            "corregida_por": d["corregida_por"],
            "confianza": "" if d["confidence"] is None else round(float(d["confidence"]), 3),
            "telefono": d["telefono"],
            "fecha": datetime.fromtimestamp(d["ts"] / 1000).strftime("%Y-%m-%d %H:%M") if d["ts"] else "",
            "dia_noche": dia_o_noche(d["ts"]),
            "zoom": d.get("zoom") or "",
            "rotacion_aplicada": grados,
            "como_se_enderezo": p["como"] if grados else "",
            "premarcas": len(cajas),
            "recuadro_del_telefono": "si" if p["caja_tel"] else "no",
            "puntos_pantalla": p["rasgos"].get("puntos", ""),
        }
        filas_csv.append(fila)
        tareas.append(tarea_label_studio(
            f"{lote.name}/{fila['archivo']}", ancho, alto, cajas,
            {"conjunto": conjunto, "placa_leida": d["placa_leida"]},
        ))
    resumen["revisar"] = sum(1 for f in filas_csv if f["conjunto"] == "revisar")

    with open(lote / "lecturas.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNAS_CSV)
        w.writeheader()
        w.writerows(filas_csv)
    (lote / "tareas-label-studio.json").write_text(json.dumps(tareas, ensure_ascii=False, indent=1), encoding="utf-8")
    (lote / "configuracion-etiquetas.xml").write_text(configuracion_etiquetas(), encoding="utf-8")
    (lote / "resumen.json").write_text(json.dumps(resumen, ensure_ascii=False, indent=1), encoding="utf-8")
    _copiar_plantillas(base, lote)
    return resumen


def _copiar_plantillas(base: Path, lote: Path) -> None:
    """La guía va dentro del lote; etiquetar.bat y el importador, en la carpeta de entrenamiento."""
    guia = PLANTILLAS / "COMO-ETIQUETAR.md"
    if guia.exists():
        texto = guia.read_text(encoding="utf-8").replace("{{LOTE}}", lote.name)
        (lote / "COMO-ETIQUETAR.md").write_text(texto, encoding="utf-8")
    for nombre in ("etiquetar.bat", "importar_label_studio.py", "iniciar_label_studio.py"):
        origen = PLANTILLAS / nombre
        if not origen.exists():
            continue
        if nombre.endswith(".bat"):
            # cmd.exe necesita saltos de línea de Windows (CRLF) para los "goto".
            texto = origen.read_text(encoding="utf-8").replace("\r\n", "\n").replace("\n", "\r\n")
            (base / nombre).write_bytes(texto.encode("utf-8"))
        else:
            shutil.copyfile(origen, base / nombre)


# ---------------------------------------------------------------------------
# Exportación en segundo plano (para el botón de la web)
# ---------------------------------------------------------------------------

_estado = {"en_marcha": False, "hechas": 0, "total": 0, "resultado": None, "error": None, "inicio": None}
_candado = threading.Lock()


def estado_exportacion() -> dict:
    with _candado:
        return dict(_estado)


def iniciar_exportacion(n_max: int = MAX_FOTOS) -> bool:
    """Arranca la exportación en un hilo. False si ya hay una en marcha."""
    with _candado:
        if _estado["en_marcha"]:
            return False
        _estado.update(en_marcha=True, hechas=0, total=0, resultado=None, error=None,
                       inicio=datetime.now().strftime("%H:%M"))

    def avance(hechas: int, total: int) -> None:
        with _candado:
            _estado.update(hechas=hechas, total=total)

    def correr() -> None:
        try:
            r = exportar_lote(n_max=n_max, progreso=avance)
            with _candado:
                _estado.update(resultado=r)
        except Exception as e:  # se muestra en la página; nunca tumba NEXORA
            with _candado:
                _estado.update(error=f"{type(e).__name__}: {e}")
        finally:
            with _candado:
                _estado.update(en_marcha=False)

    threading.Thread(target=correr, name="exportar-entrenamiento", daemon=True).start()
    return True
