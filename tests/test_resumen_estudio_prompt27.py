"""
Prompt 27 A2: resumen_estudio (una fila por placa, mantenida por triggers)
y el índice de "Estudiadas" de Hoy. Base temporal (conftest); datos
inventados.
"""

import database as db
import estudio_masivo as em
import acreedores


def _esperado():
    """Lo que la tabla DEBERÍA tener: la misma consulta que la llena."""
    with db.get_connection() as conn:
        return sorted(tuple(f) for f in conn.execute(db._RESUMEN_ESTUDIO_SELECT))


def _actual():
    with db.get_connection() as conn:
        return sorted(tuple(f) for f in conn.execute(f"SELECT {db._RESUMEN_ESTUDIO_COLUMNAS} FROM resumen_estudio"))


def _vehiculo(conn, placa, fecha="2024-03-01 10:00:00", estado="activo"):
    conn.execute("INSERT INTO vehiculos (placa, tipo_vehiculo, estado, fecha_ingreso) VALUES (?, 'carro', ?, ?)",
                 (placa, estado, fecha))


def test_cada_escritura_mantiene_la_tabla(cliente):
    with db.get_connection() as conn:
        _vehiculo(conn, "TST001")
        _vehiculo(conn, "TST002", "2023-01-05 08:00:00")
        _vehiculo(conn, "TST003")
    assert _actual() == _esperado() and len(_actual()) == 3

    with db.get_connection() as conn:
        # RGM con acreedor, RGM sin acreedor, solo banco de la carga.
        conn.execute("INSERT INTO resumen_placa (placa, rgm_en, acreedor) VALUES ('TST001', '2026-12-01 09:00:00', 'Finandina')")
        conn.execute("INSERT INTO resumen_placa (placa, rgm_en) VALUES ('TST002', '2026-12-01 09:00:00')")
        conn.execute("INSERT INTO resumen_placa (placa, acreedor_carga) VALUES ('TST003', 'Bancolombia')")
    assert _actual() == _esperado()
    claves = {f[0]: f[-1] for f in _actual()}
    assert claves == {"TST001": "Finandina", "TST002": acreedores.RGM_SIN_ACREEDOR, "TST003": "Bancolombia"}

    with db.get_connection() as conn:
        conn.execute("UPDATE resumen_placa SET judicial_en = '2026-12-02 09:00:00', procesos = 2, "
                     "procesos_financiera = 1 WHERE placa = 'TST001'")
        conn.execute("INSERT INTO placas_revisadas (placa, usuario_id) VALUES ('TST003', NULL)")
        conn.execute("UPDATE vehiculos SET estado = 'baja' WHERE placa = 'TST002'")
        conn.execute("UPDATE vehiculos SET grado_asignado = 3 WHERE placa = 'TST001'")
    assert _actual() == _esperado()

    with db.get_connection() as conn:
        # Sentencia de afuera con "OR IGNORE": el trigger igual refresca.
        conn.execute("INSERT OR IGNORE INTO placas_revisadas (placa, usuario_id) VALUES ('TST001', NULL)")
        conn.execute("INSERT OR REPLACE INTO resumen_placa (placa, rgm_en, acreedor) "
                     "VALUES ('TST003', '2026-12-03 09:00:00', 'Davivienda')")
        conn.execute("UPDATE vehiculos SET placa = 'TST009' WHERE placa = 'TST003'")
        conn.execute("DELETE FROM placas_revisadas WHERE placa = 'TST001'")
        conn.execute("DELETE FROM vehiculos WHERE placa = 'TST002'")
    assert _actual() == _esperado()
    assert {f[0] for f in _actual()} == {"TST001", "TST009"}


def test_al_arrancar_se_rehace_si_algo_la_desvio(cliente):
    with db.get_connection() as conn:
        _vehiculo(conn, "TST101")
        conn.execute("UPDATE resumen_estudio SET revisada = 1, acreedor_clave = 'Inventado'")
    assert _actual() != _esperado()
    db.inicializar_db()
    assert _actual() == _esperado()


def test_los_conteos_salen_igual_que_con_las_tablas_de_verdad(cliente):
    """Las tarjetas de Estudio masivo y de acreedores cuentan igual que la
    regla de siempre (unión de las tres tablas)."""
    with db.get_connection() as conn:
        for i in range(12):
            _vehiculo(conn, f"TST2{i:02d}", f"202{i % 4}-0{1 + i % 9}-10 10:00:00")
        conn.execute("INSERT INTO resumen_placa (placa, rgm_en, acreedor) VALUES ('TST200', '2026-12-01', 'Finandina')")
        conn.execute("INSERT INTO resumen_placa (placa, rgm_en, acreedor) VALUES ('TST201', '2026-12-01', 'Finandina')")
        conn.execute("INSERT INTO resumen_placa (placa, acreedor_carga) VALUES ('TST202', 'Finandina')")
        conn.execute("INSERT INTO resumen_placa (placa, rgm_en) VALUES ('TST203', '2026-12-01')")
        conn.execute("INSERT INTO resumen_placa (placa, judicial_en, procesos, procesos_financiera) "
                     "VALUES ('TST204', '2026-12-01', 1, 1)")
        conn.execute("INSERT INTO resumen_placa (placa, error_en, error_texto) VALUES ('TST205', '2026-12-01', 'x')")
        conn.execute("INSERT INTO placas_revisadas (placa) VALUES ('TST206')")
        conn.execute("UPDATE vehiculos SET estado = 'baja' WHERE placa = 'TST211'")

    c = em.contar(em.filtros_desde())
    assert (c["total"], c["con_rgm"], c["financiera"], c["con_error"], c["revisadas"]) == (11, 3, 1, 1, 5)
    assert c["sin_rgm"] == 8 and c["con_datos"] == 4
    tarjetas = {a["clave"]: (a["n"], a["n_rgm"], a["n_carga"]) for a in acreedores.contar()}
    assert tarjetas["Finandina"] == (3, 2, 1)
    assert tarjetas[acreedores.RGM_SIN_ACREEDOR] == (1, 0, 0)
    assert tarjetas[acreedores.SIN_RGM] == (7, 0, 0)
    filas, total = em.listar(em.filtros_desde(acreedor="Finandina"))
    assert total == 3 and {f["placa"] for f in filas} == {"TST200", "TST201", "TST202"}
    filas, total = acreedores.placas_de("Finandina")
    assert total == 3
    assert sum(b["total"] for b in em.barrido_por_anio()) == 11


def test_indices_de_velocidad(cliente):
    with db.get_connection() as conn:
        indices = {f[0] for f in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
        plan = " ".join(str(tuple(f)) for f in conn.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM vehiculos WHERE estado = 'activo' AND rgm_actualizado_en IS NOT NULL"))
    assert {"idx_vehiculos_estado_rgm", "idx_resumen_estudio_estado_fecha",
            "idx_resumen_estudio_estado_acreedor"} <= indices
    assert "COVERING INDEX idx_vehiculos_estado_rgm" in plan


def test_en_estudio_de_hoy_se_guarda_60_segundos(cliente, monkeypatch):
    import inicio_datos

    reloj = [1000.0]
    monkeypatch.setattr(inicio_datos.time, "monotonic", lambda: reloj[0])
    monkeypatch.setattr(inicio_datos, "_cache_en_estudio", {})

    def en_estudio():
        placas = next(f for f in inicio_datos.estado_base() if f["nombre"] == "Placas")
        return {s["etiqueta"]: s["n"] for s in placas["segmentos"]}["En estudio"]

    with db.get_connection() as conn:
        _vehiculo(conn, "TST401")
    assert en_estudio() == 0
    uid = db.crear_usuario(db.telegram_id_provisional(), "Admin Prueba", "Admin", username="admin.p27")
    with db.get_connection() as conn:
        conn.execute("INSERT INTO rgm_cola (placa, alcance, origen, solicitado_por, estado, creado) "
                     "VALUES ('TST401', 'RGM', 'panel', ?, 'PENDIENTE', '2026-12-12 10:00:00')", (uid,))
    reloj[0] += 30
    assert en_estudio() == 0      # todavía el guardado
    reloj[0] += 31
    assert en_estudio() == 1      # pasó el minuto: se vuelve a contar


def test_la_migracion_copia_la_base_antes(cliente, tmp_path):
    with db.get_connection() as conn:
        _vehiculo(conn, "TST301")
        db.quitar_triggers_resumen_estudio(conn)
        conn.execute("DROP TABLE resumen_estudio")
    db._migrar_resumen_estudio_prompt27()
    copias = list(tmp_path.rglob("*antes-resumen-estudio-prompt27*.bak"))
    assert copias, "debió copiar la base antes de crear la tabla"
    assert _actual() == _esperado()
