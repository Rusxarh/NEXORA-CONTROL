# Cómo etiquetar las placas ({{LOTE}})

Estas fotos son copias de las que NEXCAM mandó a NEXORA: sin GPS, sin datos de la
cámara y con un nombre que no dice nada. Las originales no se tocaron.

## Qué hay en esta carpeta

| Carpeta o archivo | Para qué |
|---|---|
| `entrenamiento\images` y `entrenamiento\Annotations` | Fotos para entrenar y sus rectángulos (Pascal VOC). |
| `prueba\images` y `prueba\Annotations` | El 15 % que **nunca** se usa para entrenar: sirve para comparar modelos con honestidad. Se elige por placa: una placa de prueba nunca aparece en entrenamiento. |
| `revisar\` | Fotos que parecen de una pantalla. Míralas: si son de la calle, muévelas a `entrenamiento\images` junto con su `.xml` de `Annotations`. Si son de una pantalla, bórralas de aquí (el original sigue en NEXORA). |
| `lecturas.csv` | Una fila por foto: placa leída, corrección, confianza, teléfono, fecha, día o noche, giro aplicado y cuántas pre-marcas trae. |
| `tareas-label-studio.json` | Lo que se importa a Label Studio (fotos + pre-marcas). |
| `configuracion-etiquetas.xml` | Las dos etiquetas: `placa` y `placa_pintada`. |

## Abrir Label Studio

1. Abre `Documents\NEXORA\entrenamiento\etiquetar.bat` con doble clic.
   - La primera vez instala Label Studio (unos minutos, baja ~400 MB, necesita
     internet esa vez). Queda todo dentro de `entrenamiento\`: `.venv-labelstudio`
     (Label Studio), `.python-uv` (un Python 3.12 solo para él), `.venv-uv` y
     `.cache-uv` (el instalador y sus descargas; `.cache-uv` se puede borrar después).
     No toca el Python de NEXORA.
   - Label Studio arranca con el envío de errores y estadísticas a internet
     APAGADO: las fotos no salen del PC.
   - Se abre el navegador en http://localhost:8080. El usuario y la clave salen en la
     ventana negra y quedan en `.labelstudio-acceso.txt`.
2. Entra al proyecto **Placas {{LOTE}}**. Las pre-marcas aparecen como rectángulos
   amarillos (son una ayuda hecha sin inteligencia artificial: corrígelas).

## Reglas para marcar

- **Un rectángulo por cada placa visible y legible** de la foto, no solo la que leyó
  NEXCAM. Aunque esté de lado o inclinada.
- Clase **`placa`**: placas amarillas (particulares) y blancas (taxis, buses).
- Clase **`placa_pintada`**: la placa pintada en la puerta o el costado de un taxi o una
  buseta.
- **No marques** placas que no puedas leer (muy lejos, borrosas, tapadas).
- El rectángulo **ajustado al borde de la placa**: sin dejar aire, sin cortar la placa.
  Incluye la ciudad de abajo si está dentro del borde.
- Si una pre-marca no es una placa (una rejilla, un letrero), **bórrala**. Si le falta
  una placa, dibújala (tecla `1` = placa, `2` = placa pintada).
- Cuando termines una foto, **Submit**. Si una foto no sirve (borrosa, sin placas),
  márcala sin rectángulos y Submit igual.

## Exportar lo etiquetado

1. En el proyecto: **Export** → **Pascal VOC XML** → descarga el `.zip`.
2. Guárdalo en esta carpeta del lote como `etiquetas-label-studio.zip`. Ese zip es el que
   se usa para entrenar (el próximo paso, aparte).

## Si el proyecto no se creó solo

1. **Create Project** → nombre `Placas {{LOTE}}`.
2. **Labeling Setup** → **Custom template** → pega el contenido de
   `configuracion-etiquetas.xml` → Save.
3. **Settings** → **Cloud Storage** → **Add Source Storage** → tipo **Local files** →
   ruta absoluta de esta carpeta (`...\entrenamiento\{{LOTE}}`) → Add (no toques
   "Sync").
4. **Import** → sube `tareas-label-studio.json` → Import.
