"""
tests/test_entrenamiento_prompt29.py
Prompt 29: fotos listas para entrenar el detector de placas.

Todo con fotos FICTICIAS generadas aquí (una placa pintada "ABC 123" sobre un
fondo gris) y la base temporal de conftest: nunca las fotos ni la base reales.
Revisa: el CSV no tiene columnas sensibles, las copias salen sin EXIF/GPS, las
originales quedan intactas, el 15 % de prueba nunca se repite en
entrenamiento, la migración es aditiva y el endpoint guarda el recuadro.
"""

import csv
import hashlib
import io
import json
import sqlite3
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pytest
from PIL import Image

import database as db
import entrenamiento
import entrenamiento_vision as vision
import nexcam_db
import usuarios

CLAVE = "clave-de-prueba-123"
DIA_CALLE = datetime(2026, 12, 5, 10, 30)  # de día, después del 03/12
DIA_PANTALLA = datetime(2026, 11, 18, 21, 0)  # pruebas a la pantalla de la PC


# --------------------------------------------------------------------- fotos ficticias

def foto_calle(texto="ABC 123", color=(0, 210, 255), x=380, y=820, ancho=260, semilla=1, ciudad="MEDELLIN"):
    """Foto 1024x1365 (como las de NEXCAM): calle gris con una placa pintada."""
    rng = np.random.default_rng(semilla)
    img = np.full((1365, 1024, 3), 110, np.uint8)
    img[:500] = (200, 190, 170)  # cielo
    img = np.clip(img.astype(int) + rng.integers(-6, 7, img.shape), 0, 255).astype(np.uint8)
    cv2.rectangle(img, (x - 120, y - 140), (x + ancho + 120, y + 260), (150, 150, 150), -1)  # carro
    alto = ancho // 2
    cv2.rectangle(img, (x, y), (x + ancho, y + alto), color, -1)
    cv2.rectangle(img, (x, y), (x + ancho, y + alto), (20, 20, 20), 3)
    _letras_angostas(img, texto, (x + int(0.07 * ancho), y + int(0.17 * alto)), int(0.86 * ancho), int(0.55 * alto))
    if ciudad:
        _letras_angostas(img, ciudad, (x + int(0.3 * ancho), y + int(0.8 * alto)), int(0.4 * ancho), int(0.1 * alto))
    return img


def _letras_angostas(img, texto, origen, ancho, alto):
    """Letras negras angostas y altas, como las de una placa (no las de Hershey, que son anchas)."""
    lienzo = np.full((120, 60 * len(texto) + 20, 3), 255, np.uint8)
    cv2.putText(lienzo, texto, (10, 100), cv2.FONT_HERSHEY_SIMPLEX, 3.0, (0, 0, 0), 9, cv2.LINE_AA)
    ys, xs = np.where(lienzo[:, :, 0] < 128)
    recorte = lienzo[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    recorte = cv2.resize(recorte, (ancho, alto), interpolation=cv2.INTER_AREA)
    x, y = origen
    zona = img[y:y + alto, x:x + ancho]
    tinta = recorte[:, :, 0] < 128
    zona[tinta] = (15, 15, 15)


def jpeg_con_gps(img_bgr) -> bytes:
    """JPEG con EXIF que incluye GPS y modelo (lo que NUNCA debe salir en el lote)."""
    im = Image.fromarray(img_bgr[:, :, ::-1])
    exif = Image.Exif()
    exif[0x0110] = "Telefono Ficticio X1"  # Model
    exif[0x8825] = {1: "N", 2: (6.0, 15.0, 0.0), 3: "W", 4: (75.0, 34.0, 0.0)}  # GPSInfo
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=90, exif=exif)
    return buf.getvalue()


def _sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


# --------------------------------------------------------------------- base temporal con lecturas

@pytest.fixture()
def base(tmp_path, monkeypatch):
    db.inicializar_db()
    nexcam_db.inicializar_nexcam_db()
    monkeypatch.setattr(entrenamiento, "CARPETA_ENTRENAMIENTO", tmp_path / "entrenamiento")
    revisadas = tmp_path / "revisadas.json"
    revisadas.write_text(json.dumps({"pantalla": []}), encoding="utf-8")
    monkeypatch.setattr(entrenamiento, "REVISADAS", revisadas)
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO nexcam_dispositivos (device_uuid, brand, model, authorized, cam_modelo) VALUES (?,?,?,?,?)",
            ("dev-ficticio", "Marca", "Ficticio", 1, "Marca Ficticio"),
        )
    return tmp_path


def agregar_lectura(placa, cuando: datetime, img_bgr, leida=None, confianza=0.9, operador="Operador Secreto",
                    lat=6.25, lng=-75.56, motivo="UBICAR DEUDOR JUAN PEREZ CC 123456"):
    ts = int(cuando.timestamp() * 1000)
    with db.get_connection() as conn:
        cur = conn.execute(
            """INSERT INTO nexcam_avistamientos (placa, leida, confidence, source, ts, device_uuid, operador, lat, lng,
                                                 motivo, en_lista)
               VALUES (?, ?, ?, 'roi', ?, 'dev-ficticio', ?, ?, ?, ?, 1)""",
            (placa, leida or placa, confianza, ts, operador, lat, lng, motivo),
        )
        aid = cur.lastrowid
    dia = cuando.strftime("%Y-%m-%d")
    carpeta = nexcam_db.NEXCAM_FOTOS_DIR / dia
    carpeta.mkdir(parents=True, exist_ok=True)
    (carpeta / f"{aid}_{placa}_vehiculo.jpg").write_bytes(jpeg_con_gps(img_bgr))
    (carpeta / f"{aid}_{placa}_placa.jpg").write_bytes(jpeg_con_gps(img_bgr[700:1000, 300:800]))
    with db.get_connection() as conn:
        conn.execute("UPDATE nexcam_avistamientos SET foto_vehiculo = ?, foto_placa = ? WHERE id = ?",
                     (f"{dia}/{aid}_{placa}_vehiculo.jpg", f"{dia}/{aid}_{placa}_placa.jpg", aid))
    return aid


# --------------------------------------------------------------------- visión clásica

def test_premarca_la_placa_pintada_y_no_la_carroceria():
    img = foto_calle()
    cajas = vision.premarcar(img)
    assert cajas, "debe encontrar la placa ficticia ABC 123"
    c = cajas[0]
    assert c["color"] == "amarilla" and not c["de_pie"]
    # El rectángulo cae sobre la placa pintada (x 380..640, y 820..950).
    assert 330 <= c["x"] <= 420 and 780 <= c["y"] <= 860
    assert 200 <= c["ancho"] <= 320


def test_placa_blanca_de_servicio_publico():
    cajas = vision.premarcar(foto_calle(texto="WDY 915", color=(245, 245, 245), semilla=3))
    assert any(c["color"] == "blanca" for c in cajas)


def test_carroceria_amarilla_sin_letras_no_se_marca():
    img = np.full((1365, 1024, 3), 110, np.uint8)
    cv2.rectangle(img, (200, 600), (800, 900), (0, 210, 255), -1)  # puerta de taxi, sin letras
    assert vision.premarcar(img) == []


def test_foto_de_modo_casco_se_endereza():
    derecha = foto_calle(semilla=5)
    # Así la guarda el modo casco: girada 90° (lo de arriba queda a la derecha).
    de_lado = cv2.rotate(derecha, cv2.ROTATE_90_CLOCKWISE)
    grados, razon = vision.orientacion(de_lado)
    assert grados == 90, razon
    assert vision.girar(de_lado, grados).shape == derecha.shape
    assert vision.orientacion(derecha)[0] == 0


def test_pantalla_con_muchas_placas_se_detecta():
    # "Google Imágenes" ficticio: cuarto oscuro, una grilla de placas y luz azul.
    img = np.full((1365, 1024, 3), 12, np.uint8)
    cv2.rectangle(img, (40, 200), (990, 1100), (200, 120, 40), -1)  # monitor azulado
    textos = ["ABC 123", "DEF 456", "GHK 789", "JKL 321", "MNP 654", "QRS 987"]
    for i, t in enumerate(textos):
        x, y = 80 + (i % 2) * 520, 260 + (i // 2) * 270
        cv2.rectangle(img, (x, y), (x + 300, y + 150), (0, 215, 255), -1)
        _letras_angostas(img, t, (x + 20, y + 25), 260, 82)
    clase, rasgos = vision.es_pantalla(img)
    assert rasgos["placas"] >= 4
    assert clase == "pantalla", rasgos
    assert vision.es_pantalla(foto_calle())[0] == "calle"


# --------------------------------------------------------------------- exportar el lote

def _exportar(base, **kw):
    return entrenamiento.exportar_lote(base=base / "entrenamiento", hoy=datetime(2026, 12, 13, 9, 0), **kw)


def test_lote_completo_sin_datos_sensibles_ni_exif(base):
    ids = [agregar_lectura(f"ABC{100 + i}", DIA_CALLE.replace(minute=i), foto_calle(f"ABC {100 + i}", semilla=i))
           for i in range(8)]
    originales = {p: _sha(p) for p in nexcam_db.NEXCAM_FOTOS_DIR.rglob("*.jpg")}

    r = _exportar(base)
    lote = Path(r["lote"])
    assert lote.name == "lote-2026-12-13"
    assert r["entrenamiento"] + r["prueba"] == 8
    for nombre in ("lecturas.csv", "tareas-label-studio.json", "configuracion-etiquetas.xml", "COMO-ETIQUETAR.md"):
        assert (lote / nombre).is_file(), nombre
    assert (base / "entrenamiento" / "etiquetar.bat").read_bytes().count(b"\r\n") > 10  # CRLF para cmd.exe
    assert (base / "entrenamiento" / "importar_label_studio.py").is_file()
    # Label Studio se abre por el lanzador que apaga Sentry/estadísticas, en el 8080.
    bat = (base / "entrenamiento" / "etiquetar.bat").read_text(encoding="utf-8")
    assert "iniciar_label_studio.py" in bat and "--port 8080" in bat and "--port 8000" not in bat
    lanzador = (base / "entrenamiento" / "iniciar_label_studio.py").read_text(encoding="utf-8")
    assert 'os.environ[prefijo + nombre] = ""' in lanzador and "COLLECT_ANALYTICS" in lanzador

    # Originales intactas (solo se copian).
    assert {p: _sha(p) for p in nexcam_db.NEXCAM_FOTOS_DIR.rglob("*.jpg")} == originales

    # CSV: columnas permitidas y ningún dato sensible.
    texto = (lote / "lecturas.csv").read_text(encoding="utf-8-sig")
    filas = list(csv.DictReader(io.StringIO(texto)))
    assert list(filas[0].keys()) == entrenamiento.COLUMNAS_CSV
    assert not ({c.lower() for c in filas[0].keys()} & entrenamiento.COLUMNAS_PROHIBIDAS)
    for prohibido in ("Operador Secreto", "JUAN PEREZ", "123456", "6.25", "-75.56", "dev-ficticio"):
        assert prohibido not in texto, prohibido
    assert all(f["dia_noche"] == "dia" and f["telefono"] == "Marca Ficticio" for f in filas)

    # Imágenes: nombre neutro (hash), sin EXIF ni GPS, sin el número de lectura ni la placa.
    for f in filas:
        ruta = lote / f["archivo"]
        assert ruta.is_file()
        nombre = ruta.stem
        assert len(nombre) == 20 and all(ch in "0123456789abcdef" for ch in nombre)
        assert not any(str(i) == nombre for i in ids) and "ABC" not in nombre
        datos = ruta.read_bytes()
        assert b"Exif" not in datos and b"Ficticio" not in datos
        assert len(Image.open(ruta).getexif()) == 0

    # Pascal VOC por foto, con la placa pre-marcada dentro de la imagen.
    premarcadas = 0
    for f in filas:
        xml = lote / f["archivo"].replace("/images/", "/Annotations/").replace(".jpg", ".xml")
        raiz = ET.parse(xml).getroot()
        w, h = int(raiz.findtext("size/width")), int(raiz.findtext("size/height"))
        for obj in raiz.findall("object"):
            assert obj.findtext("name") == "placa"
            x0, y0 = int(obj.findtext("bndbox/xmin")), int(obj.findtext("bndbox/ymin"))
            x1, y1 = int(obj.findtext("bndbox/xmax")), int(obj.findtext("bndbox/ymax"))
            assert 0 <= x0 < x1 <= w and 0 <= y0 < y1 <= h
        premarcadas += bool(raiz.findall("object"))
    assert premarcadas == r["premarcadas"] >= 6

    # Label Studio: archivos locales y pre-marcas en %.
    tareas = json.loads((lote / "tareas-label-studio.json").read_text(encoding="utf-8"))
    assert len(tareas) == 8
    for t in tareas:
        assert t["data"]["image"].startswith("/data/local-files/?d=lote-2026-12-13/")
        for pred in t.get("predictions", []):
            for res in pred["result"]:
                v = res["value"]
                assert 0 <= v["x"] <= 100 and 0 <= v["y"] <= 100 and v["rectanglelabels"] == ["placa"]
    config = (lote / "configuracion-etiquetas.xml").read_text(encoding="utf-8")
    assert 'value="placa"' in config and 'value="placa_pintada"' in config


def test_prueba_nunca_se_repite_en_entrenamiento(base):
    # Misma placa en días distintos (no casi-duplicadas): siempre en el mismo conjunto.
    for i in range(30):
        placa = f"KLM{200 + i % 12}"
        agregar_lectura(placa, DIA_CALLE.replace(day=5 + i % 3, hour=8 + i // 3), foto_calle(f"KLM {200 + i % 12}", semilla=i))
    lote = Path(_exportar(base)["lote"])
    filas = list(csv.DictReader(open(lote / "lecturas.csv", encoding="utf-8-sig")))
    en_prueba = {f["placa_leida"] for f in filas if f["conjunto"] == "prueba"}
    en_entreno = {f["placa_leida"] for f in filas if f["conjunto"] == "entrenamiento"}
    assert not (en_prueba & en_entreno)
    nombres_prueba = {p.name for p in (lote / "prueba" / "images").iterdir()}
    nombres_entreno = {p.name for p in (lote / "entrenamiento" / "images").iterdir()}
    assert not (nombres_prueba & nombres_entreno)


def test_fraccion_de_prueba_cerca_del_15_por_ciento():
    placas = [f"{a}{b}{c}{n:03d}" for a in "ABCDEFG" for b in "HJKLM" for c in "NPRS" for n in range(0, 1000, 37)]
    fraccion = sum(entrenamiento.es_de_prueba(p) for p in placas) / len(placas)
    assert 0.12 <= fraccion <= 0.18, fraccion


def test_se_excluyen_pruebas_a_la_pantalla_revisadas_y_casi_duplicadas(base):
    agregar_lectura("NOV111", DIA_PANTALLA, foto_calle("NOV 111"))  # 18/11: pruebas a la pantalla
    revisada = agregar_lectura("PAN222", DIA_CALLE, foto_calle("PAN 222", semilla=2))
    entrenamiento.REVISADAS.write_text(json.dumps({"pantalla": [revisada]}), encoding="utf-8")
    # Ráfaga: la misma placa 4 veces en 6 segundos → quedan 2 (las de más confianza).
    for k, conf in enumerate((0.70, 0.95, 0.80, 0.90)):
        agregar_lectura("RAF333", DIA_CALLE.replace(minute=40, second=k * 2), foto_calle("RAF 333", semilla=10 + k),
                        confianza=conf)
    r = _exportar(base)
    filas = list(csv.DictReader(open(Path(r["lote"]) / "lecturas.csv", encoding="utf-8-sig")))
    placas = [f["placa_leida"] for f in filas]
    assert "NOV111" not in placas and "PAN222" not in placas
    assert placas.count("RAF333") == 2
    assert sorted(float(f["confianza"]) for f in filas if f["placa_leida"] == "RAF333") == [0.9, 0.95]
    assert r["pantalla_revisada_a_ojo"] == 1 and r["casi_duplicadas"] == 2


def test_limite_de_fotos_mezcla_dia_y_noche(base):
    for i in range(10):
        cuando = DIA_CALLE.replace(hour=10 if i % 2 else 21, minute=i)
        agregar_lectura(f"LIM{300 + i}", cuando, foto_calle(f"LIM {300 + i}", semilla=20 + i))
    r = _exportar(base, n_max=4)
    filas = list(csv.DictReader(open(Path(r["lote"]) / "lecturas.csv", encoding="utf-8-sig")))
    assert len(filas) == 4 and r["fuera_por_limite"] == 6
    assert {f["dia_noche"] for f in filas} == {"dia", "noche"}


def test_lote_nuevo_no_sobrescribe_el_anterior(base):
    agregar_lectura("UNO111", DIA_CALLE, foto_calle("UNO 111"))
    a = _exportar(base)["lote"]
    b = _exportar(base)["lote"]
    assert a != b and Path(a).is_dir() and Path(b).name == "lote-2026-12-13-2"


def test_recuadro_del_telefono_manda_sobre_la_premarca(base):
    aid = agregar_lectura("REC444", DIA_CALLE, foto_calle("REC 444", semilla=4))
    with db.get_connection() as conn:
        conn.execute("UPDATE nexcam_avistamientos SET placa_x=?, placa_y=?, placa_ancho=?, placa_alto=? WHERE id=?",
                     (381, 821, 258, 128, aid))
    r = _exportar(base)
    filas = list(csv.DictReader(open(Path(r["lote"]) / "lecturas.csv", encoding="utf-8-sig")))
    assert filas[0]["recuadro_del_telefono"] == "si" and r["con_recuadro_del_telefono"] == 1
    xml = Path(r["lote"]) / filas[0]["archivo"].replace("/images/", "/Annotations/").replace(".jpg", ".xml")
    cajas = ET.parse(xml).getroot().findall("object")
    assert len(cajas) == 1
    assert cajas[0].findtext("bndbox/xmin") == "381" and cajas[0].findtext("bndbox/xmax") == str(381 + 258)


def test_inventario_cuenta_sin_escribir(base):
    agregar_lectura("INV111", DIA_CALLE, foto_calle("INV 111"))
    agregar_lectura("NOV222", DIA_PANTALLA, foto_calle("NOV 222"))
    inv = entrenamiento.inventario()
    assert inv["con_foto_vehiculo"] == 2 and inv["fotos_calle"] == 1 and inv["fotos_pruebas_pantalla"] == 1
    assert inv["archivos_vehiculo"] == 2 and inv["guarda_recuadro"] is True
    assert inv["telefonos"][0]["telefono"] == "Marca Ficticio"


# --------------------------------------------------------------------- migración y endpoint

def test_migracion_aditiva_conserva_las_lecturas_y_respalda(tmp_path):
    # Base "vieja": nexcam_avistamientos sin las columnas del Prompt 29, con una lectura.
    db.inicializar_db()
    with db.get_connection() as conn:
        conn.executescript(nexcam_db.SCHEMA_NEXCAM_SQL)
        conn.execute("INSERT INTO nexcam_avistamientos (placa, leida, ts) VALUES ('OLD123', 'OLD123', 1)")
    cols_antes = {r[1] for r in sqlite3.connect(db.DB_PATH).execute("PRAGMA table_info(nexcam_avistamientos)")}
    assert "placa_ancho" not in cols_antes
    for f in db.carpeta_respaldos().glob("*prompt29*"):
        f.unlink()

    nexcam_db.inicializar_nexcam_db()
    con = sqlite3.connect(db.DB_PATH)
    cols = {r[1] for r in con.execute("PRAGMA table_info(nexcam_avistamientos)")}
    assert cols_antes <= cols  # nada se quitó
    assert set(nexcam_db.COLUMNAS_RECUADRO) <= cols
    assert con.execute("SELECT placa, placa_ancho FROM nexcam_avistamientos").fetchall() == [("OLD123", None)]
    assert list(db.carpeta_respaldos().glob("*antes-recuadro-placa-prompt29*"))
    # Segunda vez: no hace nada (ni otra copia).
    n = len(list(db.carpeta_respaldos().glob("*prompt29*")))
    nexcam_db.inicializar_nexcam_db()
    assert len(list(db.carpeta_respaldos().glob("*prompt29*"))) == n


def test_datos_de_foto_valida_y_descarta_lo_raro():
    assert nexcam_db.datos_de_foto({"placaRecuadro": {"x": 10, "y": 20, "ancho": 120, "alto": 60},
                                    "rotacion": 90, "zoom": 2}) == {
        "placa_x": 10, "placa_y": 20, "placa_ancho": 120, "placa_alto": 60, "foto_rotacion": 90, "zoom": 2.0}
    assert nexcam_db.datos_de_foto({"placaRecuadro": {"x": -1, "y": 0, "ancho": 5, "alto": 5}, "rotacion": 45,
                                    "zoom": 50}) == {}
    assert nexcam_db.datos_de_foto({}) == {}


def _crear_usuario(nombre, rol, username):
    uid = db.crear_usuario(db.telegram_id_provisional(), nombre, rol, username=username,
                           password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def test_endpoint_guarda_recuadro_giro_y_zoom(cliente):
    _crear_usuario("Admin Diez", "Admin", "admin.p29")
    cliente.post("/api/device/register", json={"device_uuid": "dev-p29", "brand": "Prueba"})
    nexcam_db.autorizar_dispositivo("dev-p29")
    token = cliente.post("/api/auth/login", json={"username": "admin.p29", "password": CLAVE,
                                                  "device_uuid": "dev-p29"}).json()["token"]
    r = cliente.post(
        "/api/detections/upload",
        headers={"Authorization": f"Bearer {token}", "X-Device-UUID": "dev-p29"},
        json={"placa": "BCD234", "leida": "BCD234", "confidence": 0.97, "source": "roi",
              "ts": int(datetime.now().timestamp() * 1000),
              "placaRecuadro": {"x": 100, "y": 200, "ancho": 160, "alto": 80}, "rotacion": 90, "zoom": 2},
    )
    assert r.status_code == 200
    with db.get_connection() as conn:
        fila = dict(conn.execute("SELECT placa_x, placa_y, placa_ancho, placa_alto, foto_rotacion, zoom "
                                 "FROM nexcam_avistamientos WHERE id = ?", (r.json()["id"],)).fetchone())
    assert fila == {"placa_x": 100, "placa_y": 200, "placa_ancho": 160, "placa_alto": 80, "foto_rotacion": 90,
                    "zoom": 2.0}
    # Un teléfono viejo (sin esos datos) sigue funcionando igual.
    r2 = cliente.post(
        "/api/detections/upload",
        headers={"Authorization": f"Bearer {token}", "X-Device-UUID": "dev-p29"},
        json={"placa": "BCD235", "leida": "BCD235", "confidence": 0.9, "source": "roi",
              "ts": int(datetime.now().timestamp() * 1000)},
    )
    assert r2.status_code == 200


def test_pestana_entrenar_solo_admin_y_boton(cliente, tmp_path, monkeypatch):
    monkeypatch.setattr(entrenamiento, "CARPETA_ENTRENAMIENTO", tmp_path / "entrenamiento")
    _crear_usuario("Admin Once", "Admin", "admin.p29b")
    _crear_usuario("Oper Once", "Operador", "oper.p29b")
    # La web es solo para Admin: un operador ni siquiera entra.
    cliente.post("/login", data={"username": "oper.p29b", "password": CLAVE}, follow_redirects=False)
    assert cliente.get("/nexcam?tab=entrenar", follow_redirects=False).status_code != 200
    r = cliente.post("/nexcam/entrenamiento/exportar", data={"n_max": 5}, follow_redirects=False)
    assert "tab=entrenar" not in r.headers.get("location", "")
    assert entrenamiento.estado_exportacion()["en_marcha"] is False
    assert not (tmp_path / "entrenamiento").exists()
    cliente.cookies.clear()
    assert cliente.post("/login", data={"username": "admin.p29b", "password": CLAVE},
                        follow_redirects=False).status_code == 303
    html = cliente.get("/nexcam?tab=entrenar").text
    assert "Exportar fotos para entrenar" in html and "Lo que hay hoy" in html
