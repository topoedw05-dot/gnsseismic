# -*- coding: utf-8 -*-
"""Planificación de tracks de vibros (vibroseis) sobre un DEM.

Módulo puro (sólo numpy, sin Qt/QGIS), con pruebas en `test_gnsseismic.py`.
Lo usa el algoritmo de Processing `vibro_track_algorithm.py`.

Qué resuelve (fase 1):

1. **Transitabilidad**: a partir del DEM (en un CRS proyectado, metros) se
   calcula el gradiente sobre el DEM suavizado al tamaño de la huella del
   vibro. Una celda es transitable si existe ALGÚN rumbo con el que el
   vibro la cruza sin superar la pendiente longitudinal (cabeceo) ni la
   lateral (rolido) máximas:  tan²(s) <= tan²(P) + tan²(R).  Después se
   "erosiona" la máscara con medio ancho del vibro (la huella completa
   tiene que caber en terreno apto) y se quitan las zonas de exclusión.
2. **Reubicación de VPs**: un VP es vibrable si su celda es transitable,
   la pendiente bajo la placa no supera el máximo para vibrar y no cae en
   una exclusión. Si no lo es, se prueban corrimientos inline (2D y 3D) y
   crossline (sólo 3D) dentro de los máximos, eligiendo el menor
   (crossline penalizado con un peso). Si ninguno sirve: SKIP, o con
   **infill** activado, INFILL: el VP se vibra en la posición válida más
   cercana sobre su línea (pegada al borde de la zona prohibida), sin
   límite de corrimiento salvo `max_infill`, y a no menos de `sep_infill`
   de los demás VPs vibrados de la línea (los de un mismo hueco se apilan
   hacia afuera desde el borde, repartidos al lado más cercano). En 3D se
   busca también en crossline (con su peso), así que un VP tapado por un
   ducto paralelo a la línea se corre unos metros de costado en vez de
   cientos de metros a lo largo. Con **optimizar ruta** (3D), los VPs
   corridos de costado que van seguidos se pasan todos al mismo lado, sobre
   la ruta paralela donde se pueden vibrar más (sin zigzag).
3. **Track**: para cada línea de fuente se unen los VPs consecutivos. Si la
   recta entre ambos es transitable con el rumbo de esa recta se usa
   directa; si no, A* sobre la grilla con 16 vecinos y costo ANISOTRÓPICO
   (cabeceo y rolido según el rumbo de cada paso; los pasos que superan
   los máximos están prohibidos), y luego se simplifica el camino por
   visibilidad ("string pulling").
4. **Radio de giro**: en cada vértice del track se calcula el radio máximo
   de la curva que entra en el quiebre; si es menor al radio de giro del
   vibro, el tramo se marca GIRO_CERRADO (la fase 2 lo resolverá con
   Hybrid A*).

Convenciones de la grilla: fila 0 arriba, `x0`/`y0` = esquina superior
izquierda, `dx`/`dy` = tamaño de celda positivo. Celdas sin dato = NaN.
"""

import heapq
import math
from dataclasses import dataclass, replace
from typing import Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

# Estados de un VP
VP_OK = "OK"
VP_MOVIDO = "MOVIDO"
VP_SKIP = "SKIP"
VP_INFILL = "INFILL"
VP_FUERA_DEM = "FUERA_DEM"
VP_FUERA_BLOQUE = "FUERA_BLOQUE"   # preplot fuera del bloque del proyecto: no se vibra (v2.86.0)

# Estados de un tramo de track
SEG_OK = "OK"
SEG_GIRO = "GIRO_CERRADO"
SEG_SIN_PASO = "SIN_PASO"

METODO_DIRECTO = "DIRECTO"
METODO_ASTAR = "A*"


@dataclass
class PerfilVibro:
    """Parámetros físicos del vibro. Valores por defecto: vibro de ~30 t
    (tipo INOVA AHV-IV 364 / Sercel Nomad 65); ajustar con la ficha real."""
    nombre: str = "Vibro 30 t"
    largo: float = 10.5            # m
    ancho: float = 3.6             # m
    pendiente_long_max: float = 15.0   # grados (cabeceo, subir/bajar)
    pendiente_lat_max: float = 10.0    # grados (rolido, ladera de costado)
    pendiente_vibrar_max: float = 6.0  # grados bajo la placa al vibrar
    radio_giro_min: float = 10.0       # m


@dataclass
class ParamsReubicacion:
    max_inline: float = 12.5       # m (típicamente ½ intervalo de estación)
    max_crossline: float = 0.0     # m (0 = 2D, sin corrimiento crossline)
    paso: float = 0.0              # m; 0 = automático (½ celda, mín. 0.5 m)
    peso_crossline: float = 2.0    # penaliza el corrimiento crossline
    # Infill (v2.82.0): un VP que no se puede reubicar dentro de los máximos
    # no queda SKIP, sino que se vibra en la posición válida más cercana de
    # su línea, pegada al borde de la zona donde no se puede entrar.
    infill: bool = False
    sep_infill: float = 5.0        # m: separación mínima entre VPs vibrados de la misma línea
    max_infill: float = 1000.0     # m: hasta dónde se busca la posición de infill
    # Margen de seguridad del infill en pendientes (v2.83.0): el infill exige
    # pendientes `margen_grados_infill` por debajo de los máximos del vibro y
    # quedar a `margen_dist_infill` m del terreno no apto.
    margen_grados_infill: float = 0.0
    margen_dist_infill: float = 0.0
    # Optimización del recorrido (v2.84.0, sólo 3D): los VPs corridos de
    # costado que van seguidos en una línea se pasan TODOS al mismo lado,
    # sobre una ruta paralela a la línea donde se puedan vibrar la mayor
    # cantidad, en vez de zigzaguear de un lado al otro.
    optimizar_ruta: bool = False
    unir_hueco: int = 2            # VPs en la línea entre dos tramos corridos que igual se unen
    # Último recurso (v2.87.0): los VPs que igual quedan SKIP o sin acceso
    # (cortados por tramos SIN_PASO) se ubican sobre el track del vibro de su
    # línea, en el lugar válido más cercano.
    redistribuir: bool = False
    # Corredor de la línea (v2.87.0): ningún corrimiento crossline pasa de
    # este valor. Desde la v2.88.0 no se usa por defecto (0 = sin límite; -1 =
    # automático, 45 % de la distancia entre líneas): en su lugar se respeta
    # `sep_lineas`.
    corredor: float = 0.0
    # Separación mínima a los VPs de OTRAS líneas (v2.88.0): un VP se puede
    # correr hacia la franja de la línea vecina, pero nunca a menos de esta
    # distancia de un VP de otra línea; si no hay lugar, va a infill.
    sep_lineas: float = 0.0


@dataclass
class Grilla:
    z: np.ndarray
    x0: float
    y0: float
    dx: float
    dy: float

    @property
    def filas(self) -> int:
        return self.z.shape[0]

    @property
    def cols(self) -> int:
        return self.z.shape[1]

    def celda(self, x: float, y: float) -> Tuple[int, int]:
        c = int(math.floor((x - self.x0) / self.dx))
        r = int(math.floor((self.y0 - y) / self.dy))
        return r, c

    def centro(self, r: int, c: int) -> Tuple[float, float]:
        return self.x0 + (c + 0.5) * self.dx, self.y0 - (r + 0.5) * self.dy

    def dentro(self, r: int, c: int) -> bool:
        return 0 <= r < self.filas and 0 <= c < self.cols


@dataclass
class VPEntrada:
    linea: str
    estacion: str
    x: float
    y: float
    nombre: str = ""
    fid: Optional[int] = None


@dataclass
class VPResultado:
    entrada: VPEntrada
    x: float
    y: float
    estado: str
    d_inline: float = 0.0
    d_crossline: float = 0.0
    pendiente: float = float("nan")

    @property
    def desplazamiento(self) -> float:
        return math.hypot(self.x - self.entrada.x, self.y - self.entrada.y)


@dataclass
class Tramo:
    linea: str
    est_desde: str
    est_hasta: str
    coords: List[Tuple[float, float]]
    estado: str
    metodo: str
    longitud: float = 0.0
    cabeceo_max: float = 0.0    # grados
    rolido_max: float = 0.0     # grados
    radio_min: float = float("inf")
    recta: float = 0.0          # distancia en línea recta entre VPs


@dataclass
class Superficie:
    """Derivados del DEM que usa el planificador."""
    grilla: Grilla
    gx: np.ndarray               # dz/dx (este), DEM suavizado
    gy: np.ndarray               # dz/dy (norte), DEM suavizado
    pendiente: np.ndarray        # grados, DEM suavizado a la huella
    pendiente_placa: np.ndarray  # grados, DEM suavizado a la placa
    transitable: np.ndarray      # bool
    tan_p: float
    tan_r: float
    etiquetas: Optional[np.ndarray] = None  # zonas transitables conexas (v2.85.0)
    vibrar_ok: Optional[np.ndarray] = None  # dónde se puede vibrar: dentro del bloque (v2.86.0)


# ---------------------------------------------------------------- utilidades

def _media_movil(z: np.ndarray, rad: int) -> np.ndarray:
    """Media en ventana cuadrada (2*rad+1) ignorando NaN (suma acumulada)."""
    if rad <= 0:
        return z.copy()
    valido = np.isfinite(z)
    zf = np.where(valido, z, 0.0)
    k = 2 * rad + 1

    def _box(a):
        p = np.pad(a, rad, mode="constant")
        s = np.cumsum(np.cumsum(p, axis=0), axis=1)
        s = np.pad(s, ((1, 0), (1, 0)), mode="constant")
        return s[k:, k:] - s[:-k, k:] - s[k:, :-k] + s[:-k, :-k]

    suma = _box(zf)
    n = _box(valido.astype(float))
    with np.errstate(invalid="ignore", divide="ignore"):
        m = suma / n
    m[~valido] = np.nan
    return m


def _erosionar(mask: np.ndarray, rad: int) -> np.ndarray:
    """Erosión con disco de radio `rad` celdas (fuera de la grilla = falso)."""
    if rad <= 0:
        return mask.copy()
    f, c = mask.shape
    p = np.pad(mask, rad, mode="constant", constant_values=False)
    out = np.ones_like(mask, dtype=bool)
    for dr in range(-rad, rad + 1):
        for dc in range(-rad, rad + 1):
            if dr * dr + dc * dc > rad * rad + 1e-9:
                continue
            out &= p[rad + dr:rad + dr + f, rad + dc:rad + dc + c]
    return out


def _rad_celdas(dist: float, grilla: Grilla) -> int:
    return int(round(dist / min(grilla.dx, grilla.dy)))


def preparar_superficie(grilla: Grilla, perfil: PerfilVibro,
                        exclusion: Optional[np.ndarray] = None,
                        suavizado: float = 0.0) -> Superficie:
    z = np.asarray(grilla.z, dtype=float)
    # Suavizado previo del DEM (v2.88.0): un DEM de superficie (Copernicus,
    # SRTM...) trae el monte y los árboles como "pendientes" falsas; un
    # promedio en un radio de `suavizado` m las borra antes de evaluar
    # cabeceo, rolido y placa.
    if suavizado > 0:
        z = _media_movil(z, max(1, _rad_celdas(suavizado, grilla)))
    # Chasis: suaviza al ancho del vibro (lo que "siente" el vehículo).
    zs = _media_movil(z, _rad_celdas(perfil.ancho / 2.0, grilla))
    dzdr, dzdc = np.gradient(zs, grilla.dy, grilla.dx)
    gx = dzdc
    gy = -dzdr
    tan_s = np.hypot(gx, gy)
    pend = np.degrees(np.arctan(tan_s))
    # Placa (~2.5 m): suavizado menor.
    zp = _media_movil(z, _rad_celdas(1.25, grilla))
    pr, pc = np.gradient(zp, grilla.dy, grilla.dx)
    pend_placa = np.degrees(np.arctan(np.hypot(pr, pc)))

    tan_p = math.tan(math.radians(perfil.pendiente_long_max))
    tan_r = math.tan(math.radians(perfil.pendiente_lat_max))
    with np.errstate(invalid="ignore"):
        ok = np.isfinite(tan_s) & (tan_s ** 2 <= tan_p ** 2 + tan_r ** 2)
    if exclusion is not None:
        ok &= ~np.asarray(exclusion, dtype=bool)
    ok = _erosionar(ok, _rad_celdas(perfil.ancho / 2.0, grilla))
    return Superficie(grilla, gx, gy, pend, pend_placa, ok, tan_p, tan_r)


def _etiquetar(mask: np.ndarray) -> np.ndarray:
    """Componentes conexas (8 vecinos) de una máscara. Usa scipy si está
    (viene con QGIS en Windows/OSGeo4W); si no, unión-búsqueda en numpy."""
    try:
        from scipy import ndimage  # type: ignore
    except ImportError:
        ndimage = None
    if ndimage is not None:
        lab, _n = ndimage.label(mask, structure=np.ones((3, 3), dtype=int))
        return lab
    f, c = mask.shape
    idx = np.arange(f * c).reshape(f, c)
    padre = idx.copy().ravel()

    def raiz(a):
        while padre[a] != a:
            a = padre[a]
        return a

    # pares de celdas vecinas válidas (derecha, abajo, diagonales)
    pares = []
    for dr, dc in ((0, 1), (1, 0), (1, 1), (1, -1)):
        if dc >= 0:
            sa = (slice(0, f - dr), slice(0, c - dc))
            sb = (slice(dr, f), slice(dc, c))
        else:
            sa = (slice(0, f - dr), slice(-dc, c))
            sb = (slice(dr, f), slice(0, c + dc))
        sel = mask[sa] & mask[sb]
        pares.append(np.stack([idx[sa][sel], idx[sb][sel]], axis=1))
    for a, b in np.concatenate(pares):
        ra, rb = raiz(int(a)), raiz(int(b))
        if ra != rb:
            padre[max(ra, rb)] = min(ra, rb)
    lab = np.zeros(f * c, dtype=np.int64)
    flat = mask.ravel()
    raices = {}
    for i in np.nonzero(flat)[0]:
        r = raiz(int(i))
        lab[i] = raices.setdefault(r, len(raices) + 1)
    return lab.reshape(f, c)


def quitar_islas(sup: Superficie, area_min_m2: float) -> Tuple[int, int]:
    """Quita las zonas transitables conexas más chicas que `area_min_m2`:
    una "isla" de terreno apto rodeada de barrancas o exclusiones no es
    alcanzable. No se usa "sólo la zona más grande" a propósito: un río o
    un cañadón pueden partir el proyecto en dos zonas grandes que en campo
    se cruzan por un puente o un vado que el DEM no muestra.
    Devuelve (zonas quitadas, zonas que quedan)."""
    if area_min_m2 <= 0:
        return 0, -1
    lab = _etiquetar(sup.transitable)
    if lab.max() == 0:
        return 0, 0
    cuentas = np.bincount(lab.ravel()).astype(float)
    cuentas[0] = 0
    area_celda = sup.grilla.dx * sup.grilla.dy
    es_chica = (cuentas > 0) & (cuentas * area_celda < area_min_m2)
    es_chica[int(np.argmax(cuentas))] = False  # la zona más grande nunca es "isla"
    chicas = np.nonzero(es_chica)[0]
    if len(chicas):
        sup.transitable = sup.transitable & ~np.isin(lab, chicas)
    return int(len(chicas)), int((cuentas > 0).sum() - len(chicas))


def quitar_zonas_inaccesibles(sup: Superficie, vps: Sequence[VPEntrada],
                              min_vps: int) -> Tuple[int, int]:
    """Puntos sueltos sin acceso (v2.85.0): una zona transitable conexa
    (según el DEM, las barreras y la ficha del vibro) que no está unida al
    resto y tiene menos de `min_vps` VPs del preplot es un lugar al que el
    vibro no puede entrar -- p. ej. una meseta con barrancas alrededor. Se
    quita de lo transitable, así esos VPs se reubican o van a infill en una
    zona con acceso. La zona con más VPs nunca se quita (ni las de muchos
    VPs: un cañadón puede partir el proyecto en dos zonas que en campo se
    cruzan por un vado o un puente que el DEM no muestra). Deja en
    `sup.etiquetas` las zonas que quedan. Devuelve (quitadas, que quedan)."""
    lab = _etiquetar(sup.transitable)
    if lab.max() == 0:
        sup.etiquetas = lab
        return 0, 0
    g = sup.grilla
    n_lab = int(lab.max())
    cuenta = np.zeros(n_lab + 1, dtype=int)
    for v in vps:
        r, c = g.celda(v.x, v.y)
        if g.dentro(r, c) and lab[r, c] > 0:
            cuenta[lab[r, c]] += 1
    if min_vps <= 0 or cuenta.max() == 0:
        sup.etiquetas = lab
        return 0, n_lab
    quitar = np.ones(n_lab + 1, dtype=bool)
    quitar[0] = False
    quitar[cuenta >= min_vps] = False
    quitar[int(np.argmax(cuenta))] = False
    n_quitar = int(quitar.sum())
    if n_quitar:
        sup.transitable = sup.transitable & ~quitar[lab]
        lab = np.where(quitar[lab], 0, lab)
    sup.etiquetas = lab
    return n_quitar, n_lab - n_quitar


def _etiqueta_en(sup: Superficie, x: float, y: float) -> int:
    if sup.etiquetas is None:
        return 0
    r, c = sup.grilla.celda(x, y)
    if not sup.grilla.dentro(r, c):
        return 0
    return int(sup.etiquetas[r, c])


def _etiquetas_vecinas(sup: Superficie, out: Sequence[VPResultado], idx_linea: Sequence[int],
                       pos: int) -> set:
    """Zonas de los VPs vibrados más cercanos (antes y después, en la línea)
    al VP en la posición `pos` de `idx_linea` (ordenada por estación)."""
    zonas = set()
    for paso in (-1, 1):
        j = pos + paso
        while 0 <= j < len(idx_linea):
            r = out[idx_linea[j]]
            if r.estado in (VP_OK, VP_MOVIDO):
                e = _etiqueta_en(sup, r.x, r.y)
                if e > 0:
                    zonas.add(e)
                break
            j += paso
    return zonas


def _paso_permitido(sup: Superficie, r: int, c: int, ux: float, uy: float
                    ) -> Optional[Tuple[float, float]]:
    """(tan cabeceo, tan rolido) en la celda con rumbo unitario (ux, uy), o
    None si no es transitable con ese rumbo."""
    if not sup.transitable[r, c]:
        return None
    gx = sup.gx[r, c]
    gy = sup.gy[r, c]
    tp = abs(gx * ux + gy * uy)
    tr = abs(gx * uy - gy * ux)
    if tp > sup.tan_p + 1e-12 or tr > sup.tan_r + 1e-12:
        return None
    return tp, tr


def recta_transitable(sup: Superficie, p: Tuple[float, float],
                      q: Tuple[float, float]) -> Optional[Tuple[float, float]]:
    """Comprueba la recta p->q muestreando cada ½ celda. Devuelve
    (tan cabeceo máx., tan rolido máx.) o None si no se puede pasar."""
    g = sup.grilla
    dxp = q[0] - p[0]
    dyp = q[1] - p[1]
    L = math.hypot(dxp, dyp)
    if L < 1e-9:
        r, c = g.celda(*p)
        if not g.dentro(r, c) or not sup.transitable[r, c]:
            return None
        return 0.0, 0.0
    ux, uy = dxp / L, dyp / L
    paso = 0.5 * min(g.dx, g.dy)
    n = max(1, int(math.ceil(L / paso)))
    tpm = trm = 0.0
    visto = set()
    for i in range(n + 1):
        t = i / n
        r, c = g.celda(p[0] + dxp * t, p[1] + dyp * t)
        if (r, c) in visto:
            continue
        visto.add((r, c))
        if not g.dentro(r, c):
            return None
        res = _paso_permitido(sup, r, c, ux, uy)
        if res is None:
            return None
        tpm = max(tpm, res[0])
        trm = max(trm, res[1])
    return tpm, trm


_VECINOS = [(dr, dc) for dr in range(-2, 3) for dc in range(-2, 3)
            if (dr, dc) != (0, 0) and math.gcd(abs(dr), abs(dc)) == 1]


def astar(sup: Superficie, p: Tuple[float, float], q: Tuple[float, float],
          margen: float) -> Optional[List[Tuple[float, float]]]:
    """Camino de menor costo anisotrópico entre p y q dentro de una ventana
    (bbox de p-q + margen). Devuelve coordenadas o None."""
    g = sup.grilla
    rs, cs = g.celda(*p)
    rg, cg = g.celda(*q)
    if not (g.dentro(rs, cs) and g.dentro(rg, cg)):
        return None
    if not (sup.transitable[rs, cs] and sup.transitable[rg, cg]):
        return None
    mr = int(math.ceil(margen / g.dy))
    mc = int(math.ceil(margen / g.dx))
    r0 = max(0, min(rs, rg) - mr)
    r1 = min(g.filas - 1, max(rs, rg) + mr)
    c0 = max(0, min(cs, cg) - mc)
    c1 = min(g.cols - 1, max(cs, cg) + mc)

    def h(r, c):
        return math.hypot((c - cg) * g.dx, (r - rg) * g.dy)

    inicio = (rs, cs)
    meta = (rg, cg)
    gcost: Dict[Tuple[int, int], float] = {inicio: 0.0}
    padre: Dict[Tuple[int, int], Tuple[int, int]] = {}
    abiertos = [(h(rs, cs), 0.0, inicio)]
    cerrados = set()
    tp2 = sup.tan_p ** 2
    tr2 = sup.tan_r ** 2
    while abiertos:
        _f, gc, nodo = heapq.heappop(abiertos)
        if nodo in cerrados:
            continue
        if nodo == meta:
            break
        cerrados.add(nodo)
        r, c = nodo
        for dr, dc in _VECINOS:
            nr, nc = r + dr, c + dc
            if nr < r0 or nr > r1 or nc < c0 or nc > c1:
                continue
            if (nr, nc) in cerrados:
                continue
            ex = dc * g.dx
            ny = -dr * g.dy
            L = math.hypot(ex, ny)
            ux, uy = ex / L, ny / L
            # celdas que atraviesa el paso (para saltos de caballo)
            celdas = [(nr, nc)]
            if abs(dr) == 2 or abs(dc) == 2:
                celdas.append((r + int(round(dr / 2.0 - 0.01)),
                               c + int(round(dc / 2.0 - 0.01))))
                celdas.append((r + int(round(dr / 2.0 + 0.01)),
                               c + int(round(dc / 2.0 + 0.01))))
            tpm = trm = 0.0
            ok = True
            for (ar, ac) in celdas + [(r, c)]:
                res = _paso_permitido(sup, ar, ac, ux, uy)
                if res is None:
                    ok = False
                    break
                tpm = max(tpm, res[0])
                trm = max(trm, res[1])
            if not ok:
                continue
            costo = L * (1.0 + tpm * tpm / tp2 + trm * trm / tr2)
            ng = gc + costo
            if ng < gcost.get((nr, nc), float("inf")):
                gcost[(nr, nc)] = ng
                padre[(nr, nc)] = nodo
                heapq.heappush(abiertos, (ng + h(nr, nc), ng, (nr, nc)))
    if meta not in gcost:
        return None
    camino = [meta]
    while camino[-1] != inicio:
        camino.append(padre[camino[-1]])
    camino.reverse()
    pts = [p] + [g.centro(r, c) for (r, c) in camino[1:-1]] + [q]
    return pts


def simplificar(sup: Superficie, pts: List[Tuple[float, float]]
                ) -> List[Tuple[float, float]]:
    """String pulling: desde cada vértice salta al más lejano visible."""
    if len(pts) <= 2:
        return list(pts)
    out = [pts[0]]
    i = 0
    while i < len(pts) - 1:
        j = len(pts) - 1
        while j > i + 1 and recta_transitable(sup, pts[i], pts[j]) is None:
            j -= 1
        out.append(pts[j])
        i = j
    return out


def radio_en_vertice(a, b, c) -> float:
    """Radio máximo de la curva (arco tangente a ambos tramos) que cabe en el
    vértice b usando como mucho la mitad del tramo más corto."""
    v1 = (b[0] - a[0], b[1] - a[1])
    v2 = (c[0] - b[0], c[1] - b[1])
    l1 = math.hypot(*v1)
    l2 = math.hypot(*v2)
    if l1 < 1e-9 or l2 < 1e-9:
        return float("inf")
    cosang = max(-1.0, min(1.0, (v1[0] * v2[0] + v1[1] * v2[1]) / (l1 * l2)))
    theta = math.acos(cosang)  # cambio de rumbo
    if theta < 1e-6:
        return float("inf")
    if theta > math.pi - 1e-6:
        return 0.0
    return (min(l1, l2) / 2.0) / math.tan(theta / 2.0)


def _longitud(pts) -> float:
    return sum(math.hypot(pts[i + 1][0] - pts[i][0], pts[i + 1][1] - pts[i][1])
               for i in range(len(pts) - 1))


def _clave_estacion(s: str):
    try:
        return (0, float(s), "")
    except (TypeError, ValueError):
        return (1, 0.0, str(s))


# ------------------------------------------------------------ reubicación

def _rumbos_por_linea(vps: Sequence[VPEntrada]) -> Dict[int, Tuple[float, float]]:
    """Rumbo inline (unitario) de cada VP según sus vecinos de la misma línea."""
    por_linea: Dict[str, List[int]] = {}
    for i, v in enumerate(vps):
        por_linea.setdefault(v.linea, []).append(i)
    rumbos: Dict[int, Tuple[float, float]] = {}
    for idxs in por_linea.values():
        idxs.sort(key=lambda i: _clave_estacion(vps[i].estacion))
        for k, i in enumerate(idxs):
            a = vps[idxs[k - 1]] if k > 0 else vps[i]
            b = vps[idxs[k + 1]] if k < len(idxs) - 1 else vps[i]
            dx, dy = b.x - a.x, b.y - a.y
            L = math.hypot(dx, dy)
            rumbos[i] = (dx / L, dy / L) if L > 1e-9 else (1.0, 0.0)
    return rumbos


def vibrable(sup: Superficie, perfil: PerfilVibro, x: float, y: float,
             excluido_fn: Optional[Callable[[float, float], bool]] = None
             ) -> Tuple[bool, float]:
    g = sup.grilla
    r, c = g.celda(x, y)
    if not g.dentro(r, c):
        return False, float("nan")
    pend = float(sup.pendiente_placa[r, c])
    if not sup.transitable[r, c] or not math.isfinite(pend):
        return False, pend
    if sup.vibrar_ok is not None and not sup.vibrar_ok[r, c]:
        return False, pend
    if pend > perfil.pendiente_vibrar_max:
        return False, pend
    if excluido_fn is not None and excluido_fn(x, y):
        return False, pend
    return True, pend


class _Vecindad:
    """Posiciones de los VPs por línea en una grilla hash, para verificar
    rápido la separación mínima a los VPs de OTRAS líneas (`sep_lineas`)."""

    def __init__(self, sep: float):
        self.sep = sep
        self.celda = max(sep, 1.0)
        self.pos: Dict[int, Tuple[float, float, str]] = {}
        self.grilla: Dict[Tuple[int, int], set] = {}

    def _c(self, x, y):
        return int(math.floor(x / self.celda)), int(math.floor(y / self.celda))

    def poner(self, k: int, x: float, y: float, linea: str):
        self.quitar(k)
        self.pos[k] = (x, y, linea)
        self.grilla.setdefault(self._c(x, y), set()).add(k)

    def quitar(self, k: int):
        viejo = self.pos.pop(k, None)
        if viejo is not None:
            self.grilla.get(self._c(viejo[0], viejo[1]), set()).discard(k)

    def libre(self, x: float, y: float, linea: str) -> bool:
        if self.sep <= 0:
            return True
        ci, cj = self._c(x, y)
        for di in (-1, 0, 1):
            for dj in (-1, 0, 1):
                for k in self.grilla.get((ci + di, cj + dj), ()):
                    ox, oy, ol = self.pos[k]
                    if ol != linea and math.hypot(x - ox, y - oy) < self.sep - 1e-9:
                        return False
        return True


def corredor_automatico(vps: Sequence[VPEntrada], fraccion: float = 0.45) -> float:
    """Medio ancho del corredor de cada línea de fuente: `fraccion` de la
    distancia típica entre líneas vecinas (perpendicular a su rumbo). Con una
    sola línea, sin límite (inf)."""
    por_linea: Dict[str, List[VPEntrada]] = {}
    for v in vps:
        por_linea.setdefault(v.linea, []).append(v)
    if len(por_linea) < 2:
        return math.inf
    c2 = s2 = 0.0
    centros = []
    for lst in por_linea.values():
        a = np.array([(v.x, v.y) for v in lst], dtype=float)
        centros.append(a.mean(axis=0))
        if len(lst) >= 2:
            c = a - a.mean(axis=0)
            w, vecs = np.linalg.eigh(c.T @ c)
            d = vecs[:, int(np.argmax(w))]
            ang = math.atan2(d[1], d[0])
            c2 += len(lst) * math.cos(2 * ang)
            s2 += len(lst) * math.sin(2 * ang)
    ang = 0.5 * math.atan2(s2, c2)
    ux, uy = math.cos(ang), math.sin(ang)
    perp = np.sort([-cx * uy + cy * ux for cx, cy in centros])
    d = np.diff(perp)
    d = d[d > 1.0]
    if d.size == 0:
        return math.inf
    return fraccion * float(np.median(d))


def _offsets_infill(params: ParamsReubicacion, paso: float):
    """Corrimientos candidatos para el infill (di inline, dj crossline),
    ordenados por distancia ponderada (el crossline pesa `peso_crossline`).
    En 2D (max_crossline = 0) sólo sobre la línea."""
    radio = max(0.0, params.max_infill)
    tres_d = params.max_crossline > 0
    # paso de la malla: el del DEM, agrandado si la malla quedara enorme
    p = paso
    while True:
        n = int(math.floor(radio / p + 1e-9))
        if (2 * n + 1) * ((2 * n + 1) if tres_d else 1) <= 1_500_000:
            break
        p *= 1.5
    k = np.arange(-n, n + 1, dtype=float) * p
    if tres_d:
        di, dj = np.meshgrid(k, k)
        di, dj = di.ravel(), dj.ravel()
    else:
        di, dj = k, np.zeros_like(k)
    dentro = np.hypot(di, dj) <= radio + 1e-9
    if params.corredor > 0 and math.isfinite(params.corredor):
        dentro &= np.abs(dj) <= params.corredor + 1e-9
    di, dj = di[dentro], dj[dentro]
    dw = np.hypot(di, dj * max(params.peso_crossline, 1e-6))
    orden = np.lexsort((np.abs(dj), dw))
    return di[orden], dj[orden], dw[orden]


def _mascara_infill(sup: Superficie, perfil: PerfilVibro, params: ParamsReubicacion) -> np.ndarray:
    """Celdas donde puede ir un VP de infill: transitables, con pendiente
    bajo la placa permitida y, con margen de seguridad, con todas las
    pendientes `margen_grados_infill` por debajo de los máximos y a
    `margen_dist_infill` m del terreno no apto (borde de barranca, barrera)."""
    mg = max(0.0, params.margen_grados_infill)
    placa_max = perfil.pendiente_vibrar_max - mg
    with np.errstate(invalid="ignore"):
        apto = sup.transitable & np.isfinite(sup.pendiente_placa) & (sup.pendiente_placa <= placa_max)
        if mg > 0:
            p = math.radians(max(0.0, perfil.pendiente_long_max - mg))
            r = math.radians(max(0.0, perfil.pendiente_lat_max - mg))
            tan_s = np.tan(np.radians(sup.pendiente))
            apto &= np.isfinite(tan_s) & (tan_s ** 2 <= math.tan(p) ** 2 + math.tan(r) ** 2)
    md = max(0.0, params.margen_dist_infill)
    if md > 0:
        apto = _erosionar(apto, max(1, _rad_celdas(md, sup.grilla)))
    if sup.vibrar_ok is not None:
        apto = apto & sup.vibrar_ok
    return apto


def _aplicar_infill(sup: Superficie, perfil: PerfilVibro, vps: Sequence[VPEntrada],
                    out: List[VPResultado], params: ParamsReubicacion,
                    excluido_fn: Optional[Callable[[float, float], bool]], paso: float,
                    rumbos: Dict[int, Tuple[float, float]], vec: Optional["_Vecindad"] = None) -> None:
    """Convierte los SKIP en INFILL (ver `ParamsReubicacion.infill`): cada
    uno va a la posición vibrable más cercana (inline, y en 3D también
    crossline con su peso), es decir pegada al borde de la zona donde no se
    puede entrar, y a no menos de `sep_infill` de los demás VPs vibrados de
    su línea."""
    skips = [k for k, r in enumerate(out) if r.estado == VP_SKIP]
    if not skips:
        return
    g = sup.grilla
    sep = max(0.0, params.sep_infill)
    di_all, dj_all, _dw = _offsets_infill(params, paso)
    apto = _mascara_infill(sup, perfil, params)
    ocupados: Dict[str, List[Tuple[float, float]]] = {}
    for r in out:
        if r.estado in (VP_OK, VP_MOVIDO):
            ocupados.setdefault(r.entrada.linea, []).append((r.x, r.y))

    def libre(linea, x, y):
        return all(math.hypot(x - ox, y - oy) >= sep - 1e-9 for ox, oy in ocupados.get(linea, ()))

    def candidatos(k):
        """Índices (en orden de cercanía) de los corrimientos que caen en
        terreno apto según el ráster; falta revisar exclusiones exactas."""
        v = vps[k]
        ux, uy = rumbos[k]
        cx, cy = uy, -ux
        xs = v.x + di_all * ux + dj_all * cx
        ys = v.y + di_all * uy + dj_all * cy
        cs = np.floor((xs - g.x0) / g.dx).astype(int)
        rs = np.floor((g.y0 - ys) / g.dy).astype(int)
        en = (rs >= 0) & (rs < g.filas) & (cs >= 0) & (cs < g.cols)
        ok = np.zeros(len(xs), dtype=bool)
        ok[en] = apto[rs[en], cs[en]]
        return np.nonzero(ok)[0], xs, ys

    pos_en_linea: Dict[int, Tuple[List[int], int]] = {}
    lineas_idx: Dict[str, List[int]] = {}
    for k, v in enumerate(vps):
        lineas_idx.setdefault(v.linea, []).append(k)
    for idxs in lineas_idx.values():
        idxs.sort(key=lambda k: _clave_estacion(vps[k].estacion))
        for p_, k in enumerate(idxs):
            pos_en_linea[k] = (idxs, p_)

    def buscar(k, con_sep):
        idx, xs, ys = candidatos(k)
        linea = vps[k].linea
        # primero, la zona por la que el vibro llega a sus vecinos de línea
        if sup.etiquetas is not None and idx.size:
            idxs_l, p_ = pos_en_linea[k]
            zonas = _etiquetas_vecinas(sup, out, idxs_l, p_)
            if zonas:
                rs = np.floor((g.y0 - ys[idx]) / g.dy).astype(int)
                cs = np.floor((xs[idx] - g.x0) / g.dx).astype(int)
                pref = np.isin(sup.etiquetas[rs, cs], list(zonas))
                idx = np.concatenate([idx[pref], idx[~pref]])
        for i in idx:
            x, y = float(xs[i]), float(ys[i])
            if excluido_fn is not None and excluido_fn(x, y):
                continue
            if con_sep and not libre(linea, x, y):
                continue
            if vec is not None and not vec.libre(x, y, linea):
                continue
            rr, cc = g.celda(x, y)
            return x, y, float(di_all[i]), float(dj_all[i]), float(sup.pendiente_placa[rr, cc])
        return None

    # Los más cercanos al borde primero: así se apilan desde el borde hacia
    # afuera y cada uno queda del lado más cercano del hueco.
    orden = []
    for k in skips:
        pos = buscar(k, False)
        orden.append((math.inf if pos is None else math.hypot(pos[2], pos[3] * params.peso_crossline), k))
    orden.sort()
    for d0, k in orden:
        if d0 == math.inf:
            continue
        pos = buscar(k, True)
        if pos is None:
            continue
        x, y, di, dj, pend = pos
        out[k] = VPResultado(vps[k], x, y, VP_INFILL, di, dj, pend)
        ocupados.setdefault(vps[k].linea, []).append((x, y))
        if vec is not None and params.sep_lineas > 0:
            vec.poner(k, x, y, vps[k].linea)


def _tramos_corridos(idx_linea: Sequence[int], out: Sequence[VPResultado], unir: int,
                     tol: float = 0.5) -> List[List[int]]:
    """Grupos de VPs (en orden de estación) corridos de costado (|crossline|
    > tol), uniendo grupos separados por hasta `unir` VPs que no lo están."""
    grupos: List[List[int]] = []
    actual: List[int] = []
    sin_corrimiento = 0
    for k in idx_linea:
        r = out[k]
        corrido = r.estado in (VP_MOVIDO, VP_INFILL) and abs(r.d_crossline) > tol
        if corrido:
            if actual and sin_corrimiento > unir:
                grupos.append(actual)
                actual = []
            actual.append(k)
            sin_corrimiento = 0
        elif actual:
            sin_corrimiento += 1
    if actual:
        grupos.append(actual)
    return grupos


def _optimizar_rutas(sup: Superficie, perfil: PerfilVibro, vps: Sequence[VPEntrada],
                     out: List[VPResultado], params: ParamsReubicacion,
                     excluido_fn: Optional[Callable[[float, float], bool]], paso: float,
                     rumbos: Dict[int, Tuple[float, float]], vec: Optional["_Vecindad"] = None) -> None:
    """Ver `ParamsReubicacion.optimizar_ruta`. Para cada grupo de VPs corridos
    de costado se busca el corrimiento crossline `d` (una ruta paralela a la
    línea) donde se pueden vibrar MÁS VPs del grupo (con corrimiento inline
    hasta el máximo); a igualdad, el más cercano a la línea. Los VPs que se
    pueden vibrar sobre esa ruta van ahí; el resto, a la posición válida más
    cercana a la ruta, siempre del mismo lado. Así el vibro recorre un solo
    desvío en vez de cruzar la línea para vibrar uno o dos puntos."""
    g = sup.grilla
    apto_normal = sup.transitable & np.isfinite(sup.pendiente_placa) & \
        (sup.pendiente_placa <= perfil.pendiente_vibrar_max)
    if sup.vibrar_ok is not None:
        apto_normal = apto_normal & sup.vibrar_ok
    apto_infill = _mascara_infill(sup, perfil, params) if params.infill else apto_normal
    sep = max(0.0, params.sep_infill)
    paso_d = max(paso, 1.0)
    ni = int(math.floor(params.max_inline / paso + 1e-9))
    di_inline = np.arange(-ni, ni + 1, dtype=float) * paso
    di_inline = di_inline[np.argsort(np.abs(di_inline), kind="stable")]
    di_all, dj_all, _dw = _offsets_infill(params, paso)

    por_linea: Dict[str, List[int]] = {}
    for k, v in enumerate(vps):
        por_linea.setdefault(v.linea, []).append(k)

    def celdas(xs, ys):
        cs = np.floor((xs - g.x0) / g.dx).astype(int)
        rs = np.floor((g.y0 - ys) / g.dy).astype(int)
        en = (rs >= 0) & (rs < g.filas) & (cs >= 0) & (cs < g.cols)
        return rs, cs, en

    def apto_en(mask, xs, ys):
        rs, cs, en = celdas(xs, ys)
        ok = np.zeros(xs.shape, dtype=bool)
        ok[en] = mask[rs[en], cs[en]]
        return ok

    for linea, idxs in por_linea.items():
        idxs.sort(key=lambda k: _clave_estacion(vps[k].estacion))
        for grupo in _tramos_corridos(idxs, out, max(0, params.unir_hueco)):
            if len(grupo) < 2:
                continue
            lados = {1 if out[k].d_crossline > 0 else -1 for k in grupo}
            dmax = max(abs(out[k].d_crossline) for k in grupo)
            if len(lados) == 1 and dmax <= params.max_crossline + 1e-9:
                continue  # ya están todos del mismo lado y dentro del máximo
            # zonas por las que se llega a los vecinos del grupo en la línea
            zonas = set()
            if sup.etiquetas is not None:
                p0 = idxs.index(grupo[0])
                p1 = idxs.index(grupo[-1])
                for j in list(range(p0 - 1, -1, -1))[:3] + list(range(p1 + 1, len(idxs)))[:3]:
                    if idxs[j] in grupo:
                        continue
                    r_ = out[idxs[j]]
                    if r_.estado in (VP_OK, VP_MOVIDO):
                        e = _etiqueta_en(sup, r_.x, r_.y)
                        if e > 0:
                            zonas.add(e)
            zona_mask = np.isin(sup.etiquetas, list(zonas)) if zonas else None
            # -- ruta: corrimiento d con más VPs vibrables (raster)
            # la ruta es un corrimiento crossline: hasta el máximo crossline (o
            # hasta donde ya están los VPs del grupo, si fueron más lejos en infill)
            tope = max(params.max_crossline, min(dmax, params.max_infill))
            if params.corredor > 0 and math.isfinite(params.corredor):
                tope = min(tope, params.corredor)
            nd = int(math.floor(tope / paso_d + 1e-9))
            ds = np.arange(-nd, nd + 1, dtype=float) * paso_d
            cuenta = np.zeros(ds.size, dtype=int)
            for k in grupo:
                v = vps[k]
                ux, uy = rumbos[k]
                cx, cy = uy, -ux
                mask = apto_infill if out[k].estado == VP_INFILL else apto_normal
                if zona_mask is not None:
                    mask = mask & zona_mask
                xs = v.x + di_inline[None, :] * ux + ds[:, None] * cx
                ys = v.y + di_inline[None, :] * uy + ds[:, None] * cy
                cuenta += apto_en(mask, xs, ys).any(axis=1)
            mejor = max(range(ds.size), key=lambda i: (cuenta[i], -abs(ds[i])))
            d_ruta = float(ds[mejor])
            lado = 1.0 if d_ruta > 0 else (-1.0 if d_ruta < 0 else
                                           (1.0 if sum(out[k].d_crossline for k in grupo) >= 0 else -1.0))
            # -- reubicar el grupo sobre la ruta / del mismo lado
            otros = [(out[j].x, out[j].y) for j in idxs
                     if j not in grupo and out[j].estado in (VP_OK, VP_MOVIDO, VP_INFILL)]
            nuevos: Dict[int, VPResultado] = {}
            for k in grupo:
                v = vps[k]
                ux, uy = rumbos[k]
                cx, cy = uy, -ux
                es_infill = out[k].estado == VP_INFILL
                mask = apto_infill if es_infill else apto_normal
                # distancia de cada candidato a la ruta, sólo del lado elegido
                lado_ok = (dj_all * lado >= -1e-9)
                di_c, dj_c = di_all[lado_ok], dj_all[lado_ok]
                costo = np.hypot(di_c, (dj_c - d_ruta) * params.peso_crossline)
                orden = np.argsort(costo, kind="stable")
                di_c, dj_c = di_c[orden], dj_c[orden]
                xs = v.x + di_c * ux + dj_c * cx
                ys = v.y + di_c * uy + dj_c * cy
                ok = np.nonzero(apto_en(mask, xs, ys))[0]
                if zona_mask is not None and ok.size:
                    pref = apto_en(zona_mask, xs[ok], ys[ok])
                    ok = np.concatenate([ok[pref], ok[~pref]])
                ocupados = otros + [(r.x, r.y) for r in nuevos.values()]
                elegido = None
                for i in ok:
                    x, y = float(xs[i]), float(ys[i])
                    if excluido_fn is not None and excluido_fn(x, y):
                        continue
                    if any(math.hypot(x - ox, y - oy) < sep - 1e-9 for ox, oy in ocupados):
                        continue
                    if vec is not None and not vec.libre(x, y, v.linea):
                        continue
                    elegido = (x, y, float(di_c[i]), float(dj_c[i]))
                    break
                if elegido is None:
                    continue  # se queda donde estaba
                x, y, di, dj = elegido
                rr, cc = g.celda(x, y)
                dentro = abs(di) <= params.max_inline + 1e-9 and abs(dj) <= params.max_crossline + 1e-9
                estado = VP_MOVIDO if dentro else VP_INFILL
                nuevos[k] = VPResultado(v, x, y, estado, di, dj, float(sup.pendiente_placa[rr, cc]))
            for k, r in nuevos.items():
                out[k] = r
                if vec is not None and params.sep_lineas > 0:
                    vec.poner(k, r.x, r.y, r.entrada.linea)


def reubicar_vps(sup: Superficie, perfil: PerfilVibro, vps: Sequence[VPEntrada],
                 params: ParamsReubicacion,
                 excluido_fn: Optional[Callable[[float, float], bool]] = None,
                 progreso: Optional[Callable[[float], bool]] = None
                 ) -> List[VPResultado]:
    g = sup.grilla
    paso = params.paso if params.paso > 0 else max(0.5, 0.5 * min(g.dx, g.dy))
    # Corredor de la línea: ningún corrimiento crossline invade a las vecinas.
    corr = corredor_automatico(vps) if params.corredor < 0 else (math.inf if params.corredor == 0 else params.corredor)
    params = replace(params, corredor=corr if math.isfinite(corr) else 0.0,
                     max_crossline=min(params.max_crossline, corr))
    ni = int(math.floor(params.max_inline / paso + 1e-9))
    nc = int(math.floor(params.max_crossline / paso + 1e-9))
    cand = []
    for i in range(-ni, ni + 1):
        for j in range(-nc, nc + 1):
            di, dj = i * paso, j * paso
            cand.append((math.hypot(di, dj * params.peso_crossline),
                         abs(j), abs(i), di, dj))
    cand.sort()
    rumbos = _rumbos_por_linea(vps)
    vec = _Vecindad(max(0.0, params.sep_lineas))
    if params.sep_lineas > 0:
        for k, v in enumerate(vps):
            vec.poner(k, v.x, v.y, v.linea)
    out: List[VPResultado] = []
    total = max(1, len(vps))
    for k, v in enumerate(vps):
        if progreso is not None and k % 50 == 0 and progreso(k / total):
            break
        r, c = g.celda(v.x, v.y)
        if not g.dentro(r, c) or not math.isfinite(g.z[r, c]):
            out.append(VPResultado(v, v.x, v.y, VP_FUERA_DEM))
            continue
        ux, uy = rumbos[k]
        cx, cy = uy, -ux  # perpendicular (crossline, a la derecha)
        elegido = None
        pend0 = float("nan")
        for _d, _aj, _ai, di, dj in cand:
            x = v.x + di * ux + dj * cx
            y = v.y + di * uy + dj * cy
            ok, pend = vibrable(sup, perfil, x, y, excluido_fn)
            if di == 0 and dj == 0:
                pend0 = pend
            if ok and (di == 0 and dj == 0 or vec.libre(x, y, v.linea)):
                elegido = (x, y, di, dj, pend)
                break
        if elegido is None:
            vec.quitar(k)
            out.append(VPResultado(v, v.x, v.y, VP_SKIP, pendiente=pend0))
            continue
        x, y, di, dj, pend = elegido
        if params.sep_lineas > 0:
            vec.poner(k, x, y, v.linea)
        estado = VP_OK if (di == 0 and dj == 0) else VP_MOVIDO
        out.append(VPResultado(v, x, y, estado, di, dj, pend))
    if params.infill and len(out) == len(vps):
        _aplicar_infill(sup, perfil, vps, out, params, excluido_fn, paso, rumbos, vec)
    if params.optimizar_ruta and params.max_crossline > 0 and len(out) == len(vps):
        _optimizar_rutas(sup, perfil, vps, out, params, excluido_fn, paso, rumbos, vec)
    return out


# ------------------------------------------------------------------ tracks

def _medir(sup: Superficie, pts) -> Tuple[float, float]:
    tpm = trm = 0.0
    for i in range(len(pts) - 1):
        res = recta_transitable(sup, pts[i], pts[i + 1])
        if res is not None:
            tpm = max(tpm, res[0])
            trm = max(trm, res[1])
    return math.degrees(math.atan(tpm)), math.degrees(math.atan(trm))


def _ordenar_sobre_linea(lst: Sequence[VPResultado]) -> List[VPResultado]:
    """VPs vibrados de una línea en el orden en que el vibro los recorre:
    por estación, salvo que haya INFILL (que puede quedar del otro lado del
    obstáculo que su estación original); entonces por la posición
    proyectada sobre el rumbo general de la línea."""
    por_est = sorted(lst, key=lambda v: _clave_estacion(v.entrada.estacion))
    if not any(v.estado == VP_INFILL for v in por_est) or len(por_est) < 2:
        return por_est
    a, b = por_est[0].entrada, por_est[-1].entrada
    dx, dy = b.x - a.x, b.y - a.y
    L = math.hypot(dx, dy)
    if L < 1e-9:
        return por_est
    ux, uy = dx / L, dy / L
    return sorted(por_est, key=lambda v: ((v.x - a.x) * ux + (v.y - a.y) * uy,
                                          _clave_estacion(v.entrada.estacion)))


def _cruzan(a, b, c, d) -> bool:
    def orient(p, q, r):
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    o1, o2, o3, o4 = orient(a, b, c), orient(a, b, d), orient(c, d, a), orient(c, d, b)
    return (o1 * o2 < 0) and (o3 * o4 < 0)


def _orden_recorrido(lst: Sequence[VPResultado], ventana: int = 12, pasadas: int = 8) -> List[VPResultado]:
    """Orden en que el vibro recorre los VPs de una línea (v2.87.1): primero
    a lo largo de la línea (`_ordenar_sobre_linea`) y después se mejora con
    2-opt en ventanas cortas: se invierte un tramo de la secuencia si así el
    recorrido es más corto. Saca los cruces y las idas y vueltas en grupos de
    VPs corridos (p. ej. columnas de infill: los recorre en serpentina en vez
    de en zigzag). El primer y el último VP no se mueven."""
    orden = _ordenar_sobre_linea(lst)
    n = len(orden)
    if n < 4:
        return orden
    pts = [(v.x, v.y) for v in orden]

    def d(i, j):
        return math.hypot(pts[i][0] - pts[j][0], pts[i][1] - pts[j][1])

    idx = list(range(n))
    for _ in range(pasadas):
        mejoro = False
        for i in range(0, n - 2):
            for j in range(i + 2, min(n - 1, i + 1 + ventana)):
                a, b, c, e = idx[i], idx[i + 1], idx[j], idx[j + 1]
                antes = d(a, b) + d(c, e)
                despues = d(a, c) + d(b, e)
                if despues < antes - 1e-6:
                    idx[i + 1:j + 1] = idx[i + 1:j + 1][::-1]
                    mejoro = True
        if not mejoro:
            break
    return [orden[k] for k in idx]


def trazar_tracks(sup: Superficie, perfil: PerfilVibro,
                  vps: Sequence[VPResultado], margen_min: float = 150.0,
                  desvio_max: float = 1500.0,
                  progreso: Optional[Callable[[float], bool]] = None
                  ) -> List[Tramo]:
    por_linea: Dict[str, List[VPResultado]] = {}
    for v in vps:
        if v.estado in (VP_OK, VP_MOVIDO, VP_INFILL):
            por_linea.setdefault(v.entrada.linea, []).append(v)
    tramos: List[Tramo] = []
    total = max(1, sum(max(0, len(vs) - 1) for vs in por_linea.values()))
    hechos = 0
    for linea in sorted(por_linea, key=_clave_estacion):
        lst = _orden_recorrido(por_linea[linea])
        tramos_linea: List[Tramo] = []
        for a, b in zip(lst, lst[1:]):
            hechos += 1
            if progreso is not None and hechos % 20 == 0 and progreso(hechos / total):
                return tramos
            p = (a.x, a.y)
            q = (b.x, b.y)
            recta = math.hypot(q[0] - p[0], q[1] - p[1])
            if recta_transitable(sup, p, q) is not None:
                pts = [p, q]
                metodo = METODO_DIRECTO
            else:
                metodo = METODO_ASTAR
                pts = None
                base = max(margen_min, recta)
                margenes = [m for m in (base, base * 3.0) if m < desvio_max] + [desvio_max]
                # Misma zona conexa: hay un camino seguro por el DEM aunque
                # sea largo -> se busca con más margen antes de rendirse.
                za, zb = _etiqueta_en(sup, *p), _etiqueta_en(sup, *q)
                if za > 0 and za == zb:
                    margenes += [desvio_max * 2.0, desvio_max * 4.0]
                elif za > 0 and zb > 0:
                    margenes = []  # zonas sin conexión por el DEM: no hay camino, no se busca
                for margen in margenes:
                    pts = astar(sup, p, q, margen)
                    if pts is not None:
                        break
                if pts is not None:
                    pts = simplificar(sup, pts)
            if pts is None:
                tramos_linea.append(Tramo(linea, a.entrada.estacion, b.entrada.estacion,
                                          [p, q], SEG_SIN_PASO, metodo, recta, recta=recta))
                continue
            cab, rol = _medir(sup, pts)
            tramos_linea.append(Tramo(linea, a.entrada.estacion, b.entrada.estacion,
                                      pts, SEG_OK, metodo, _longitud(pts), cab, rol,
                                      recta=recta))
        # radio de giro: vértices internos de cada tramo y uniones entre tramos
        for i, t in enumerate(tramos_linea):
            if t.estado == SEG_SIN_PASO:
                continue
            pts = list(t.coords)
            if i > 0 and tramos_linea[i - 1].estado != SEG_SIN_PASO:
                pts = [tramos_linea[i - 1].coords[-2]] + pts
            if i < len(tramos_linea) - 1 and tramos_linea[i + 1].estado != SEG_SIN_PASO:
                pts = pts + [tramos_linea[i + 1].coords[1]]
            rmin = min((radio_en_vertice(pts[k - 1], pts[k], pts[k + 1])
                        for k in range(1, len(pts) - 1)), default=float("inf"))
            t.radio_min = rmin
            if rmin < perfil.radio_giro_min:
                t.estado = SEG_GIRO
        tramos.extend(tramos_linea)
    return tramos


class _Camino:
    """Polilínea con distancia acumulada, para ubicar puntos a lo largo."""

    def __init__(self, pts: Sequence[Tuple[float, float]]):
        limpio = [pts[0]]
        for p in pts[1:]:
            if math.hypot(p[0] - limpio[-1][0], p[1] - limpio[-1][1]) > 1e-9:
                limpio.append(p)
        self.pts = limpio
        self.acum = [0.0]
        for a, b in zip(limpio, limpio[1:]):
            self.acum.append(self.acum[-1] + math.hypot(b[0] - a[0], b[1] - a[1]))
        self.largo = self.acum[-1]

    def punto(self, s: float) -> Tuple[float, float]:
        s = min(max(s, 0.0), self.largo)
        i = max(0, min(len(self.acum) - 2, int(np.searchsorted(self.acum, s, side="right")) - 1))
        a, b = self.pts[i], self.pts[i + 1]
        tramo = self.acum[i + 1] - self.acum[i]
        f = 0.0 if tramo <= 0 else (s - self.acum[i]) / tramo
        return a[0] + f * (b[0] - a[0]), a[1] + f * (b[1] - a[1])


def _sueltos(res: Sequence[VPResultado], tramos: Sequence[Tramo]) -> Tuple[Dict[str, set], Dict[str, set]]:
    """(estaciones sueltas por línea, índices de tramos aislados por línea):
    VPs SKIP y VPs de pedazos de línea cortados por SIN_PASO de los dos lados."""
    sueltas: Dict[str, set] = {}
    aislados: Dict[str, set] = {}
    for r in res:
        if r.estado == VP_SKIP:
            sueltas.setdefault(r.entrada.linea, set()).add(r.entrada.estacion)
    por_linea: Dict[str, List[Tramo]] = {}
    for t in tramos:
        por_linea.setdefault(t.linea, []).append(t)
    for linea, lst in por_linea.items():
        cortes = [i for i, t in enumerate(lst) if t.estado == SEG_SIN_PASO]
        for a, b in zip(cortes, cortes[1:]):
            for k in range(a + 1, b):
                aislados.setdefault(linea, set()).add(k)
            for k in range(a + 1, b + 1):
                sueltas.setdefault(linea, set()).add(lst[k].est_desde)
    return sueltas, aislados


def redistribuir_sobre_tracks(sup: Superficie, perfil: PerfilVibro, vps: Sequence[VPEntrada],
                              res: List[VPResultado], tramos: Sequence[Tramo],
                              params: ParamsReubicacion,
                              excluido_fn: Optional[Callable[[float, float], bool]] = None) -> set:
    """Último recurso (ver `ParamsReubicacion.redistribuir`): sólo para los
    VPs que quedaron SKIP o sin acceso (entre dos tramos SIN_PASO) después de
    la reubicación y el infill. Cada uno se ubica SOBRE el track del vibro de
    su propia línea (en los tramos con paso), en el lugar vibrable más cercano
    a su posición original, dentro del corredor de la línea y de la distancia
    máxima de infill, y separado de los demás VPs de la línea por al menos
    casi medio intervalo. Los demás VPs no se tocan. Devuelve las líneas que
    cambiaron (para volver a trazar su track)."""
    sueltas, aislados = _sueltos(res, tramos)
    if not sueltas:
        return set()
    idx_de = {(r.entrada.linea, r.entrada.estacion): k for k, r in enumerate(res)}
    rumbos = _rumbos_por_linea(vps)
    corr = params.corredor if params.corredor > 0 else math.inf
    if params.corredor < 0:
        corr = corredor_automatico(vps)
    paso = max(1.0, 0.5 * min(sup.grilla.dx, sup.grilla.dy))
    por_linea_t: Dict[str, List[Tramo]] = {}
    for t in tramos:
        por_linea_t.setdefault(t.linea, []).append(t)
    vec = _Vecindad(max(0.0, params.sep_lineas))
    if params.sep_lineas > 0:
        for k, r in enumerate(res):
            if r.estado in (VP_OK, VP_MOVIDO, VP_INFILL):
                vec.poner(k, r.x, r.y, r.entrada.linea)
    cambiadas = set()
    for linea, estaciones in sueltas.items():
        ent = sorted([v for v in vps if v.linea == linea], key=lambda v: _clave_estacion(v.estacion))
        dist = [math.hypot(b.x - a.x, b.y - a.y) for a, b in zip(ent, ent[1:])]
        dist = [d for d in dist if d > 1e-6]
        intervalo = float(np.median(dist)) if dist else 0.0
        sep = max(params.sep_infill, 0.45 * intervalo)
        # puntos candidatos sobre los tramos con paso (no aislados) de la línea
        cand: List[Tuple[float, float]] = []
        for i, t in enumerate(por_linea_t.get(linea, [])):
            if t.estado == SEG_SIN_PASO or i in aislados.get(linea, set()):
                continue
            camino = _Camino(t.coords)
            n = int(camino.largo // paso)
            cand.extend(camino.punto(j * paso) for j in range(1, n))
        if not cand:
            continue
        cxy = np.array(cand)
        ocupados = [(r.x, r.y) for r in res if r.entrada.linea == linea
                    and r.estado in (VP_OK, VP_MOVIDO, VP_INFILL) and r.entrada.estacion not in estaciones]
        objetivos = sorted(estaciones, key=lambda e: _clave_estacion(e))
        for est in objetivos:
            k = idx_de.get((linea, est))
            if k is None:
                continue
            e = res[k].entrada
            ux, uy = rumbos[k]
            dx, dy = cxy[:, 0] - e.x, cxy[:, 1] - e.y
            dj = dx * uy - dy * ux
            d = np.hypot(dx, dy)
            ok = (d <= params.max_infill + 1e-9) & (np.abs(dj) <= corr + 1e-9)
            for i in np.argsort(np.where(ok, d, np.inf)):
                if not ok[i]:
                    break
                x, y = float(cxy[i, 0]), float(cxy[i, 1])
                if any(math.hypot(x - ox, y - oy) < sep - 1e-9 for ox, oy in ocupados):
                    continue
                if not vec.libre(x, y, linea):
                    continue
                valido, pend = vibrable(sup, perfil, x, y, excluido_fn)
                if not valido:
                    continue
                di = dx[i] * ux + dy[i] * uy
                res[k] = VPResultado(e, x, y, VP_INFILL, float(di), float(dj[i]), pend)
                ocupados.append((x, y))
                if params.sep_lineas > 0:
                    vec.poner(k, x, y, linea)
                cambiadas.add(linea)
                break
    return cambiadas


def planificar(grilla: Grilla, vps: Sequence[VPEntrada], perfil: PerfilVibro,
               params: ParamsReubicacion, exclusion: Optional[np.ndarray] = None,
               excluido_fn: Optional[Callable[[float, float], bool]] = None,
               progreso: Optional[Callable[[float], bool]] = None,
               area_min_isla: float = 20000.0, desvio_max: float = 1500.0,
               min_vps_zona: int = 0, zona_vibrar: Optional[np.ndarray] = None,
               suavizado_dem: float = 0.0):
    """Flujo completo. Devuelve (superficie, vps_resultado, tramos).

    `exclusion` (máscara ráster) son las BARRERAS de tránsito: el vibro no
    puede pasar ni vibrar ahí. `excluido_fn(x, y)` decide dónde no se puede
    VIBRAR (offsets a ductos, pozos, casas... más las barreras); un ducto no
    es una barrera: se cruza, pero no se vibra cerca.
    `desvio_max` (m) limita cuánto se aleja la búsqueda A* de la recta
    entre VPs antes de dar el tramo por SIN_PASO.

    Las zonas transitables conexas de menos de `area_min_isla` m² (por
    defecto 2 ha; 0 = no quitar) se consideran inalcanzables: un VP sobre
    una "isla" plana rodeada de barrancas se reubica o queda SKIP. Con
    `min_vps_zona` > 0, además, las zonas aisladas con menos VPs que eso se
    consideran sin acceso (ver `quitar_zonas_inaccesibles`)."""
    sup = preparar_superficie(grilla, perfil, exclusion, suavizado_dem)
    if zona_vibrar is not None:
        sup.vibrar_ok = np.asarray(zona_vibrar, dtype=bool)
    quitar_islas(sup, area_min_isla)
    quitar_zonas_inaccesibles(sup, vps, min_vps_zona)

    def _p(a, b):
        if progreso is None:
            return None
        return lambda f: progreso(a + (b - a) * f)

    res = reubicar_vps(sup, perfil, vps, params, excluido_fn, _p(0.05, 0.35))
    tramos = trazar_tracks(sup, perfil, res, desvio_max=desvio_max,
                           progreso=_p(0.35, 0.85 if params.redistribuir else 1.0))
    if params.redistribuir:
        cambiadas = redistribuir_sobre_tracks(sup, perfil, vps, res, tramos, params, excluido_fn)
        if cambiadas:
            nuevos = trazar_tracks(sup, perfil, [r for r in res if r.entrada.linea in cambiadas],
                                   desvio_max=desvio_max, progreso=_p(0.85, 1.0))
            tramos = [t for t in tramos if t.linea not in cambiadas] + nuevos
            orden = {ln: i for i, ln in enumerate(sorted({r.entrada.linea for r in res}, key=_clave_estacion))}
            tramos.sort(key=lambda t: orden.get(t.linea, 0))
    return sup, res, tramos


def _vps_sin_acceso(vps: Sequence[VPResultado], tramos: Sequence[Tramo]) -> int:
    """VPs vibrados a los que el vibro no llega: los de un pedazo de línea
    cortado por tramos SIN_PASO de los dos lados (p. ej. una meseta con
    barrancas alrededor), incluido un VP suelto entre dos SIN_PASO."""
    por_linea: Dict[str, List[Tramo]] = {}
    for t in tramos:
        por_linea.setdefault(t.linea, []).append(t)
    n = 0
    for lst in por_linea.values():
        cortes = [i for i, t in enumerate(lst) if t.estado == SEG_SIN_PASO]
        for a, b in zip(cortes, cortes[1:]):
            # VPs entre el corte a y el b: desde el final de a hasta el inicio de b
            n += (b - a)
    return n


def resumen(vps: Sequence[VPResultado], tramos: Sequence[Tramo]) -> Dict[str, float]:
    n = len(vps)
    cuenta = {e: sum(1 for v in vps if v.estado == e)
              for e in (VP_OK, VP_MOVIDO, VP_INFILL, VP_SKIP, VP_FUERA_DEM, VP_FUERA_BLOQUE)}
    movidos = [v.desplazamiento for v in vps if v.estado == VP_MOVIDO]
    infill = [v.desplazamiento for v in vps if v.estado == VP_INFILL]
    km = sum(t.longitud for t in tramos if t.estado != SEG_SIN_PASO) / 1000.0
    recta = sum(t.recta for t in tramos if t.estado != SEG_SIN_PASO) / 1000.0
    return {
        "vps": n,
        "ok": cuenta[VP_OK],
        "movidos": cuenta[VP_MOVIDO],
        "infill": cuenta[VP_INFILL],
        "infill_desplaz_max": max(infill) if infill else 0.0,
        "skip": cuenta[VP_SKIP],
        "fuera_dem": cuenta[VP_FUERA_DEM],
        "fuera_bloque": cuenta[VP_FUERA_BLOQUE],
        "desplaz_medio": (sum(movidos) / len(movidos)) if movidos else 0.0,
        "desplaz_max": max(movidos) if movidos else 0.0,
        "tramos": len(tramos),
        "tramos_astar": sum(1 for t in tramos if t.metodo == METODO_ASTAR),
        "tramos_sin_paso": sum(1 for t in tramos if t.estado == SEG_SIN_PASO),
        "tramos_giro": sum(1 for t in tramos if t.estado == SEG_GIRO),
        "sin_acceso": _vps_sin_acceso(vps, tramos),
        "km_track": km,
        "km_recta": recta,
    }
