"""
tests/test_velocidad_prompt11.py
Prompt 11 punto 3: Vehículos paginado de a 100 con conteo aparte, índices
nuevos (con copia antes), PRAGMA optimize y el log TIEMPO_PAGINA.
Base temporal (conftest), nunca la real.
"""

import asyncio
import re
import sqlite3

import database as db
import tiempos
import usuarios

CLAVE = "clave-vel-123"


def _entrar(cliente):
    db.crear_usuario(db.telegram_id_provisional(), "Admin Vel", "Admin",
                     username="admin.vel", password_hash=usuarios.hash_password(CLAVE))
    cliente.post("/login", data={"username": "admin.vel", "password": CLAVE, "siguiente": "/"})


def _cargar(n, prefijo="VEL", estado_cada=None):
    items = [{"placa": f"{prefijo}{i:03d}", "fecha_ingreso_original": f"2025-01-01 00:{i // 60:02d}:{i % 60:02d}"}
             for i in range(n)]
    db.aplicar_carga_masiva(items, 1, registrar_auditoria_individual=False)


def _placas_en_tabla(html):
    cuerpo = html.split('id="tablaVehiculosBody"', 1)[1].split("</tbody>", 1)[0]
    return re.findall(r'href="/vehiculos/([A-Z0-9-]+)"', cuerpo)


def test_vehiculos_muestra_100_por_pagina_con_total(cliente):
    _entrar(cliente)
    _cargar(250)

    r = cliente.get("/")
    placas = _placas_en_tabla(r.text)
    assert len(placas) == 100
    assert placas[0] == "VEL249"  # más recientes primero
    assert "Mostrando 1–100" in r.text and "de 250" in r.text and "Página 1 de 3" in r.text

    ultima = cliente.get("/?pagina=3")
    assert len(_placas_en_tabla(ultima.text)) == 50
    assert "Mostrando 201–250" in ultima.text

    fuera_de_rango = cliente.get("/?pagina=999")
    assert "Página 3 de 3" in fuera_de_rango.text


def test_paginacion_respeta_busqueda_y_filtro(cliente):
    _entrar(cliente)
    _cargar(150)
    db.cambiar_estado_a_baja("VEL007", 1, "prueba")

    bajas = cliente.get("/?filtro=baja")
    assert _placas_en_tabla(bajas.text) == ["VEL007"]
    assert "de 1" in bajas.text

    busqueda = cliente.get("/?q=VEL1&pagina=1")
    assert len(_placas_en_tabla(busqueda.text)) == 50  # VEL100-VEL149
    assert "pagina=2" not in busqueda.text


def test_contar_y_buscar_vehiculos_en_sql(cliente):
    _cargar(30)
    assert db.contar_vehiculos() == 30
    assert db.contar_vehiculos(query="vel02") == 10
    assert len(db.buscar_vehiculos(limite=7, desplazamiento=28)) == 2


def test_indices_nuevos_existen(cliente):
    with db.get_connection() as conn:
        indices = {f["name"] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert set(db.INDICES_VELOCIDAD) <= indices
    assert "idx_vehiculos_actualizado" in indices


def test_migracion_de_indices_copia_antes_y_solo_una_vez(tmp_path, monkeypatch):
    ruta = tmp_path / "base.db"
    monkeypatch.setattr(db, "DB_PATH", ruta)
    db.inicializar_db()
    with db.get_connection() as conn:
        conn.execute("INSERT INTO vehiculos (placa, tipo_vehiculo) VALUES ('IDX001', 'carro')")
        for nombre in db.INDICES_VELOCIDAD:
            conn.execute(f"DROP INDEX {nombre}")

    db._migrar_indices_velocidad()
    respaldo = tmp_path / "respaldos" / "base.antes-indices-prompt11.bak"
    assert respaldo.exists()
    conn = sqlite3.connect(respaldo)
    en_respaldo = {f[0] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    conn.close()
    assert not (set(db.INDICES_VELOCIDAD) & en_respaldo)

    respaldo.unlink()
    db._migrar_indices_velocidad()
    assert not respaldo.exists()


def test_listado_del_inventario_usa_el_indice_de_fecha(cliente):
    with db.get_connection() as conn:
        plan = " ".join(f["detail"] for f in conn.execute(
            "EXPLAIN QUERY PLAN SELECT placa FROM vehiculos WHERE estado = 'activo' "
            "ORDER BY fecha_ingreso DESC, id DESC LIMIT 100"))
    assert "idx_vehiculos_estado_fecha" in plan


def test_tiempo_pagina_se_registra_para_paginas_y_api_plates(cliente, monkeypatch):
    lineas = []
    import main

    # El middleware ya está montado en la app: se cambia su destino de log.
    pila = main.app.middleware_stack
    while pila is not None and not isinstance(pila, tiempos.MiddlewareTiempos):
        pila = getattr(pila, "app", None)
    if pila is None:  # la pila se arma con la primera petición
        cliente.get("/login")
        pila = main.app.middleware_stack
        while pila is not None and not isinstance(pila, tiempos.MiddlewareTiempos):
            pila = getattr(pila, "app", None)
    monkeypatch.setattr(pila, "log", lineas.append)

    cliente.get("/login")
    cliente.get("/static/css/app.css")
    assert any(l.startswith("TIEMPO_PAGINA ruta=/login ms=") for l in lineas)
    assert not any("/static/" in l for l in lineas)


def test_tiempo_pagina_no_mide_sse_ni_post():
    lineas = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    mw = tiempos.MiddlewareTiempos(app, log=lineas.append)

    async def _enviar(_):
        pass

    async def _recibir():
        return {"type": "http.request"}

    asyncio.run(mw({"type": "http", "method": "GET", "path": "/rgm/stream"}, _recibir, _enviar))
    asyncio.run(mw({"type": "http", "method": "POST", "path": "/login"}, _recibir, _enviar))
    assert lineas == []


# --------------------------------------------------------------------- Gestión masiva: mismo resultado que antes

_ESTADO_VIEJO = f"""
    CASE
        WHEN MAX(s.creado_en) IS NULL THEN 'SIN_DATOS'
        WHEN julianday('now', 'localtime') - julianday(MAX(s.creado_en)) <= {db.VIGENCIA_INFORMACION_DIAS}
            THEN 'ACTUALIZADA'
        ELSE 'PENDIENTE'
    END
"""


def _viejo(fecha, mayor, q="", filtro=""):
    """La consulta de antes del Prompt 11 (LEFT JOIN + GROUP BY v.placa)."""
    op = ">=" if mayor else "<="
    qn = q.strip().upper()
    base = f"""SELECT v.placa, v.fecha_ingreso, {_ESTADO_VIEJO} AS estado_informacion
               FROM vehiculos v LEFT JOIN snapshots_placa s ON s.placa = v.placa
               WHERE v.fecha_ingreso {op} ? AND (? = '' OR UPPER(v.placa) LIKE ?)
               GROUP BY v.placa HAVING (? = '' OR estado_informacion = ?)"""
    with db.get_connection() as conn:
        filas = conn.execute(base + " ORDER BY v.fecha_ingreso DESC, v.placa",
                             [fecha, qn, f"%{qn}%", filtro, filtro]).fetchall()
    return [(f["placa"], f["estado_informacion"]) for f in filas]


def test_gestion_masiva_da_lo_mismo_que_la_consulta_vieja(cliente):
    from datetime import datetime, timedelta

    hoy = datetime.now()
    items = [{"placa": f"GMA{i:03d}",
              "fecha_ingreso_original": (hoy - timedelta(days=i * 3, minutes=i)).strftime("%Y-%m-%d %H:%M:%S")}
             for i in range(120)]
    db.aplicar_carga_masiva(items, 1, registrar_auditoria_individual=False)
    with db.get_connection() as conn:
        for i in range(0, 120, 4):  # snapshots: recientes, viejos y varios por placa
            for dias in ((5,) if i % 8 else (2, 60)):
                conn.execute("INSERT INTO snapshots_placa (placa, fuente, datos, creado_en) VALUES (?, 'RGM', '{}', ?)",
                             (f"GMA{i:03d}", (hoy - timedelta(days=dias + i)).strftime("%Y-%m-%d %H:%M:%S")))

    for fecha, mayor in (((hoy - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S"), True),
                         ((hoy - timedelta(days=90)).strftime("%Y-%m-%d %H:%M:%S"), False)):
        for q in ("", "GMA0", "gma1"):
            esperado = _viejo(fecha, mayor, q)
            m = db.obtener_metricas_gestion_masiva(fecha, mayor, q)
            assert m["total"] == len(esperado)
            for clave, estado in (("actualizadas", "ACTUALIZADA"), ("pendientes", "PENDIENTE"), ("sin_datos", "SIN_DATOS")):
                assert m[clave] == sum(1 for _, e in esperado if e == estado)
            for filtro in ("", "ACTUALIZADA", "PENDIENTE", "SIN_DATOS"):
                viejo = [p for p, e in esperado if not filtro or e == filtro]
                filas, total = db.listar_placas_gestion_masiva(fecha, mayor, q, filtro, 1, 500)
                assert total == len(viejo)
                assert [f["placa"] for f in filas] == viejo
                assert db.listar_todas_las_placas_periodo(fecha, mayor, q, filtro) == viejo
