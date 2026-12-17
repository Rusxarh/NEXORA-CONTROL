"""
nexcam_reparar.py
Prompt 32 (NEXCAM 0.6.7): devuelve a su placa original los avistamientos que la app 0.6.5/0.6.6
"corrigió" (`reemplaza`) hacia una placa SIN lecturas propias (MYL071 → WYL071 con 0 lecturas W).

Regla (la misma que ahora aplica la app): una corrección solo vale si la placa nueva tiene al
menos 2 lecturas propias. En la fila, `frames` guarda cuántas lecturas exactas tenía la placa
corregida; con menos de 2 se revierte. Si hay grabación de ese momento, el destino es lo que
decide la votación nueva re-ejecutada con el registro (puede ser una corrección intermedia
buena: THI375 → TMI375 sí, TMI375 → TWI375 no); si no, la placa original (`corregida_de`).

Solo ACTUALIZA filas (nunca borra), con copia de la base antes. Las fotos no se duplican ni se
borran: si existe la foto de la placa original de esa misma fila, la fila vuelve a apuntarla.

Uso (en la carpeta de NEXORA-CONTROL):
  python nexcam_reparar.py --desde 2026-12-14 --hasta 2026-12-15 [--repeticion ahora.json]   (solo muestra)
  python nexcam_reparar.py ... --aplicar                                                      (copia + cambia)
"""

import argparse
import json
from datetime import datetime
from pathlib import Path
from typing import Optional

import database as db
import nexcam_db

MIN_LECTURAS = 2
VENTANA_MS = 120_000  # un aviso de la repetición pertenece a la fila si está a menos de 2 min


def _ms(fecha: str, fin: bool = False) -> int:
    d = datetime.fromisoformat(fecha)
    if fin:
        d = d.replace(hour=23, minute=59, second=59, microsecond=999000)
    return int(d.timestamp() * 1000)


def filas_corregidas(desde: str, hasta: str) -> list:
    with db.get_connection() as conn:
        return [dict(r) for r in conn.execute(
            """SELECT id, placa, corregida_de, frames, confidence, ts, foto_placa, foto_vehiculo, en_lista, match_type
               FROM nexcam_avistamientos
               WHERE corregida_de IS NOT NULL AND ts BETWEEN ? AND ? ORDER BY ts""",
            (_ms(desde), _ms(hasta, fin=True)),
        ).fetchall()]


def destino_con_repeticion(original: str, ts: int, avisos: list) -> Optional[str]:
    """Sigue las correcciones que la votación nueva SÍ hizo desde `original` cerca de `ts`.
    None si la repetición no vio esa placa (no hay grabación de ese momento)."""
    cerca = [a for a in avisos if a.get("t") is not None and abs(a["t"] - ts) <= VENTANA_MS]
    if not any(a.get("placa") == original or a.get("reemplaza") == original for a in cerca):
        return None
    placa = original
    for a in sorted(cerca, key=lambda a: a["t"]):
        if a.get("reemplaza") == placa:
            placa = a["placa"]
    return placa


def plan(filas: list, avisos_repeticion: Optional[list] = None) -> list:
    """Qué hacer con cada fila corregida: {"id", "de", "a", "motivo"} solo las que cambian,
    más las que se quedan con su motivo (accion "queda")."""
    out = []
    for f in filas:
        actual, original = f["placa"], f["corregida_de"]
        if actual == original:
            out.append({**f, "accion": "queda", "a": actual, "motivo": "ya volvió sola a la original"})
            continue
        if (f.get("frames") or 0) >= MIN_LECTURAS:
            out.append({**f, "accion": "queda", "a": actual,
                        "motivo": f"la corrección tenía {f.get('frames')} lecturas propias"})
            continue
        destino = destino_con_repeticion(original, f["ts"], avisos_repeticion or []) or original
        motivo = f"la corrección tenía {f.get('frames') or 0} lectura(s) propia(s)"
        if destino != original:
            motivo += f"; con la grabación, la votación nueva da {destino}"
        if destino == actual:
            out.append({**f, "accion": "queda", "a": actual, "motivo": "la votación nueva da la misma placa"})
            continue
        out.append({**f, "accion": "revertir", "a": destino, "motivo": motivo})
    return out


def _foto_de(ruta: Optional[str], fila_id: int, placa: str) -> Optional[str]:
    """La foto de `placa` de esta misma fila (AAAA-MM-DD/<id>_<placa>_placa.jpg) si existe."""
    if not ruta:
        return None
    dia, nombre = ruta.split("/", 1) if "/" in ruta else ("", ruta)
    sufijo = nombre.rsplit("_", 1)[-1]  # placa.jpg / vehiculo.jpg
    candidata = f"{dia}/{fila_id}_{placa}_{sufijo}" if dia else f"{fila_id}_{placa}_{sufijo}"
    return candidata if (nexcam_db.NEXCAM_FOTOS_DIR / candidata).is_file() else None


def aplicar(cambios: list) -> int:
    """Actualiza las filas a revertir (con copia de la base antes). Devuelve cuántas cambió."""
    revertir = [c for c in cambios if c["accion"] == "revertir"]
    if not revertir:
        return 0
    db.respaldar_base("antes-revertir-reemplazos-prompt32")
    with db.get_connection() as conn:
        activas = {r[0] for r in conn.execute(
            "SELECT placa FROM vehiculos WHERE estado = 'activo' AND placa IN (%s)" % ",".join("?" * len(revertir)),
            [c["a"] for c in revertir],
        ).fetchall()}
        for c in revertir:
            en_lista = c["a"] in activas
            conn.execute(
                """UPDATE nexcam_avistamientos
                   SET placa = ?, leida = ?, en_lista = ?, match_type = ?,
                       foto_placa = COALESCE(?, foto_placa), foto_vehiculo = COALESCE(?, foto_vehiculo)
                   WHERE id = ?""",
                (c["a"], c["a"], int(en_lista), "exacta" if en_lista else None,
                 _foto_de(c.get("foto_placa"), c["id"], c["a"]), _foto_de(c.get("foto_vehiculo"), c["id"], c["a"]),
                 c["id"]),
            )
    return len(revertir)


def recontar_confusiones() -> dict:
    """Tabla aprendida recontada SIN las correcciones repetidas (misma placa, hora y teléfono):
    la app 0.6.6 mandaba la misma cola varias veces. {(leido, real): (hoy, sin_repetidas)}."""
    with db.get_connection() as conn:
        actual = {(r["leido"], r["real"]): r["n"] for r in conn.execute("SELECT leido, real, n FROM nexcam_confusiones")}
        filas = conn.execute(
            "SELECT leida, real, signo, ts, device_uuid FROM nexcam_feedback ORDER BY id").fetchall()
    vistas = set()
    nuevo: dict = {}
    for f in filas:
        clave = (f["leida"], f["real"], f["signo"], f["ts"], f["device_uuid"])
        if f["ts"] and clave in vistas:
            continue
        vistas.add(clave)
        a, b = nexcam_db.normalizar_placa(f["leida"]), nexcam_db.normalizar_placa(f["real"])
        difs = [(x, y) for x, y in zip(a, b) if x != y] if len(a) == len(b) else []
        if len(difs) != 1:
            continue
        nuevo[difs[0]] = max(0, nuevo.get(difs[0], 0) + (-1 if f["signo"] == -1 else 1))
    return {k: (actual.get(k, 0), nuevo.get(k, 0)) for k in sorted(set(actual) | set(nuevo))}


def aplicar_confusiones(tabla: dict) -> int:
    """Deja nexcam_confusiones con la cuenta sin repetidas (copia de la base antes). Solo actualiza."""
    cambian = {k: v[1] for k, v in tabla.items() if v[0] != v[1]}
    if not cambian:
        return 0
    db.respaldar_base("antes-recontar-confusiones-prompt32")
    with db.get_connection() as conn:
        for (leido, real), n in cambian.items():
            conn.execute(
                """INSERT INTO nexcam_confusiones (leido, real, n) VALUES (?, ?, ?)
                   ON CONFLICT(leido, real) DO UPDATE SET n = excluded.n""", (leido, real, n))
    return len(cambian)


def main():
    import sys
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    ap = argparse.ArgumentParser(description="Revierte correcciones de placa sin lecturas propias (Prompt 32).")
    ap.add_argument("--desde", default="2026-12-14")
    ap.add_argument("--hasta", default="2026-12-15")
    ap.add_argument("--repeticion", help="JSON de scripts/repetir-grabacion.mjs (--json) con los avisos nuevos")
    ap.add_argument("--aplicar", action="store_true")
    ap.add_argument("--confusiones", action="store_true",
                    help="muestra la tabla aprendida recontada sin las correcciones repetidas")
    ap.add_argument("--aplicar-confusiones", action="store_true", help="la deja así (con copia antes)")
    a = ap.parse_args()
    if a.confusiones or a.aplicar_confusiones:
        tabla = recontar_confusiones()
        for (leido, real), (hoy, bien) in tabla.items():
            print(f"  {leido}→{real}: hoy {hoy}, sin repetidas {bien}{'  ← cambia' if hoy != bien else ''}")
        if a.aplicar_confusiones:
            print(f"Cambiadas: {aplicar_confusiones(tabla)} (copia en respaldos/)")
        return
    avisos = json.loads(Path(a.repeticion).read_text(encoding="utf-8"))["avisos"] if a.repeticion else []
    cambios = plan(filas_corregidas(a.desde, a.hasta), avisos)
    for c in cambios:
        hora = datetime.fromtimestamp(c["ts"] / 1000).strftime("%d/%m %H:%M")
        flecha = f"{c['placa']} → {c['a']}" if c["accion"] == "revertir" else f"{c['placa']} (queda)"
        print(f"{c['id']:>6} {hora}  {flecha:<22} primera lectura {c['corregida_de']}: {c['motivo']}")
    n = sum(1 for c in cambios if c["accion"] == "revertir")
    if a.aplicar:
        print(f"Revertidas: {aplicar(cambios)} (copia en respaldos/)")
    else:
        print(f"{n} filas para revertir. Nada cambió: agrega --aplicar para hacerlo.")


if __name__ == "__main__":
    main()
