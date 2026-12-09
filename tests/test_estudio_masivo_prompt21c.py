"""
tests/test_estudio_masivo_prompt21c.py
Prompt 21c punto 2 (= Prompt 10 completo): estudio masivo con RGM,
JUDICIAL o RGM + JUDICIAL. Portales SIMULADOS (nunca RGM ni Rama Judicial
reales), reloj simulado, Telegram falso. Base TEMPORAL (conftest); una
prueba que no la use falla antes de escribir.
"""

import io
import json
import pathlib
import random
from datetime import datetime, timedelta

import pytest

import database as db
import estudio_masivo as em
import nexcam_api
import nexcam_telegram
import rgm_cola
import usuarios

CLAVE = "clave-de-prueba-123"
T0 = 1_800_000_000.0  # reloj simulado (segundos)


@pytest.fixture(autouse=True)
def _nunca_la_base_real(request):
    if "cliente" not in request.fixturenames:
        original = db.DB_PATH
        db.DB_PATH = pathlib.Path("Z:/prueba_sin_base/no_existe.db")
        yield
        db.DB_PATH = original
    else:
        yield


@pytest.fixture
def eventos(cliente, monkeypatch):
    """Todo lo que se emitiría (SSE/Telegram) queda en esta lista."""
    lista = []
    monkeypatch.setattr(nexcam_api, "broadcast", lambda evento, payload: lista.append((evento, payload)))
    return lista


def _admin(username="admin.em"):
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin EM", "Admin", username=username,
                           password_hash=usuarios.hash_password(CLAVE))
    return db.obtener_usuario_por_id(uid)


def _hace(dias: float) -> str:
    return (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")


def _cargar(placas, dias=10):
    db.aplicar_carga_masiva([{"placa": p, "fecha_ingreso_original": _hace(dias + i)} for i, p in enumerate(placas)],
                            1, registrar_auditoria_individual=False)


def _snapshot(placa, fuente, datos, dias=0.0):
    with db.get_connection() as conn:
        conn.execute("INSERT INTO snapshots_placa (placa, fuente, datos, creado_en) VALUES (?, ?, ?, ?)",
                     (placa, fuente, json.dumps(datos), _hace(dias)))
    em.actualizar_resumen(placa)


RGM_OK = {"estado": "OK", "deudor_garante": {"nombre": "JUAN PEREZ", "documento": "79111222"},
          "acreedor": {"razon_social": "BANCO FINANDINA S.A. BIC"}, "vehiculo": {"marca": "MAZDA"}}
JUDICIAL_OK = {"nombre_consultado": "JUAN PEREZ", "procesos": [
    {"radicado": "11001400300120260012300", "id_proceso": 1, "despacho": "JUZGADO 1 CIVIL", "departamento": "BOGOTA",
     "fecha_ultima_actuacion": "2026-11-01", "sujetos": [{"rol": "Demandante", "nombre": "BANCO FINANDINA SA"}]},
    {"radicado": "05001400300120250000100", "id_proceso": 2, "despacho": "JUZGADO 2", "departamento": "ANTIOQUIA",
     "sujetos": [{"rol": "Demandante", "nombre": "OTRA PERSONA"}]},
]}


def _portal_atiende(errores=False):
    """Portales simulados: atiende TODO lo pendiente de rgm_cola (RGM como
    el Connector, Judicial como el hilo directo). Devuelve cuántos atendió."""
    n = 0
    while True:
        item = db.reservar_siguiente_item_rgm()
        if item is None:
            return n
        n += 1
        if errores:
            rgm_cola.marcar_error(item["id"], "El portal no responde")
        elif item["alcance"] == "RGM":
            rgm_cola.completar_item(item["id"], {"rgm": RGM_OK, "judicial": None})
        else:
            rgm_cola.completar_item(item["id"], {"rgm": None, "judicial": JUDICIAL_OK})


def _correr(ahora, pasos=200, errores=False, azar=None):
    """Avanza el estudio con el reloj simulado: atiende portales, da pasos
    y salta el reloj hasta la siguiente salida. Devuelve la hora final."""
    azar = azar or random.Random(7)
    for _ in range(pasos):
        e = em.estudio_activo()
        if not e or e["estado"] != "EN_PROGRESO":
            break
        _portal_atiende(errores)
        if not em.paso(ahora, azar):
            e = em.estudio_activo()
            if e and e["proximo_en"]:
                ahora = max(ahora + 1, e["proximo_en"])
            else:
                ahora += 1
    return ahora


# --------------------------------------------------------------------------- prioridad

def test_estudio_va_detras_de_la_camara_y_telegram(cliente):
    admin = _admin()
    _cargar(["EST001", "CAM001", "TEL001"])
    id_est = db.crear_item_rgm_cola("EST001", "RGM", "estudio", admin["id"], estudio_id=1)
    id_cam = db.crear_item_rgm_cola("CAM001", "RGM", "camara", admin["id"])
    id_tel = db.crear_item_rgm_cola("TEL001", "RGM", "telegram", admin["id"])
    assert [db.reservar_siguiente_item_rgm()["id"] for _ in range(3)] == [id_tel, id_cam, id_est]
    item = db.obtener_item_rgm(id_est)
    assert item["prioridad"] == db.PRIORIDAD_ESTUDIO > db.PRIORIDAD_AUTOMATICA
    assert item["estudio_id"] == 1


# --------------------------------------------------------------------------- judicial espera RGM

def test_judicial_sin_rgm_hace_primero_el_rgm_y_lo_dice(cliente, eventos):
    admin = _admin()
    _cargar(["JUD001"])
    r = em.iniciar(["JUD001"], "JUDICIAL", admin["id"], ahora=T0)
    assert "primero se consulta su RGM" in r["mensaje"]
    assert em.paso(T0)
    cola = db.listar_ultimos_items_rgm()
    assert [(c["alcance"], c["encadenar_judicial"]) for c in cola] == [("RGM", 1)]

    item_rgm = db.reservar_siguiente_item_rgm()
    rgm_cola.completar_item(item_rgm["id"], {"rgm": RGM_OK, "judicial": None})
    assert not em.paso(T0 + 1)  # sigue esperando: ahora al Judicial encadenado
    judicial = [c for c in db.listar_ultimos_items_rgm() if c["alcance"] == "JUDICIAL"]
    assert len(judicial) == 1 and judicial[0]["estudio_id"] == r["estudio_id"]
    assert judicial[0]["prioridad"] == db.PRIORIDAD_ESTUDIO

    rgm_cola.completar_item(db.reservar_siguiente_item_rgm()["id"], {"rgm": None, "judicial": JUDICIAL_OK})
    assert em.paso(T0 + 2)
    e = db.obtener_estudio(r["estudio_id"])
    assert e["estado"] == "COMPLETADO" and e["procesadas"] == 1 and e["con_error"] == 0


def test_rgm_mas_judicial_completo(cliente, eventos):
    admin = _admin()
    _cargar(["COM001", "COM002"])
    r = em.iniciar(["COM001", "COM002"], "COMPLETO", admin["id"], ahora=T0)
    _correr(T0)
    e = db.obtener_estudio(r["estudio_id"])
    assert e["estado"] == "COMPLETADO" and e["procesadas"] == 2
    for placa in ("COM001", "COM002"):
        assert db.obtener_ultimo_snapshot_por_fuente(placa, "RGM")
        assert db.obtener_ultimo_snapshot_por_fuente(placa, "JUDICIAL")
    assert em.progreso(r["estudio_id"])["con_financiera"] == 2


# --------------------------------------------------------------------------- recientes

def test_recientes_se_omiten_salvo_la_casilla(cliente, eventos):
    admin = _admin()
    _cargar(["REC001", "REC002", "VIE001"])
    _snapshot("REC001", "RGM", RGM_OK, dias=2)
    _snapshot("REC002", "RGM", RGM_OK, dias=6)
    _snapshot("VIE001", "RGM", RGM_OK, dias=9)
    revision = em.revisar_antes_de_iniciar(["REC001", "REC002", "VIE001"], "RGM")
    assert revision["n_recientes"] == 2

    r = em.iniciar(["REC001", "REC002", "VIE001"], "RGM", admin["id"], ahora=T0)
    assert r["total"] == 1 and r["omitidas"] == 2
    assert "2 ya tienen datos recientes, se omiten" in r["mensaje"]
    em.cancelar(r["estudio_id"], admin["id"])

    r2 = em.iniciar(["REC001", "REC002", "VIE001"], "RGM", admin["id"], incluir_recientes=True, ahora=T0)
    assert r2["total"] == 3 and r2["omitidas"] == 0


# --------------------------------------------------------------------------- pausar / reanudar / cancelar

def test_pausar_reanudar_y_cancelar(cliente, eventos):
    admin = _admin()
    _cargar([f"PRC{i:03d}" for i in range(5)])
    r = em.iniciar([f"PRC{i:03d}" for i in range(5)], "RGM", admin["id"], ahora=T0)
    eid = r["estudio_id"]
    assert em.paso(T0)  # encola la primera
    em.pausar(eid, admin["id"])
    _portal_atiende()
    assert not em.paso(T0 + 100)  # pausado: no avanza
    assert db.obtener_estudio(eid)["procesadas"] == 0

    em.reanudar(eid, admin["id"], ahora=T0 + 100)
    assert em.paso(T0 + 100)  # cierra la primera
    assert db.obtener_estudio(eid)["procesadas"] == 1

    ahora = db.obtener_estudio(eid)["proximo_en"]
    assert em.paso(ahora)  # encola la segunda
    em.cancelar(eid, admin["id"])
    e = db.obtener_estudio(eid)
    assert e["estado"] == "CANCELADO"
    pendientes_estudio = [c for c in db.listar_ultimos_items_rgm() if c["estudio_id"] == eid and c["estado"] == "PENDIENTE"]
    assert pendientes_estudio == []  # la que esperaba turno se retiró
    assert not em.paso(ahora + 999)
    assert em.estudio_activo() is None


def test_tres_errores_seguidos_pausan_solo(cliente, eventos):
    admin = _admin()
    placas = [f"ERR{i:03d}" for i in range(6)]
    _cargar(placas)
    r = em.iniciar(placas, "RGM", admin["id"], ahora=T0)
    _correr(T0, errores=True)
    e = db.obtener_estudio(r["estudio_id"])
    assert e["estado"] == "PAUSADO"
    assert e["motivo_pausa"] == "Pausado: el portal no responde"
    assert e["con_error"] == 3 and e["procesadas"] == 3
    assert em.progreso(r["estudio_id"])["texto"] == "Pausado: el portal no responde"
    # Con error en las tarjetas.
    assert em.contar(em.filtros_desde())["con_error"] == 3


# --------------------------------------------------------------------------- ritmo con reloj simulado

def test_espera_30_a_60_entre_placas_y_pausa_entre_lotes(cliente, eventos):
    admin = _admin()
    placas = [f"RIT{i:03d}" for i in range(12)]
    _cargar(placas)
    r = em.iniciar(placas, "RGM", admin["id"], lote=10, pausa_min=2, ahora=T0)
    eid = r["estudio_id"]
    azar = random.Random(3)
    ahora = T0
    esperas = []
    for _ in range(12):
        assert em.paso(ahora, azar)          # sale la placa
        _portal_atiende()
        assert em.paso(ahora + 5, azar)      # termina 5 s después
        e = db.obtener_estudio(eid)
        if e["estado"] == "COMPLETADO":
            break
        esperas.append(e["proximo_en"] - (ahora + 5))
        assert not em.paso(e["proximo_en"] - 0.5, azar)  # antes de tiempo no sale nada
        ahora = e["proximo_en"]
    # 9 esperas entre placas del lote 1, la pausa de 2 min, 1 espera en el lote 2.
    assert len(esperas) == 11
    assert all(30 <= s <= 60 for i, s in enumerate(esperas) if i != 9)
    assert esperas[9] == 120
    assert db.obtener_estudio(eid)["estado"] == "COMPLETADO"


def test_texto_del_progreso(cliente, eventos):
    admin = _admin()
    placas = [f"TXT{i:03d}" for i in range(22)]
    _cargar(placas)
    r = em.iniciar(placas, "RGM", admin["id"], ahora=T0)
    eid = r["estudio_id"]
    ahora = T0
    for _ in range(7):
        em.paso(ahora, random.Random(1))
        _portal_atiende()
        em.paso(ahora + 1, random.Random(1))
        ahora = db.obtener_estudio(eid)["proximo_en"]
    p = em.progreso(eid, ahora=ahora - 42)
    assert p["texto"] == "Lote 1 de 2 · placa 7 de 20 · siguiente placa en 0:42"
    assert p["resumen"].startswith("7 de 22 · quedan ~")


# --------------------------------------------------------------------------- cifras, tarjetas, filtros

def test_tarjetas_y_cifras_contra_snapshots(cliente, eventos):
    _admin()
    _cargar(["TAR001", "TAR002", "TAR003", "TAR004", "TAR005"])
    _snapshot("TAR001", "RGM", RGM_OK)
    _snapshot("TAR002", "RGM", RGM_OK)
    _snapshot("TAR002", "JUDICIAL", JUDICIAL_OK)
    _snapshot("TAR003", "RGM", {**RGM_OK, "acreedor": {"razon_social": "OTRO BANCO"}})
    _snapshot("TAR003", "JUDICIAL", JUDICIAL_OK)
    em.actualizar_resumen("TAR004", error="El portal no responde")
    c = em.contar(em.filtros_desde())
    assert c["total"] == 5
    assert c["con_rgm"] == 3 and c["sin_rgm"] == 2
    assert c["con_rgm_sin_judicial"] == 1
    assert c["financiera"] == 1          # solo TAR002: el demandante es su acreedor
    assert c["con_error"] == 1
    assert c["revisadas"] == 3
    filas, total = em.listar(em.filtros_desde(tarjeta="financiera"))
    assert [f["placa"] for f in filas] == ["TAR002"] and total == 1
    assert filas[0]["procesos"] == 2 and filas[0]["procesos_financiera"] == 1
    filas, _ = em.listar(em.filtros_desde(tarjeta="sin_rgm"))
    assert sorted(f["placa"] for f in filas) == ["TAR004", "TAR005"]
    assert {f["placa"]: f["estado_icono"] for f in filas} == {"TAR004": "✗", "TAR005": "⏳"}
    # Un resultado nuevo borra el error.
    _snapshot("TAR004", "RGM", RGM_OK)
    assert em.contar(em.filtros_desde())["con_error"] == 0


def test_toda_la_base_anio_orden_grado_y_sin_revisar(cliente, eventos):
    admin = _admin()
    db.aplicar_carga_masiva([{"placa": "ANI021", "fecha_ingreso_original": "2021-03-01 10:00:00"},
                             {"placa": "ANI024", "fecha_ingreso_original": "2024-05-01 10:00:00"},
                             {"placa": "ANI026", "fecha_ingreso_original": _hace(5)}],
                            None, registrar_auditoria_individual=False)
    filas, total = em.listar(em.filtros_desde())
    assert total == 3 and [f["placa"] for f in filas] == ["ANI026", "ANI024", "ANI021"]
    filas, _ = em.listar(em.filtros_desde(orden="antiguo"))
    assert [f["placa"] for f in filas] == ["ANI021", "ANI024", "ANI026"]
    filas, total = em.listar(em.filtros_desde(anio="2024"))
    assert [f["placa"] for f in filas] == ["ANI024"]
    filas, _ = em.listar(em.filtros_desde(grado="3"))
    assert sorted(f["placa"] for f in filas) == ["ANI021", "ANI024"]
    assert all(f["grado"] == 3 for f in filas)
    assert em.marcar_revisadas(["ANI021"], admin["id"]) == 1
    filas, _ = em.listar(em.filtros_desde(sin_revisar="1"))
    assert sorted(f["placa"] for f in filas) == ["ANI024", "ANI026"]
    por_anio = {b["anio"]: b for b in em.barrido_por_anio()}
    assert por_anio["2021"]["revisadas"] == 1 and por_anio["2021"]["total"] == 1
    logs = [l for l in db.listar_logs() if l["accion"] == "MARCAR_REVISADA"]
    assert len(logs) == 1


# --------------------------------------------------------------------------- Telegram: nada

def test_el_estudio_no_manda_nada_a_telegram(cliente, eventos, tmp_path, monkeypatch):
    ruta_cfg = tmp_path / "telegram.json"
    ruta_cfg.write_text('{"token": "123456789:ABCDEFGHIJKLMNOPQRSTUVWXYZabc12", "chats": [], "modo": "alertas", '
                        '"silencio": false, "en_vivo": true}')
    bot = nexcam_telegram.BotTelegram(ruta_cfg, log=lambda *a: None)
    llamadas = []
    monkeypatch.setattr(bot, "_llamar", lambda metodo, cuerpo: llamadas.append(metodo) or {"message_id": 1})
    monkeypatch.setattr(bot, "_enviar_documento", lambda *a, **k: llamadas.append("sendDocument") or {})
    uid = db.crear_usuario(777001, "Admin Tg", "Admin", username="admin.tg", password_hash=usuarios.hash_password(CLAVE))
    bot._vincular(777001, [bot.codigo], "Admin Tg")
    llamadas.clear()

    _cargar(["TGM001", "TGM002"])
    em.iniciar(["TGM001", "TGM002"], "COMPLETO", uid, ahora=T0)
    _correr(T0)
    assert any(ev == "rgm.resultado" for ev, _ in eventos)
    for evento, payload in eventos:
        bot.on_evento(evento, payload)
    assert llamadas == []


# --------------------------------------------------------------------------- Excel

def test_excel_con_las_columnas_pedidas(cliente, eventos):
    import openpyxl

    _admin()
    _cargar(["XLS001"])
    _snapshot("XLS001", "RGM", RGM_OK)
    _snapshot("XLS001", "JUDICIAL", JUDICIAL_OK)
    libro = openpyxl.load_workbook(io.BytesIO(em.generar_excel(["XLS001"])))
    filas = list(libro.active.values)
    assert list(filas[0]) == em.COLUMNAS_EXCEL
    datos = dict(zip(filas[0], filas[1]))
    assert datos["Placa"] == "XLS001"
    assert datos["Acreedor"] == "Finandina"  # Prompt 21d: normalizado
    assert datos["Deudor"] == "JUAN PEREZ" and datos["Documento"] == "79111222"
    assert datos["Procesos de la financiera"] == 1 and datos["Total procesos"] == 2
    assert datos["Radicado"] == "11001400300120260012300"  # texto, nunca número
    assert datos["Juzgado"] == "JUZGADO 1 CIVIL" and datos["Ciudad"] == "BOGOTA"


# --------------------------------------------------------------------------- web

def _login(cliente, username):
    assert cliente.post("/login", data={"username": username, "password": CLAVE},
                        follow_redirects=False).status_code == 303


def test_pantalla_y_flujo_web(cliente, eventos):
    admin = _admin("admin.web")
    _cargar([f"WEB{i:03d}" for i in range(30)])
    _login(cliente, "admin.web")
    html = cliente.get("/gestion-masiva").text
    for texto in ("📚 Toda la base", "Sin RGM", "Con RGM y sin Judicial", "🏦 Con demanda de la financiera",
                  "Con error", 'Barridas <span data-gm-conteo="revisadas">0</span> de <span data-gm-conteo="total">30', "RGM + JUDICIAL", "Consultar las marcadas", "20 primeras",
                  "Todas las del filtro (30)", "Sin revisar", "nx-grado", "Historial de estudios"):
        assert texto in html, texto

    filtro = {"periodo": "toda", "orden": "reciente"}
    r = cliente.post("/gestion-masiva/estudio/revisar", data={**filtro, "modo": "primeras", "n": "20", "alcance": "JUDICIAL"})
    assert r.json()["total"] == 20 and r.json()["sin_rgm_para_judicial"] == 20

    r = cliente.post("/gestion-masiva/estudio/iniciar", data={**filtro, "modo": "primeras", "n": "20", "alcance": "COMPLETO",
                                                              "lote": "20", "pausa": "2"}, follow_redirects=False)
    assert r.status_code == 303 and "Estudio+iniciado" in r.headers["location"]
    activo = em.estudio_activo()
    assert activo["alcance"] == "COMPLETO" and activo["total_placas"] == 20 and activo["lote_tamano"] == 20
    assert activo["pausa_lote_seg"] == 120

    p = cliente.get(f"/gestion-masiva/estudio/{activo['id']}/progreso").json()
    assert p["total"] == 20 and p["alcance_texto"] == "RGM + JUDICIAL"
    assert "Estudio en marcha" in cliente.get("/gestion-masiva").text

    assert cliente.post("/gestion-masiva/placa/WEB029/priorizar").json()["ok"]
    assert db.tomar_siguiente_lote(activo["id"], 1)[0]["placa"] == "WEB029"

    assert cliente.post(f"/gestion-masiva/estudio/{activo['id']}/pausar").json()["estado"] == "PAUSADO"
    assert cliente.post(f"/gestion-masiva/estudio/{activo['id']}/reanudar").json()["estado"] == "EN_PROGRESO"
    assert cliente.post(f"/gestion-masiva/estudio/{activo['id']}/cancelar").status_code == 400  # sin confirmar
    assert cliente.post(f"/gestion-masiva/estudio/{activo['id']}/cancelar", data={"confirmar": "SI"}).json()["estado"] == "CANCELADO"

    r = cliente.post("/gestion-masiva/grupo/revisada", data={**filtro, "modo": "marcadas", "placas": "WEB001,WEB002"},
                     follow_redirects=False)
    assert r.status_code == 303
    assert em.contar(em.filtros_desde())["revisadas"] == 2

    r = cliente.post("/gestion-masiva/grupo/excel", data={**filtro, "modo": "filtro"})
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats")

    r = cliente.post("/gestion-masiva/grupo/baja", data={**filtro, "modo": "marcadas", "placas": "WEB003", "confirmar": "SI"},
                     follow_redirects=False)
    assert "motivo" in r.headers["location"]
    assert db.buscar_placa("WEB003")["estado"] == "activo"
    cliente.post("/gestion-masiva/grupo/baja", data={**filtro, "modo": "marcadas", "placas": "WEB003", "confirmar": "SI",
                                                     "motivo": db.MOTIVOS_BAJA[0]})
    assert db.buscar_placa("WEB003")["estado"] == "baja"

    filas = cliente.get("/gestion-masiva/filas", params={"q": "web01"}).json()
    assert filas["total"] == 10 and "WEB019" in filas["html"]


def test_aviso_de_fin_y_punto_en_el_menu(cliente, eventos):
    import templates as plantillas

    admin = _admin("admin.fin")
    _cargar(["FIN001"])
    em.iniciar(["FIN001"], "RGM", admin["id"], ahora=T0)
    _correr(T0)
    assert plantillas._estudio_sin_ver() == 1
    _login(cliente, "admin.fin")
    html = cliente.get("/gestion-masiva").text
    assert "📊 Estudio terminado · 1 placa(s) · 1 con RGM" in html
    assert plantillas._estudio_sin_ver() == 0  # ya se vio


def test_operador_no_entra(cliente):
    db.crear_usuario(db.telegram_id_provisional(), "Oper EM", "Operador", username="oper.em",
                     password_hash=usuarios.hash_password(CLAVE))
    cliente.post("/login", data={"username": "oper.em", "password": CLAVE})
    r = cliente.get("/gestion-masiva", follow_redirects=False)
    assert r.status_code in (302, 303, 403)
    assert "Toda la base" not in r.text
