"""
entrenamiento_vision.py — Prompt 29. Visión CLÁSICA (OpenCV, sin modelos) para
preparar las fotos de NEXCAM antes de etiquetarlas:

- premarcar(img): rectángulos de TODAS las placas de la foto. Busca filas de
  5 a 8 letras oscuras del mismo alto (el "ABC 123") y después revisa que el
  fondo sea amarillo (particular) o blanco (servicio público: taxis, buses),
  con letras negras y fondo parejo (así no marca la carrocería amarilla de un
  taxi, el pavimento ni las rejillas). Las proporciones se miden: ~2:1 carro,
  ~1,3:1 moto. Es solo una ayuda: Gabriel corrige en Label Studio.
- orientacion(img): las fotos del modo casco se guardaron giradas 90° (lo de
  arriba quedó a la derecha). Si las placas solo se leen con la foto de lado,
  se endereza.
- es_pantalla(img): foto de una pantalla (monitor, celular): muchas "placas"
  en una foto, pocos grises de calle, colores puros, luz azulada. Devuelve
  "pantalla", "revisar" o "calle".

Todo trabaja con imágenes BGR de numpy (cv2). Nada aquí lee ni escribe la base.
"""

from __future__ import annotations

import cv2
import numpy as np

# Placa colombiana: 33 x 16,5 cm (carro, ~2:1); moto 17 x 13 cm (~1,3:1).
PROPORCION_CARRO = (1.55, 3.2)
PROPORCION_MOTO = (1.1, 1.55)
AREA_MIN_FRACCION = 0.00012  # ~150 px² en una foto de 1024x1365
AREA_MAX_FRACCION = 0.08


def _proporcion_valida(ancho: float, alto: float) -> str | None:
    if ancho <= 0 or alto <= 0:
        return None
    r = ancho / alto
    if PROPORCION_CARRO[0] <= r <= PROPORCION_CARRO[1]:
        return "carro"
    if PROPORCION_MOTO[0] <= r <= PROPORCION_MOTO[1]:
        return "moto"
    return None


def _solapa(a: dict, b: dict) -> float:
    x0, y0 = max(a["x"], b["x"]), max(a["y"], b["y"])
    x1 = min(a["x"] + a["ancho"], b["x"] + b["ancho"])
    y1 = min(a["y"] + a["alto"], b["y"] + b["alto"])
    inter = max(0, x1 - x0) * max(0, y1 - y0)
    menor = min(a["ancho"] * a["alto"], b["ancho"] * b["alto"])
    return inter / menor if menor else 0.0


def _hueco_en_la_mitad(piezas: list) -> bool:
    if len(piezas) < 3:
        return False
    huecos = [(piezas[k + 1][0] - (piezas[k][0] + piezas[k][2]), k) for k in range(len(piezas) - 1)]
    x0 = piezas[0][0]
    ancho = piezas[-1][0] + piezas[-1][2] - x0
    mayor, k = max(huecos)
    resto = [g for g, j in huecos if j != k]
    tipico = float(np.median(resto)) if resto else 0.0
    centro = (piezas[k][0] + piezas[k][2] + mayor / 2 - x0) / max(1, ancho)
    return 0.3 <= centro <= 0.7 and mayor >= max(2.0, 1.6 * tipico + 1)


def _filas_de_letras(gris: np.ndarray) -> list[tuple[int, int, int, int, int]]:
    """
    Filas de 5 a 8 "letras" oscuras sobre fondo claro, del mismo alto y a la
    misma altura (así se ve el "ABC 123" de una placa). [(x, y, ancho, alto, n)].
    Dos letras pegadas (placa pequeña o borrosa) cuentan como dos. Las rejillas
    (ranuras iguales y rellenas) no cuentan.
    """
    filas = []
    for bloque in (15, 31, 61):  # letras pequeñas, medianas y grandes
        binaria = cv2.adaptiveThreshold(gris, 255, cv2.ADAPTIVE_THRESH_MEAN_C, cv2.THRESH_BINARY_INV, bloque, 12)
        n, _, stats, _ = cv2.connectedComponentsWithStats(binaria, connectivity=8)
        st = stats[1:].astype(float)
        sx, sy, sw, sh, sa = st[:, 0], st[:, 1], st[:, 2], st[:, 3], st[:, 4]
        with np.errstate(divide="ignore", invalid="ignore"):
            esbeltez = sh / sw
            relleno = sa / (sw * sh)
        ok = ((sh >= 7) & (sh <= 220) & (sw >= 2) & (esbeltez >= 0.5) & (esbeltez <= 8.0)  # el "1" es muy angosto
              & (relleno >= 0.18) & (relleno <= 0.9))
        letras = []
        for x, y, w, h, r in zip(sx[ok], sy[ok], sw[ok], sh[ok], relleno[ok]):
            # Más ancha que alta = dos (o tres) letras pegadas; la W o la M sola es casi cuadrada.
            cuenta = 1 if h / w >= 0.8 else min(3, max(2, round(w / (0.62 * h))))
            letras.append((int(x), int(y), int(w), int(h), cuenta, float(r)))
        letras.sort()
        if not letras:
            continue
        arr = np.array([l[:4] for l in letras], dtype=float)
        X, Y, W, H = arr[:, 0], arr[:, 1], arr[:, 2], arr[:, 3]
        CY = Y + H / 2
        # Por tramos de alto (25 %): una letra solo se compara con las de su tramo
        # y los vecinos, y en x con búsqueda binaria (una foto de calle tiene
        # miles de manchas oscuras).
        tramo = np.floor(np.log(H) / np.log(1.25)).astype(int)
        grupos = {}
        for t in np.unique(tramo):
            idx = np.nonzero(np.abs(tramo - t) <= 1)[0]  # ya ordenados por x
            grupos[int(t)] = (idx, X[idx])
        usadas = set()
        for i, (x, y, w, h, _c, _r) in enumerate(letras):
            if i in usadas:
                continue
            idx, xs = grupos[int(tramo[i])]
            desde, hasta = np.searchsorted(xs, x, side="right"), np.searchsorted(xs, x + 12 * h, side="right")
            cand = idx[desde:hasta]
            vecinas = cand[(np.abs(H[cand] - h) <= 0.25 * h) & (np.abs(CY[cand] - (y + h / 2)) <= 0.25 * h)]
            fila = [i]
            ult = letras[i]
            for j in vecinas:
                xj, wj = letras[j][0], letras[j][2]
                if xj - (ult[0] + ult[2]) > 1.6 * h:
                    break
                if xj >= ult[0] + ult[2] - 1:
                    fila.append(int(j))
                    ult = letras[j]
            total = sum(letras[k][4] for k in fila)
            if not (5 <= total <= 8) or len(fila) < 3:
                continue
            piezas = [letras[k] for k in fila]
            anchos = np.array([p[2] / p[4] for p in piezas], dtype=float)
            rellenos = np.array([p[5] for p in piezas], dtype=float)
            # Rejilla de un parachoques: ranuras del mismo ancho y muy rellenas.
            if anchos.std() / max(1e-6, anchos.mean()) < 0.08 and np.median(rellenos) > 0.7:
                continue
            # Ranuras largas y angostas (rejillas): una letra de placa mide ~2 de alto por 1 de ancho.
            if np.median([p[3] / p[2] for p in piezas if p[4] == 1] or [0]) > 3.0:
                continue
            # "ABC-123": hay un hueco (guion o espacio) cerca de la mitad, más ancho
            # que los demás. "SERVICIO PUBLICO" o "MEDELLIN" pintados no lo tienen.
            if not _hueco_en_la_mitad(piezas):
                continue
            x0 = min(p[0] for p in piezas)
            y0 = min(p[1] for p in piezas)
            x1 = max(p[0] + p[2] for p in piezas)
            y1 = max(p[1] + p[3] for p in piezas)
            if 2.2 <= (x1 - x0) / max(1, (y1 - y0)) <= 7.5:
                filas.append((x0, y0, x1 - x0, y1 - y0, total))
                usadas.update(fila)
    return filas


def _color_fondo(hsv: np.ndarray, gris: np.ndarray, caja: tuple[int, int, int, int]) -> str | None:
    """Amarilla, blanca o None (fondo de la placa sin las letras)."""
    x, y, w, h = caja
    r_hsv = hsv[y:y + h, x:x + w].reshape(-1, 3)
    r_gris = gris[y:y + h, x:x + w].reshape(-1)
    if r_gris.size == 0:
        return None
    claros = r_hsv[r_gris >= np.percentile(r_gris, 55)]
    if claros.size == 0:
        return None
    hm, sm, vm = (float(np.median(claros[:, k])) for k in range(3))
    if 10 <= hm <= 40 and sm >= 60 and vm >= 70:
        return "amarilla"
    if sm <= 55 and vm >= 110:
        return "blanca"
    return None


# Letras negras sobre fondo PAREJO: el asfalto y las hojas tienen manchas
# oscuras en fila, pero con poco contraste y un fondo manchado. Ajustado con
# las fotos de NEXCAM de diciembre (ver el reporte del Prompt 29).
CONTRASTE_MIN = 95
FONDO_STD_MAX = 25
FONDO_PAREJO = 10


# Placa = letras negras sobre fondo claro: pocos grises intermedios.
MEDIOS_MAX_BLANCA = 0.31


def _grises_intermedios(recorte: np.ndarray) -> float:
    if recorte.size == 0:
        return 1.0
    p5, p90 = np.percentile(recorte, [5, 90])
    rango = p90 - p5
    if rango <= 0:
        return 1.0
    medios = (recorte > p5 + 0.3 * rango) & (recorte < p90 - 0.3 * rango)
    return float(medios.mean())


def _contraste_de_placa(recorte: np.ndarray) -> bool:
    if recorte.size == 0:
        return False
    p10, p50, p75 = np.percentile(recorte, [10, 50, 75])
    claros = recorte[recorte >= p50]
    std = float(claros.std()) if claros.size else 99.0
    contraste = p75 - p10
    return (contraste >= CONTRASTE_MIN and std <= FONDO_STD_MAX) or (std <= FONDO_PAREJO and contraste >= 40)


def _buscar(img: np.ndarray) -> list[dict]:
    alto_img, ancho_img = img.shape[:2]
    gris = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    cajas = []
    for x, y, w, h, n in _filas_de_letras(gris):
        # Placa colombiana: las letras ocupan ~85 % del ancho y ~55 % del alto;
        # abajo va la ciudad. Se agranda la fila hasta el borde de la placa.
        px0 = max(0, int(x - 0.09 * w))
        px1 = min(ancho_img, int(x + w + 0.09 * w))
        py0 = max(0, int(y - 0.30 * h))
        py1 = min(alto_img, int(y + h + 0.65 * h))
        caja = {"x": px0, "y": py0, "ancho": px1 - px0, "alto": py1 - py0}
        tipo = _proporcion_valida(caja["ancho"], caja["alto"])
        if not tipo:
            continue
        area = caja["ancho"] * caja["alto"]
        if area < AREA_MIN_FRACCION * alto_img * ancho_img or area > AREA_MAX_FRACCION * alto_img * ancho_img:
            continue
        color = _color_fondo(hsv, gris, (px0, py0, caja["ancho"], caja["alto"]))
        if not color or not _contraste_de_placa(gris[py0:py1, px0:px1]):
            continue
        if color == "blanca" and (n < 6 or _grises_intermedios(gris[py0:py1, px0:px1]) > MEDIOS_MAX_BLANCA):
            # el pavimento claro imita una placa blanca, pero con muchos grises intermedios
            continue
        caja.update({"tipo": tipo, "color": color, "letras": n})
        if any(_solapa(caja, b) > 0.4 for b in cajas):
            continue
        cajas.append(caja)
    return cajas


def premarcar(img: np.ndarray, max_cajas: int = 12) -> list[dict]:
    """
    Rectángulos de TODAS las placas de la foto: [{x, y, ancho, alto, tipo,
    color, letras, de_pie}] en px de `img`. Busca filas de letras sobre fondo
    amarillo (particular) o blanco (servicio público). `de_pie` = encontrada en
    la foto girada 90° (modo casco): la caja va en coordenadas de `img`.
    """
    alto_img, ancho_img = img.shape[:2]
    cajas = [dict(b, de_pie=False) for b in _buscar(img)]
    # Foto girada (modo casco): se busca también con la foto de lado.
    girada = cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    for b in _buscar(girada):
        # (xg, yg) en la girada antihoraria → (x, y) = (ancho_img - 1 - yg, xg) en la original.
        x = ancho_img - (b["y"] + b["alto"])
        y = b["x"]
        caja = dict(b, x=int(x), y=int(y), ancho=b["alto"], alto=b["ancho"], de_pie=True)
        if any(_solapa(caja, c) > 0.4 for c in cajas):
            continue
        cajas.append(caja)
    cajas.sort(key=lambda b: (-b["letras"], -b["ancho"] * b["alto"]))
    return cajas[:max_cajas]


def orientacion(img: np.ndarray, cajas: list[dict] | None = None) -> tuple[int, str]:
    """
    Grados a girar en sentido ANTIHORARIO para enderezar la foto (0 o 90) y la
    razón. Se gira solo si TODAS las placas encontradas aparecen al mirar la
    foto de lado (girada 90° antihorario): así se leen las letras, en orden.
    Las fotos del modo casco de NEXCAM salen así (lo de arriba queda a la derecha).
    """
    cajas = premarcar(img) if cajas is None else cajas
    if not cajas:
        return 0, "sin placas para saberlo"
    # Una rejilla o el pavimento pueden parecer una placa BLANCA de lado; una
    # amarilla de lado es mucho más segura. Se gira solo con al menos una amarilla.
    if all(b["de_pie"] for b in cajas) and any(b["color"] == "amarilla" for b in cajas):
        return 90, "las placas solo se leen con la foto girada (modo casco)"
    return 0, "placas horizontales"


def girar(img: np.ndarray, grados_antihorario: int) -> np.ndarray:
    if grados_antihorario == 90:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    if grados_antihorario == 270:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if grados_antihorario == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    return img


# ---------------------------------------------------------------------------
# ¿Foto de una pantalla?
# ---------------------------------------------------------------------------
# Ajustado con las 343 fotos de NEXCAM del 03/12 al 11/12/2026, revisadas a ojo
# (27 de pantalla). Con estos cortes: 14 pantallas seguras + 7 a "revisar",
# 6 se escapan (fotos oscuras de un monitor y capturas de la app en un
# celular); de la calle, 1 sale como pantalla y 10 van a "revisar". Por eso
# la exportación usa ADEMÁS la lista de fotos ya revisadas a ojo.

def rasgos_pantalla(img: np.ndarray, n_placas: int | None = None) -> dict:
    """
    - placas: cuántas "placas" hay en la foto (Google Imágenes o una lista en un
      monitor tienen muchas; en la calle casi nunca más de 2).
    - gris: fracción de grises medios (asfalto, cielo nublado, carros): la
      calle tiene mucho; una pantalla en un cuarto oscuro, poco.
    - saturado: colores puros y brillantes (iconos, tarjetas de una web).
    - azul: luz azulada del monitor o del celular.
    """
    hsv = cv2.cvtColor(img, cv2.COLOR_BGR2HSV)
    h, sat, val = hsv[..., 0], hsv[..., 1], hsv[..., 2]
    if n_placas is None:
        n_placas = len(premarcar(img))
    return {
        "placas": int(n_placas),
        "gris": round(float(((sat < 45) & (val > 50) & (val < 200)).mean()), 3),
        "saturado": round(float(((sat > 150) & (val > 150)).mean()), 3),
        "azul": round(float(((h > 95) & (h < 130) & (sat > 60) & (val > 60)).mean()), 3),
    }


def puntos_pantalla(r: dict) -> int:
    p = 2 if r["placas"] >= 4 else (1 if r["placas"] == 3 else 0)
    p += 1 if r["gris"] < 0.25 else 0
    p += 1 if r["saturado"] > 0.035 else 0
    p += 1 if r["azul"] > 0.04 else 0
    return p


PUNTOS_PANTALLA = 5
PUNTOS_REVISAR = 3


def es_pantalla(img: np.ndarray, rasgos: dict | None = None, n_placas: int | None = None) -> tuple[str, dict]:
    """("pantalla" | "revisar" | "calle", rasgos)."""
    r = rasgos or rasgos_pantalla(img, n_placas)
    p = puntos_pantalla(r)
    r = dict(r, puntos=p)
    if p >= PUNTOS_PANTALLA:
        return "pantalla", r
    if p >= PUNTOS_REVISAR:
        return "revisar", r
    return "calle", r
