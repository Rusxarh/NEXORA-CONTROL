"""Abre Label Studio en local SIN mandar nada a internet.

Label Studio, tal como viene, manda los errores (con datos de quien lo usa) a
su servicio Sentry y estadísticas de uso. Aquí se apagan antes de arrancarlo,
porque las fotos de placas no deben salir de este PC.

Lo usa etiquetar.bat:
    python iniciar_label_studio.py start --port 8080 ...
Los argumentos pasan tal cual a "label-studio".
"""
import os
import sys

# Vacías = apagado (desde un .bat no se puede dejar una variable vacía).
for nombre in ("SENTRY_DSN", "FRONTEND_SENTRY_DSN"):
    for prefijo in ("LABEL_STUDIO_", "HEARTEX_", ""):
        os.environ[prefijo + nombre] = ""
os.environ["LABEL_STUDIO_COLLECT_ANALYTICS"] = "false"
os.environ["COLLECT_ANALYTICS"] = "false"

if __name__ == "__main__":
    from label_studio.server import main

    sys.argv = ["label-studio"] + sys.argv[1:]
    sys.exit(main())
