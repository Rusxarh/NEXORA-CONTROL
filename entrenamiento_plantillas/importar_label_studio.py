"""
importar_label_studio.py — lo llama etiquetar.bat (NEXORA, Prompt 29).

Espera a que Label Studio (http://localhost:8080) responda y, si el lote más
reciente todavía no tiene proyecto, lo crea con las dos etiquetas (placa,
placa_pintada), conecta la carpeta del lote como "almacenamiento local" (sin
sincronizar: así Label Studio puede mostrar las fotos) e importa
tareas-label-studio.json con las pre-marcas. Solo usa la biblioteca estándar.

Uso: python importar_label_studio.py --raiz <carpeta entrenamiento> --token <token> [--lote lote-AAAA-MM-DD]
"""

import argparse
import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

URL = "http://localhost:8080"


def pedir(metodo, ruta, token, datos=None, espera=30):
    cuerpo = None if datos is None else json.dumps(datos).encode("utf-8")
    req = urllib.request.Request(URL + ruta, data=cuerpo, method=metodo)
    req.add_header("Authorization", f"Token {token}")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=espera) as r:
        texto = r.read().decode("utf-8") or "null"
    return json.loads(texto)


def esperar(segundos=240):
    fin = time.time() + segundos
    while time.time() < fin:
        try:
            with urllib.request.urlopen(URL + "/health", timeout=5) as r:
                if r.status == 200:
                    return True
        except (urllib.error.URLError, OSError):
            pass
        time.sleep(3)
    return False


def lote_mas_reciente(raiz: Path, nombre=None):
    if nombre:
        return raiz / nombre
    lotes = sorted((p for p in raiz.glob("lote-*") if (p / "tareas-label-studio.json").exists()),
                   key=lambda p: p.stat().st_mtime)
    return lotes[-1] if lotes else None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--raiz", required=True)
    ap.add_argument("--token", required=True)
    ap.add_argument("--lote", default=None)
    a = ap.parse_args()
    raiz = Path(a.raiz).resolve()
    lote = lote_mas_reciente(raiz, a.lote)
    if lote is None:
        print("No hay ningún lote todavía: en NEXORA → NEXCAM → 🎯 Entrenar, toca 'Exportar fotos para entrenar'.")
        return 1
    print(f"Esperando a Label Studio (la primera vez tarda más)...")
    if not esperar():
        print("Label Studio no respondió en 4 minutos. Mira la ventana 'Label Studio' por si muestra un error.")
        return 1
    titulo = f"Placas {lote.name}"
    try:
        proyectos = pedir("GET", "/api/projects?page_size=200", a.token)
        lista = proyectos.get("results", proyectos) if isinstance(proyectos, dict) else proyectos
        if any(p.get("title") == titulo for p in lista):
            print(f"El proyecto '{titulo}' ya existe: ábrelo en Label Studio.")
            return 0
        config = (lote / "configuracion-etiquetas.xml").read_text(encoding="utf-8")
        proyecto = pedir("POST", "/api/projects", a.token, {
            "title": titulo,
            "description": "Fotos de NEXCAM para entrenar el detector de placas. Ver COMO-ETIQUETAR.md en el lote.",
            "label_config": config,
            "show_collab_predictions": True,
        })
        pid = proyecto["id"]
        # Sin esto Label Studio no muestra las fotos (solo sirve carpetas conectadas).
        pedir("POST", "/api/storages/localfiles", a.token, {
            "project": pid, "title": lote.name, "path": str(lote),
            "regex_filter": r".*\.jpg", "use_blob_urls": False,
        })
        tareas = json.loads((lote / "tareas-label-studio.json").read_text(encoding="utf-8"))
        pedir("POST", f"/api/projects/{pid}/import", a.token, tareas, espera=300)
        print(f"Listo: proyecto '{titulo}' con {len(tareas)} fotos y sus pre-marcas.")
        return 0
    except urllib.error.HTTPError as e:
        detalle = e.read().decode("utf-8", "replace")[:400]
        print(f"Label Studio respondió {e.code}: {detalle}")
    except (urllib.error.URLError, OSError, KeyError, ValueError) as e:
        print(f"No se pudo crear el proyecto automáticamente: {e}")
    print("Hazlo a mano en 4 pasos: ver COMO-ETIQUETAR.md, sección 'Si el proyecto no se creó solo'.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
