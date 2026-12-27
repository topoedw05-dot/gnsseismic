"""Modelo de velocidades VEL-Ar v2.0 (IGN Argentina / Ohio State University):
cambio de época de coordenadas GNSS en Argentina.

Módulo puro (sin Qt/QGIS), con pruebas en `test_gnsseismic.py`.

Por qué existe: en el centro-oeste argentino (Mendoza, Neuquén, San Juan...)
los sismos de Maule (27-feb-2010, época 2010.159) e Illapel (16-sep-2015, época
2015.710) rompieron el movimiento lineal de la corteza, y los modelos de
velocidades lineales como VEMOS no sirven allí (ver el Manual VEL-Ar v2.0 del
IGN). VEL-Ar modela la trayectoria completa del punto:

    X(t) = X0 + v·(t - t0) + Σ_sismos [ b·1(t >= tj) + a·log10(1 + (t - tj)/T) ]

con v la velocidad intersísmica, b el salto cosísmico y a la amplitud de la
deformación postsísmica de cada sismo (T = 0.5 años). El cambio de época entre
`ti` y `tf` es la diferencia de las trayectorias en ambas épocas.

Las cinco grillas (`velar_data/`) son las del IGN. Desde la v2.98.0 el cálculo
sigue paso a paso el programa publicado por el IGN (`velar.py`,
https://github.com/fjfernandezc/VEL-Ar) y reproduce su calculadora en línea a
décimas de milímetro (ver `TestVelArCalculadoraIGN`):

* Interpolación: se buscan los 4 nodos más cercanos de cada grilla (distancia
  sobre la esfera), se pasan a UTM con el meridiano central en el punto y se
  ajusta un PLANO por mínimos cuadrados (los 4 con el mismo peso); el valor es
  el del plano en el punto. Hasta la v2.97.2 se usaba la ponderación por la
  inversa del cuadrado de la distancia, que daba hasta ~1 cm de diferencia.
* Cortes: la deformación postsísmica vale 0 si el nodo más cercano está a más de
  13.5 km (Maule) o 12 km (Illapel); el salto cosísmico de Maule sólo se aplica
  entre 45°S-25°S y 75°W-55°W.
* Marco: las coordenadas están en POSGAR07b (cercano a IGS14). Cuando la época
  destino es 2006.632 se entrega además POSGAR07 con una transformación de 7
  parámetros; si la época inicial es 2006.632 la entrada se toma como POSGAR07.
* Altura: el modelo es horizontal, pero el paso POSGAR07b -> POSGAR07 la mueve
  ~1 cm (`h_p07`), igual que en la calculadora.
"""

import heapq
import math
import os
from typing import Dict, List, Optional, Tuple

_A = 6378137.0
_F = 1.0 / 298.257223563
_E2 = _F * (2.0 - _F)
_EP2 = _E2 / (1.0 - _E2)

EPOCA_POSGAR07 = 2006.632
T_MAULE = 2010.1589
T_ILLAPEL = 2015.7096
T_RELAJACION = 0.5          # años (constante T de la deformación postsísmica)
RADIO_KM = 6371.0           # esfera con la que el IGN busca los nodos cercanos
CORTE_KM = {"log_maule": 13.5, "log_illapel": 12.0}  # nodo más cercano a más de esto = sin aporte
EXTRAPOLACION_MAX = {"lin": 0.0025}  # m/año; en las demás grillas, EXTRAPOLACION_MAX_M
EXTRAPOLACION_MAX_M = 0.05
VALOR_DESPRECIABLE_M = 0.005
CAJA_COS_MAULE = (-45.0, -25.0, -75.0, -55.0)        # lat mín/máx, lon mín/máx del salto de Maule
COBERTURA_MAX_KM = 80.0     # nodo de la grilla lineal más cercano a más de esto = fuera de Argentina

ARCHIVOS = {
    "lin": "vel-ar-lin.txt",
    "cos_maule": "vel-ar-cos-maule.txt",
    "cos_illapel": "vel-ar-cos-illapel.txt",
    "log_maule": "vel-ar-log-maule.txt",
    "log_illapel": "vel-ar-log-illapel.txt",
}

# Transformación POSGAR07b -> POSGAR07 (7 parámetros, rotaciones pequeñas),
# los del programa del IGN (mm, 1e-9 y 1e-9 rad):
# dX = T + s·X + R × X     (X en metros, geocéntrico)
_HELMERT_T = (-0.00103, -0.00100, -0.00062)
_HELMERT_S = 1.8101e-9
_HELMERT_R = (7.2e-10, -4.4e-10, 5.0e-11)


# --------------------------------------------------------------------------
# Geometría
# --------------------------------------------------------------------------
def geodetica_a_geocentrica(lat: float, lon: float, h: float = 0.0) -> Tuple[float, float, float]:
    p, lam = math.radians(lat), math.radians(lon)
    n = _A / math.sqrt(1.0 - _E2 * math.sin(p) ** 2)
    return ((n + h) * math.cos(p) * math.cos(lam), (n + h) * math.cos(p) * math.sin(lam),
            (n * (1.0 - _E2) + h) * math.sin(p))


def geocentrica_a_geodetica(x: float, y: float, z: float) -> Tuple[float, float, float]:
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    lat = math.atan2(z, p * (1.0 - _E2))
    h = 0.0
    for _ in range(10):
        n = _A / math.sqrt(1.0 - _E2 * math.sin(lat) ** 2)
        h = p / math.cos(lat) - n
        nueva = math.atan2(z, p * (1.0 - _E2 * n / (n + h)))
        if abs(nueva - lat) < 1e-15:
            lat = nueva
            break
        lat = nueva
    return math.degrees(lat), math.degrees(lon), h


def _utm(lat: float, lon: float, lon0: float, k0: float = 0.9996) -> Tuple[float, float]:
    """(este, norte) UTM en metros (sin falsos orígenes) con meridiano central `lon0`."""
    phi = math.radians(lat)
    dl = math.radians(lon - lon0)
    s, c, t = math.sin(phi), math.cos(phi), math.tan(phi)
    n = _A / math.sqrt(1.0 - _E2 * s * s)
    t2, c2, a = t * t, _EP2 * c * c, dl * c
    e4, e6 = _E2 * _E2, _E2 ** 3
    m = _A * ((1 - _E2 / 4 - 3 * e4 / 64 - 5 * e6 / 256) * phi
              - (3 * _E2 / 8 + 3 * e4 / 32 + 45 * e6 / 1024) * math.sin(2 * phi)
              + (15 * e4 / 256 + 45 * e6 / 1024) * math.sin(4 * phi)
              - (35 * e6 / 3072) * math.sin(6 * phi))
    x = k0 * n * (a + (1 - t2 + c2) * a ** 3 / 6 + (5 - 18 * t2 + t2 * t2 + 72 * c2 - 58 * _EP2) * a ** 5 / 120)
    y = k0 * (m + n * t * (a * a / 2 + (5 - t2 + 9 * c2 + 4 * c2 * c2) * a ** 4 / 24
                           + (61 - 58 * t2 + t2 * t2 + 600 * c2 - 330 * _EP2) * a ** 6 / 720))
    return x, y


def _neu_a_xyz(lat: float, lon: float, n: float, e: float, u: float) -> Tuple[float, float, float]:
    p, lam = math.radians(lat), math.radians(lon)
    sp, cp, sl, cl = math.sin(p), math.cos(p), math.sin(lam), math.cos(lam)
    return (-sl * e - sp * cl * n + cp * cl * u,
            cl * e - sp * sl * n + cp * sl * u,
            cp * n + sp * u)


def _helmert(x: float, y: float, z: float, signo: float) -> Tuple[float, float, float]:
    """POSGAR07b -> POSGAR07 (signo = +1) o inversa (signo = -1)."""
    tx, ty, tz = _HELMERT_T
    rx, ry, rz = _HELMERT_R
    s = _HELMERT_S
    dx = tx + s * x + (-rz * y + ry * z)
    dy = ty + s * y + (rz * x - rx * z)
    dz = tz + s * z + (-ry * x + rx * y)
    return x + signo * dx, y + signo * dy, z + signo * dz


# --------------------------------------------------------------------------
# Grillas
# --------------------------------------------------------------------------
def _distancia_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distancia sobre la esfera (haversine), como la calcula el IGN."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    a = (math.sin((p2 - p1) / 2) ** 2
         + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
    return 2.0 * RADIO_KM * math.asin(min(1.0, math.sqrt(a)))


class SinPlanoError(ValueError):
    """Los 4 nodos más cercanos no permiten un valor creíble en el punto."""


class _Grilla:
    """Nodos (lat, lon, componente norte, componente este) con un índice por
    celdas de 1 grado para buscar los 4 más cercanos sin recorrer todo."""

    def __init__(self, nodos: List[Tuple[float, float, float, float]], extrapolacion_max: float = EXTRAPOLACION_MAX_M):
        self.nodos = nodos
        self.extrapolacion_max = extrapolacion_max
        self.lats = [n[0] for n in nodos]
        self.lons = [n[1] for n in nodos]
        self.indice: Dict[Tuple[int, int], List[int]] = {}
        for i, (lat, lon, _, _) in enumerate(nodos):
            self.indice.setdefault((math.floor(lat), math.floor(lon)), []).append(i)

    def cuatro_cercanos(self, lat: float, lon: float, max_km: Optional[float] = None) -> List[Tuple[float, int]]:
        """[(distancia en km, índice)] de los 4 nodos más cercanos, en orden. Con
        `max_km`, lista vacía si ni el más cercano está a esa distancia."""
        cy, cx = math.floor(lat), math.floor(lon)
        coslat = math.cos(math.radians(lat))
        cerca: List[Tuple[float, int]] = []
        for radio in range(1, 61):
            cand = [i for iy in range(cy - radio, cy + radio + 1) for ix in range(cx - radio, cx + radio + 1)
                    for i in self.indice.get((iy, ix), ())]
            if len(cand) > 12:  # preselección barata en grados; la distancia real decide después
                cand = heapq.nsmallest(12, cand, key=lambda i: (self.nodos[i][0] - lat) ** 2
                                       + (coslat * (self.nodos[i][1] - lon)) ** 2)
            cerca = heapq.nsmallest(4, ((_distancia_km(lat, lon, *self.nodos[i][:2]), i) for i in cand))
            # Todo nodo fuera de las celdas revisadas está al menos a `radio` grados
            # en latitud o en longitud: con esto no se pierde ninguno más cercano.
            seguro = radio * 111.0 * math.cos(math.radians(min(89.0, abs(lat) + radio + 1)))
            if max_km is not None and seguro >= max_km and (not cerca or cerca[0][0] > max_km):
                return []
            if len(cerca) == 4 and cerca[-1][0] <= seguro:
                break
        return cerca

    def interpolar(self, lat: float, lon: float, corte_km: Optional[float] = None) -> Optional[Tuple[float, float]]:
        """(componente norte, componente este) del plano ajustado a los 4 nodos
        más cercanos, evaluado en el punto. None si el más cercano está a más de
        `corte_km`.

        `SinPlanoError` si el plano no sirve: nodos alineados, o un punto tan
        afuera de sus nodos que el valor se dispara (en la costa y el mar de
        Chile el programa del IGN llega a dar metros; en Argentina no pasa)."""
        c = self.cuatro_cercanos(lat, lon, corte_km)
        if len(c) < 4:
            return None
        x0, y0 = _utm(lat, lon, lon)
        # Coordenadas (km) relativas al punto: el valor buscado es el término
        # independiente del plano, una combinación lineal de los 4 nodos.
        xy = []
        for _, i in c:
            x, y = _utm(self.nodos[i][0], self.nodos[i][1], lon)
            xy.append(((x - x0) / 1000.0, (y - y0) / 1000.0))
        mx, my = sum(p[0] for p in xy) / 4.0, sum(p[1] for p in xy) / 4.0
        sxx = sum((p[0] - mx) ** 2 for p in xy)
        syy = sum((p[1] - my) ** 2 for p in xy)
        sxy = sum((p[0] - mx) * (p[1] - my) for p in xy)
        det = sxx * syy - sxy * sxy
        if det <= 1e-6 * (sxx + syy) ** 2:
            if all(abs(v) < VALOR_DESPRECIABLE_M for _, i in c for v in self.nodos[i][2:]):
                return 0.0, 0.0
            raise SinPlanoError("nodos alineados")
        vn = ve = 0.0
        for (x, y), (_, i) in zip(xy, c):
            dx, dy = x - mx, y - my
            peso = 0.25 - (mx * (syy * dx - sxy * dy) + my * (sxx * dy - sxy * dx)) / det
            vn += peso * self.nodos[i][2]
            ve += peso * self.nodos[i][3]
        for valor, k in ((vn, 2), (ve, 3)):
            nodos = [self.nodos[i][k] for _, i in c]
            if not min(nodos) - self.extrapolacion_max <= valor <= max(nodos) + self.extrapolacion_max:
                raise SinPlanoError("extrapolación")
        return vn, ve


def _leer_grilla(ruta: str, extrapolacion_max: float = EXTRAPOLACION_MAX_M) -> _Grilla:
    nodos = []
    with open(ruta, "r", encoding="latin-1") as fh:
        for linea in fh:
            partes = linea.split()
            if len(partes) < 4:
                continue
            try:
                lat, lon, vn, ve = (float(p) for p in partes[:4])
            except ValueError:
                continue
            nodos.append((lat, lon, vn, ve))
    if not nodos:
        raise ValueError("velar_sin_datos")
    return _Grilla(nodos, extrapolacion_max)


class ModeloVelAr:
    """Las cinco grillas de VEL-Ar v2.0 cargadas en memoria."""

    def __init__(self, grillas: Dict[str, _Grilla]):
        self.grillas = grillas

    def __len__(self):
        return sum(len(g.nodos) for g in self.grillas.values())

    @classmethod
    def desde_carpeta(cls, carpeta: str) -> "ModeloVelAr":
        return cls({clave: _leer_grilla(os.path.join(carpeta, archivo), EXTRAPOLACION_MAX.get(clave, EXTRAPOLACION_MAX_M))
                    for clave, archivo in ARCHIVOS.items()})

    def cobertura(self) -> Tuple[float, float, float, float]:
        """(lat_min, lat_max, lon_min, lon_max) de los nodos de la grilla lineal."""
        g = self.grillas["lin"]
        return min(g.lats), max(g.lats), min(g.lons), max(g.lons)


# --------------------------------------------------------------------------
# Cambio de época
# --------------------------------------------------------------------------
class ResultadoVelAr:
    """Resultado de llevar un punto de la época `ti` a `tf`."""

    def __init__(self, lat, lon, h, desplazamiento_m, componentes, lat_p07=None, lon_p07=None, h_p07=None):
        self.lat = lat                      # POSGAR07b en `tf` (o POSGAR07 si `tf` = 2006.632, ver `p07`)
        self.lon = lon
        self.h = h
        self.desplazamiento_m = desplazamiento_m  # del modelo, sin el paso POSGAR07b -> POSGAR07
        self.componentes = componentes      # {"intersismica": (n, e), "maule": (n, e), "illapel": (n, e)} en metros
        self.lat_p07 = lat_p07
        self.lon_p07 = lon_p07
        self.h_p07 = h_p07


def _salto(t: float, tj: float) -> float:
    return 1.0 if t >= tj else 0.0


def _log(t: float, tj: float) -> float:
    return math.log10(1.0 + (t - tj) / T_RELAJACION) if t >= tj else 0.0


def esta_en_cobertura(modelo: ModeloVelAr, lat: float, lon: float) -> bool:
    """True si el punto cae dentro de la zona que cubre la grilla de velocidades
    lineales (Argentina y alrededores)."""
    return bool(modelo.grillas["lin"].cuatro_cercanos(lat, lon, COBERTURA_MAX_KM))


def distancia_horizontal(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Distancia horizontal (m) entre dos coordenadas muy próximas, sobre el elipsoide."""
    m_lat = 111132.954 - 559.822 * math.cos(2 * math.radians(lat1))
    m_lon = 111412.84 * math.cos(math.radians(lat1)) - 93.5 * math.cos(3 * math.radians(lat1))
    return math.hypot((lat2 - lat1) * m_lat, (lon2 - lon1) * m_lon)


def desplazamiento_neu(modelo: ModeloVelAr, lat: float, lon: float, ti: float, tf: float) -> Optional[Dict[str, Tuple[float, float]]]:
    """Desplazamiento horizontal (norte, este) en metros entre `ti` y `tf`, por
    componente. None si el punto está fuera de la cobertura."""
    if not esta_en_cobertura(modelo, lat, lon):
        return None
    try:
        return _componentes(modelo, lat, lon, ti, tf)
    except SinPlanoError:
        return None


def _componentes(modelo: ModeloVelAr, lat: float, lon: float, ti: float, tf: float) -> Dict[str, Tuple[float, float]]:
    g = modelo.grillas
    v = g["lin"].interpolar(lat, lon) or (0.0, 0.0)
    comp = {"intersismica": (v[0] * (tf - ti), v[1] * (tf - ti))}
    la0, la1, lo0, lo1 = CAJA_COS_MAULE
    for nombre, tj in (("maule", T_MAULE), ("illapel", T_ILLAPEL)):
        cs = (0.0, 0.0)
        if nombre != "maule" or (la0 < lat < la1 and lo0 < lon < lo1):
            cs = g["cos_" + nombre].interpolar(lat, lon) or cs
        lg = g["log_" + nombre].interpolar(lat, lon, CORTE_KM["log_" + nombre]) or (0.0, 0.0)
        ds = _salto(tf, tj) - _salto(ti, tj)
        dl = _log(tf, tj) - _log(ti, tj)
        comp[nombre] = (cs[0] * ds + lg[0] * dl, cs[1] * ds + lg[1] * dl)
    return comp


def cambiar_epoca(modelo: ModeloVelAr, lat: float, lon: float, h: float, ti: float, tf: float) -> Optional[ResultadoVelAr]:
    """Lleva (lat, lon, h) de la época `ti` a `tf` con VEL-Ar. Devuelve None si el
    punto está fuera de la cobertura del modelo.

    * Si `ti` es 2006.632 la coordenada de entrada se toma como POSGAR07 y se
      pasa a POSGAR07b antes de aplicar el desplazamiento.
    * Si `tf` es 2006.632 el resultado principal (`lat`, `lon`, `h`) queda en
      POSGAR07b y `lat_p07`, `lon_p07`, `h_p07` traen la coordenada POSGAR07
      (la oficial); si no, esos tres valores son None."""
    comp = desplazamiento_neu(modelo, lat, lon, ti, tf)
    if comp is None:
        return None
    x, y, z = geodetica_a_geocentrica(lat, lon, h)
    if abs(ti - EPOCA_POSGAR07) < 5e-4:
        x, y, z = _helmert(x, y, z, -1.0)
    n = sum(c[0] for c in comp.values())
    e = sum(c[1] for c in comp.values())
    dx, dy, dz = _neu_a_xyz(lat, lon, n, e, 0.0)
    xf, yf, zf = x + dx, y + dy, z + dz
    lat2, lon2, h2 = geocentrica_a_geodetica(xf, yf, zf)
    res = ResultadoVelAr(lat2, lon2, h2, math.hypot(n, e), comp)
    if abs(tf - EPOCA_POSGAR07) < 5e-4:
        res.lat_p07, res.lon_p07, res.h_p07 = geocentrica_a_geodetica(*_helmert(xf, yf, zf, 1.0))
    return res


def texto_cobertura(modelo: ModeloVelAr) -> str:
    """"55°S a 18°S, 75°W a 40°W" (caja de la grilla lineal) para mostrar en pantalla."""
    la0, la1, lo0, lo1 = modelo.cobertura()

    def lat_txt(v):
        return f"{abs(round(v)):g}°{'N' if v >= 0 else 'S'}"

    def lon_txt(v):
        return f"{abs(round(v)):g}°{'E' if v >= 0 else 'W'}"

    return f"{lat_txt(la0)} a {lat_txt(la1)}, {lon_txt(lo0)} a {lon_txt(lo1)}"
