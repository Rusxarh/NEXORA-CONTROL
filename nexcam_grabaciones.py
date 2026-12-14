"""
nexcam_grabaciones.py
Prompt 31 (NEXCAM 0.6.6): recibe las grabaciones de la sesión ("caja negra") que el
teléfono sube SOLO con Wi-Fi y cargando, si el usuario lo activó.

- Subida por partes y reanudable: GET dice cuántos bytes ya llegaron; PUT agrega una parte
  desde ese punto (si no coincide, 409 con lo recibido: el teléfono sigue desde ahí). Al
  completar el tamaño total, el archivo pasa de ".parte" a su nombre final.
- Se guarda en datos_nexcam/grabaciones/AAAA-MM-DD/ (carpeta ignorada por git), con el
  inicio del identificador del teléfono delante del nombre.
- Son videos de la calle: SOLO Admin los ve y descarga desde la web (pestaña NEXCAM →
  Grabaciones). Nunca van a Telegram ni a GitHub. Se borran solos a los 15 días.
"""

import os
import re
import shutil
from datetime import date, timedelta
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import FileResponse

import usuarios

router = APIRouter()

CARPETA_GRABACIONES = Path(
    os.environ.get("NEXCAM_GRABACIONES_DIR", str(Path(__file__).parent / "datos_nexcam" / "grabaciones"))
)
DIAS_CONSERVAR = 15
MAX_PARTE = 8 * 1024 * 1024  # bytes por PUT
MAX_ARCHIVO = 1024 * 1024 * 1024  # un tramo de 10 min pesa ~10–15 MB; 1 GB es un tope de seguridad

# "S_2026-12-14_15-30-05_p01.mp4" / ".jsonl" (lo que nombra GrabadorSesion.kt)
RE_NOMBRE = re.compile(r"^S_(\d{4}-\d{2}-\d{2})_\d{2}-\d{2}-\d{2}_p\d{2}\.(mp4|jsonl)$")
RE_DISPOSITIVO = re.compile(r"[^A-Za-z0-9]")
RE_ARCHIVO_GUARDADO = re.compile(r"^[A-Za-z0-9]{1,12}_S_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}_p\d{2}\.(mp4|jsonl)$")
RE_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _autenticar(authorization: Optional[str], x_device_uuid: Optional[str]) -> dict:
    import nexcam_api  # evita la importación circular al cargar main

    return nexcam_api._autenticar(authorization, x_device_uuid)


def _destino(nombre: str, device_uuid: str) -> Path:
    m = RE_NOMBRE.match(nombre or "")
    if not m:
        raise HTTPException(status_code=400, detail={"message": "Nombre de grabación no válido."})
    fecha = m.group(1)
    try:
        date.fromisoformat(fecha)
    except ValueError:
        raise HTTPException(status_code=400, detail={"message": "Fecha de grabación no válida."})
    corto = RE_DISPOSITIVO.sub("", device_uuid or "")[:8] or "telefono"
    return CARPETA_GRABACIONES / fecha / f"{corto}_{nombre}"


def _estado(destino: Path) -> dict:
    if destino.exists():
        return {"recibidos": destino.stat().st_size, "completo": True}
    parte = destino.with_name(destino.name + ".parte")
    return {"recibidos": parte.stat().st_size if parte.exists() else 0, "completo": False}


def limpiar(dias: int = DIAS_CONSERVAR, hoy: Optional[date] = None) -> int:
    """Borra las carpetas de fecha con más de `dias` días (y partes abandonadas). Devuelve cuántas."""
    hoy = hoy or date.today()
    if not CARPETA_GRABACIONES.exists():
        return 0
    borradas = 0
    for d in CARPETA_GRABACIONES.iterdir():
        if not d.is_dir() or not RE_FECHA.match(d.name):
            continue
        try:
            fecha = date.fromisoformat(d.name)
        except ValueError:
            continue
        if (hoy - fecha).days > dias:
            shutil.rmtree(d, ignore_errors=True)
            borradas += 1
    return borradas


@router.get("/api/nexcam/grabaciones/{nombre}")
def estado_subida(
    nombre: str,
    authorization: Optional[str] = Header(None),
    x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID"),
):
    sesion = _autenticar(authorization, x_device_uuid)
    return _estado(_destino(nombre, sesion.get("device_uuid") or x_device_uuid or ""))


@router.put("/api/nexcam/grabaciones/{nombre}")
async def subir_parte(
    nombre: str,
    request: Request,
    desde: int = 0,
    total: int = 0,
    authorization: Optional[str] = Header(None),
    x_device_uuid: Optional[str] = Header(None, alias="X-Device-UUID"),
):
    sesion = _autenticar(authorization, x_device_uuid)
    destino = _destino(nombre, sesion.get("device_uuid") or x_device_uuid or "")
    if total <= 0 or total > MAX_ARCHIVO:
        raise HTTPException(status_code=400, detail={"message": "Tamaño total no válido."})
    est = _estado(destino)
    if est["completo"]:
        return est
    if desde != est["recibidos"]:
        raise HTTPException(status_code=409, detail={"message": "La subida sigue desde otro punto.", "recibidos": est["recibidos"]})
    datos = await request.body()
    if not datos or len(datos) > MAX_PARTE:
        raise HTTPException(status_code=400, detail={"message": f"Cada parte debe tener entre 1 byte y {MAX_PARTE} bytes."})
    parte = destino.with_name(destino.name + ".parte")
    if desde + len(datos) > total:
        parte.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail={"message": "La parte se pasa del tamaño total: se empieza de nuevo.", "recibidos": 0})
    destino.parent.mkdir(parents=True, exist_ok=True)
    limpiar()
    with open(parte, "ab") as f:
        f.write(datos)
    recibidos = desde + len(datos)
    if recibidos == total:
        os.replace(parte, destino)
        return {"recibidos": recibidos, "completo": True}
    return {"recibidos": recibidos, "completo": False}


# --------------------------------------------------------------------- web (solo Admin)

def listar() -> list:
    """Grabaciones completas por fecha (la más nueva primero) para la pestaña de la web."""
    limpiar()
    if not CARPETA_GRABACIONES.exists():
        return []
    dias = []
    for d in sorted((x for x in CARPETA_GRABACIONES.iterdir() if x.is_dir() and RE_FECHA.match(x.name)), reverse=True):
        archivos = []
        for f in sorted(d.iterdir(), reverse=True):
            if not f.is_file() or not RE_ARCHIVO_GUARDADO.match(f.name):
                continue
            telefono, _, nombre = f.name.partition("_")
            archivos.append({
                "archivo": f.name, "telefono": telefono, "nombre": nombre,
                "tipo": "Registro (.jsonl)" if f.suffix == ".jsonl" else "Video",
                "mb": round(f.stat().st_size / 1048576, 1),
            })
        if archivos:
            vence = date.fromisoformat(d.name) + timedelta(days=DIAS_CONSERVAR)
            dias.append({"fecha": d.name, "archivos": archivos, "se_borra": vence.isoformat()})
    return dias


@router.get("/nexcam/grabaciones/{fecha}/{archivo}")
def descargar(fecha: str, archivo: str, usuario_actual: dict = Depends(usuarios.requerir_admin)):
    if not RE_FECHA.match(fecha) or not RE_ARCHIVO_GUARDADO.match(archivo):
        raise HTTPException(status_code=404, detail={"message": "No existe."})
    ruta = CARPETA_GRABACIONES / fecha / archivo
    if not ruta.is_file():
        raise HTTPException(status_code=404, detail={"message": "La grabación ya no existe (se borran a los 15 días)."})
    tipo = "video/mp4" if archivo.endswith(".mp4") else "application/x-ndjson"
    return FileResponse(ruta, media_type=tipo, filename=archivo)
