# -*- coding: utf-8 -*-
"""Cálculo de fold (cobertura CMP) para el Track de vibros (v2.83.0).

Módulo puro (sólo numpy, sin Qt/QGIS), con pruebas en `test_gnsseismic.py`.

Modelo: **patch rectangular** centrado en cada VP: las `lineas_activas`
líneas receptoras más cercanas al VP (la mitad a cada lado) y, en cada una,
los `canales_por_linea` receptores más cercanos a la proyección del VP sobre
la línea (la mitad a cada lado; en el borde del levantamiento el patch queda
recortado, no corrido hacia adentro). Cada par fuente-receptor aporta una traza en el
bin de su punto medio.

El patch se elige con la posición ORIGINAL del VP (como el template de la
relación SPS, atado a la estación), pero el punto medio se calcula con la
posición REAL donde se vibra (movido o infill), que es lo que cambia el
fold. Así se comparan el fold del preplot y el del plan final.

Bins: alineados con las líneas receptoras ("inline" = a lo largo de las
receptoras). Tamaño automático: medio intervalo de receptoras por medio
intervalo de fuentes (el bin "natural" de un 3D ortogonal); en 2D, cuadrado.
La grilla se ancla para que los puntos medios teóricos caigan en el CENTRO
de los bins (evita el rayado por redondeo).
"""

import math
from dataclasses import dataclass
from typing import Dict, List, Sequence, Tuple

import numpy as np


@dataclass
class ParamsFold:
    lineas_activas: int = 10       # líneas receptoras vivas por VP (1 = 2D)
    canales_por_linea: int = 120   # receptores vivos por línea
    bin_inline: float = 0.0        # m; 0 = automático (½ intervalo de receptoras)
    bin_crossline: float = 0.0     # m; 0 = automático (½ intervalo de fuentes)


@dataclass
class Receptora:
    linea: str
    x: float
    y: float


@dataclass
class Disparo:
    linea: str
    estacion: str
    x_patch: float   # posición con la que se elige el patch (la original)
    y_patch: float
    x: float         # posición real del VP (punto medio)
    y: float


@dataclass
class GrillaFold:
    ux: float         # dirección de las líneas receptoras (unitaria)
    uy: float
    u0: float         # borde inferior de la primera columna (coordenada u)
    v_top: float      # borde superior de la primera fila (coordenada v)
    bx: float         # tamaño de bin inline (m)
    by: float         # tamaño de bin crossline (m)
    nu: int           # columnas
    nv: int           # filas

    def geotransform(self) -> Tuple[float, float, float, float, float, float]:
        """GeoTransform de GDAL (con rotación si las líneas no van N-S/E-O)."""
        ux, uy = self.ux, self.uy
        x0 = self.u0 * ux - self.v_top * uy
        y0 = self.u0 * uy + self.v_top * ux
        return (x0, self.bx * ux, self.by * uy, y0, self.bx * uy, -self.by * ux)


def _rotar(ux, uy, x, y):
    x = np.asarray(x, dtype=float)
    y = np.asarray(y, dtype=float)
    return x * ux + y * uy, -x * uy + y * ux


def _direccion_lineas(rec: Sequence[Receptora]) -> Tuple[float, float]:
    """Rumbo medio de las líneas receptoras (componente principal de cada
    línea, promediado como eje -- 0° y 180° son la misma dirección)."""
    por_linea: Dict[str, List[Tuple[float, float]]] = {}
    for r in rec:
        por_linea.setdefault(r.linea, []).append((r.x, r.y))
    c2 = s2 = 0.0
    for pts in por_linea.values():
        if len(pts) < 2:
            continue
        a = np.asarray(pts, dtype=float)
        a = a - a.mean(axis=0)
        cov = a.T @ a
        w, vecs = np.linalg.eigh(cov)
        d = vecs[:, int(np.argmax(w))]
        ang = math.atan2(d[1], d[0])
        peso = float(len(pts))
        c2 += peso * math.cos(2 * ang)
        s2 += peso * math.sin(2 * ang)
    if c2 == 0.0 and s2 == 0.0:
        return 1.0, 0.0
    ang = 0.5 * math.atan2(s2, c2)
    return math.cos(ang), math.sin(ang)


def _mediana_paso(valores_por_linea: Sequence[np.ndarray]) -> float:
    pasos = []
    for v in valores_por_linea:
        if len(v) >= 2:
            d = np.diff(np.sort(v))
            d = d[d > 1e-6]
            pasos.extend(d.tolist())
    return float(np.median(pasos)) if pasos else 0.0


class _Tendido:
    """Receptoras en el sistema (u, v) de las líneas, listas para armar patches."""

    def __init__(self, rec: Sequence[Receptora], ux: float, uy: float):
        por_linea: Dict[str, List[Tuple[float, float]]] = {}
        for r in rec:
            por_linea.setdefault(r.linea, []).append((r.x, r.y))
        self.lineas = []  # (v_linea, u_ordenadas, v_ordenadas)
        for pts in por_linea.values():
            a = np.asarray(pts, dtype=float)
            u, v = _rotar(ux, uy, a[:, 0], a[:, 1])
            o = np.argsort(u)
            self.lineas.append((float(np.median(v)), u[o], v[o]))
        self.lineas.sort(key=lambda t: t[0])
        self.v_lineas = np.array([t[0] for t in self.lineas])
        self.intervalo = _mediana_paso([t[1] for t in self.lineas])
        d = np.diff(self.v_lineas)
        d = d[d > 1e-6]
        self.intervalo_lineas = float(np.median(d)) if d.size else 0.0

    def patch(self, us: float, vs: float, n_lineas: int, n_canales: int):
        """(u, v) de los receptores vivos para un VP en (us, vs)."""
        if not self.lineas:
            return np.empty(0), np.empty(0)
        n_lineas = max(1, min(int(n_lineas), len(self.lineas)))
        # las n_lineas más cercanas (ventana contigua sobre v ordenado)
        k = int(np.searchsorted(self.v_lineas, vs))
        lo, hi = k, k  # [lo, hi)
        while hi - lo < n_lineas:
            izq = abs(vs - self.v_lineas[lo - 1]) if lo > 0 else math.inf
            der = abs(self.v_lineas[hi] - vs) if hi < len(self.lineas) else math.inf
            if izq <= der:
                lo -= 1
            else:
                hi += 1
        us_l, vs_l = [], []
        m = max(1, int(n_canales))
        # Patch centrado en el VP: en el borde del levantamiento se recorta
        # (no se corre hacia adentro), así el fold baja en el borde en vez de
        # acumularse por encima del nominal.
        tope = (n_lineas / 2.0) * self.intervalo_lineas + 1e-6 if self.intervalo_lineas > 0 else math.inf
        for i in range(lo, hi):
            _vl, u, v = self.lineas[i]
            if n_lineas > 1 and abs(_vl - vs) > tope:
                continue
            c = int(np.searchsorted(u, us))
            a = max(0, c - m // 2)
            b = min(len(u), c - m // 2 + m)
            us_l.append(u[a:b])
            vs_l.append(v[a:b])
        return np.concatenate(us_l), np.concatenate(vs_l)


def _intervalo_fuentes(disparos: Sequence[Disparo]) -> float:
    por_linea: Dict[str, List[Tuple[float, float]]] = {}
    for d in disparos:
        por_linea.setdefault(d.linea, []).append((d.x_patch, d.y_patch))
    dist = []
    for pts in por_linea.values():
        if len(pts) < 2:
            continue
        a = np.asarray(pts, dtype=float)
        # orden a lo largo de la línea de fuentes (componente principal)
        c = a - a.mean(axis=0)
        w, vecs = np.linalg.eigh(c.T @ c)
        t = c @ vecs[:, int(np.argmax(w))]
        t = np.sort(t)
        d = np.diff(t)
        dist.extend(d[d > 1e-6].tolist())
    return float(np.median(dist)) if dist else 0.0


def preparar_grilla(rec: Sequence[Receptora], disparos: Sequence[Disparo],
                    params: ParamsFold) -> Tuple[GrillaFold, "_Tendido"]:
    if not rec:
        raise ValueError("No hay receptoras.")
    if not disparos:
        raise ValueError("No hay VPs.")
    ux, uy = _direccion_lineas(rec)
    tendido = _Tendido(rec, ux, uy)
    bx = params.bin_inline if params.bin_inline > 0 else (tendido.intervalo / 2.0)
    if bx <= 0:
        raise ValueError("No se pudo calcular el intervalo de receptoras (hace falta más de una "
                         "receptora por línea, o un tamaño de bin inline).")
    dos_d = len(tendido.lineas) == 1 or params.lineas_activas <= 1
    if params.bin_crossline > 0:
        by = params.bin_crossline
    elif dos_d:
        by = bx
    else:
        si = _intervalo_fuentes(disparos)
        by = si / 2.0 if si > 0 else bx

    ru, rv = _rotar(ux, uy, [r.x for r in rec], [r.y for r in rec])
    su, sv = _rotar(ux, uy, [d.x for d in disparos] + [d.x_patch for d in disparos],
                    [d.y for d in disparos] + [d.y_patch for d in disparos])
    # ancla: punto medio teórico entre la primera receptora y el primer VP
    ancla_u = (ru[0] + su[len(disparos)]) / 2.0
    ancla_v = (rv[0] + sv[len(disparos)]) / 2.0
    umin = min(ru.min(), su.min())
    umax = max(ru.max(), su.max())
    vmin = min(rv.min(), sv.min())
    vmax = max(rv.max(), sv.max())
    u0 = ancla_u - bx / 2.0 - math.ceil((ancla_u - bx / 2.0 - umin) / bx) * bx
    v_top = ancla_v + by / 2.0 + math.ceil((vmax - (ancla_v + by / 2.0)) / by) * by
    nu = int(math.ceil((umax - u0) / bx)) + 1
    nv = int(math.ceil((v_top - vmin) / by)) + 1
    if nu * nv > 80_000_000:
        raise ValueError("La grilla de fold es demasiado grande (%d x %d bins). Agrande el bin." % (nu, nv))
    return GrillaFold(ux, uy, u0, v_top, bx, by, nu, nv), tendido


def acumular_fold(grilla: GrillaFold, tendido: "_Tendido", disparos: Sequence[Disparo],
                  params: ParamsFold, progreso=None) -> np.ndarray:
    """Fold (filas = v decreciente, columnas = u creciente)."""
    fold = np.zeros(grilla.nv * grilla.nu, dtype=np.int32)
    total = max(1, len(disparos))
    for k, d in enumerate(disparos):
        if progreso is not None and k % 200 == 0 and progreso(k / total):
            break
        up, vp = _rotar(grilla.ux, grilla.uy, d.x_patch, d.y_patch)
        ru, rv = tendido.patch(float(up), float(vp), params.lineas_activas, params.canales_por_linea)
        if ru.size == 0:
            continue
        us, vs = _rotar(grilla.ux, grilla.uy, d.x, d.y)
        mu = (ru + float(us)) / 2.0
        mv = (rv + float(vs)) / 2.0
        c = np.floor((mu - grilla.u0) / grilla.bx).astype(np.int64)
        r = np.floor((grilla.v_top - mv) / grilla.by).astype(np.int64)
        ok = (c >= 0) & (c < grilla.nu) & (r >= 0) & (r < grilla.nv)
        np.add.at(fold, r[ok] * grilla.nu + c[ok], 1)
    return fold.reshape(grilla.nv, grilla.nu)


def fold_nominal(fold: np.ndarray) -> int:
    """Fold de la zona de cobertura completa: el valor más frecuente entre
    los bins con fold (en un diseño regular, el interior tiene todo el mismo)."""
    v = fold[fold > 0]
    if v.size == 0:
        return 0
    cuentas = np.bincount(v.astype(np.int64))
    return int(np.argmax(cuentas))


def estadisticas(fold_orig: np.ndarray, fold_final: np.ndarray) -> Dict[str, float]:
    nom = fold_nominal(fold_orig)
    zona = fold_orig >= nom if nom > 0 else fold_orig > 0
    n = int(zona.sum())
    if n == 0:
        return {"fold_nominal": nom, "bins_zona": 0, "pct_bajo_nominal": 0.0,
                "pct_bins_pierden": 0.0, "perdida_max": 0,
                "fold_min_zona": 0, "fold_medio_zona": 0.0, "fold_medio_zona_orig": 0.0,
                "fold_max": int(fold_final.max()) if fold_final.size else 0}
    ff = fold_final[zona]
    con_fold = fold_orig > 0
    perdida = (fold_orig - fold_final)[con_fold]
    return {
        "pct_bins_pierden": float((perdida > 0).mean() * 100.0) if perdida.size else 0.0,
        "perdida_max": int(perdida.max()) if perdida.size else 0,
        "fold_nominal": nom,
        "bins_zona": n,
        "pct_bajo_nominal": float((ff < nom).mean() * 100.0),
        "fold_min_zona": int(ff.min()),
        "fold_medio_zona": float(ff.mean()),
        "fold_medio_zona_orig": float(fold_orig[zona].mean()),
        "fold_max": int(fold_final.max()),
    }


def calcular(rec: Sequence[Receptora], disparos_orig: Sequence[Disparo],
             disparos_final: Sequence[Disparo], params: ParamsFold,
             progreso=None) -> Tuple[GrillaFold, np.ndarray, np.ndarray, Dict[str, float]]:
    """Fold del preplot original y del plan final sobre la MISMA grilla."""
    grilla, tendido = preparar_grilla(rec, list(disparos_orig) + list(disparos_final), params)

    def _p(a, b):
        if progreso is None:
            return None
        return lambda f: progreso(a + (b - a) * f)

    fo = acumular_fold(grilla, tendido, disparos_orig, params, _p(0.0, 0.5))
    ff = acumular_fold(grilla, tendido, disparos_final, params, _p(0.5, 1.0))
    return grilla, fo, ff, estadisticas(fo, ff)
