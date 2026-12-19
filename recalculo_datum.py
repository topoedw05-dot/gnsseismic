# -*- coding: utf-8 -*-
"""Recalcular coordenadas de proyectos existentes sin transformación de datum (v2.89.0).

Hasta la v2.88.0 el plugin pasaba lat/lon <-> Este/Norte desde EPSG:4326 y QGIS
metía una transformación de datum (con EPSG:5344, el Helmert "Inverse of POSGAR
2007 to WGS 84 (2)", ~0.22 m Este / ~0.63 m Norte). La colectora y GPSeismic sólo
PROYECTAN. Este módulo corrige lo que quedó guardado así en la base:

- PREPLOT, por grupo (columna Processor), porque la base no guarda el origen de
  cada punto y el dato original no es el mismo en todos:
    * CONSERVAR_EN: el dato original es el Este/Norte de DISEÑO (preplot generado
      por el plugin, SPS, capa proyectada). Se conserva y se recalcula la lat/lon
      con la proyección inversa, sin datum, de su Local_System.
    * CONSERVAR_LATLON: el dato original es la lat/lon (.qld, capa geográfica).
      Se conserva y se recalcula el Este/Norte proyectando sin datum.
    * NO_TOCAR.
  El preplot generado por el plugin viene en CONSERVAR_EN; los demás en NO_TOCAR
  hasta que el usuario elija (`modo_por_defecto`).
- POSTPLOT: el dato original es la lat/lon de campo. Se recalcula Local_Easting/
  Local_Northing proyectándola (sin datum) con su Local_System; los registros sin
  Local_System (los subidos por el plugin) se completan con el CRS de trabajo.
- Offset de POSTPLOT (North/East/Range/Bearing/Inline/Crossline) y COMPARACION:
  son valores DERIVADOS. Se recalculan sólo si se puede VERIFICAR que el valor
  guardado salió del cálculo viejo: se reconstruye, con el PREPLOT del mismo
  nombre, lo que habría dado la v2.88.0 (con el Helmert) y la v2.89.0 antes de
  esta corrección; si el valor guardado coincide (±2 mm) se reemplaza por el
  nuevo; si ya coincide con el nuevo, queda; si no coincide con nada (otro
  emparejamiento, editado a mano, de otro software), no se toca y se informa
  como "no verificable".

Sólo se trabaja con sistemas proyectados cuyo datum NO es WGS84 (para un CRS
sobre WGS84 la proyección sola y la transformación desde EPSG:4326 dan lo mismo).
Todo con pyproj (incluido en el Python de QGIS), sin depender de QGIS, para
poder probarlo con unittest. Ver `planificar`, `aplicar` y `respaldar`.
"""

import math
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

# Por debajo de esto (metros) se considera que el registro no cambia.
UMBRAL_CAMBIO_M = 0.0005
# Tolerancia para reconocer un valor derivado guardado como "calculado así".
TOL_VERIFICACION_M = 0.002

CONSERVAR_EN = "conservar_en"
CONSERVAR_LATLON = "conservar_latlon"
NO_TOCAR = "no_tocar"
MODOS_PREPLOT = (CONSERVAR_EN, CONSERVAR_LATLON, NO_TOCAR)

PROCESSOR_PREPLOT_GENERADO = "GNSSeismic (QGIS) - preplot generado"

TIPO_PREPLOT_LATLON = "preplot_latlon"
TIPO_PREPLOT_EN = "preplot_en"
TIPO_POSTPLOT_EN = "postplot_en"
TIPO_POSTPLOT_LLENAR = "postplot_llenar"
TIPO_POSTPLOT_OFFSET = "postplot_offset"
TIPO_COMPARACION = "comparacion"

# Claves de `Plan.resumenes` que no son grupos de PREPLOT.
CLAVE_POSTPLOT = "POSTPLOT"
CLAVE_OFFSETS = "POSTPLOT_OFFSET"
CLAVE_COMPARACION = "COMPARACION"


def clave_grupo_preplot(processor) -> str:
    return "PREPLOT:" + ("" if processor is None else str(processor))


def modo_por_defecto(processor) -> str:
    p = "" if processor is None else str(processor).strip()
    return CONSERVAR_EN if p.startswith(PROCESSOR_PREPLOT_GENERADO) else NO_TOCAR


@dataclass
class Cambio:
    tabla: str
    rowid: int
    tipo: str
    nuevos: Dict[str, object]
    anteriores: Dict[str, object]
    desplazamiento_m: Optional[float]  # None cuando se completa un valor que no existía
    clave: str = ""


@dataclass
class ResumenTabla:
    tabla: str
    clave: str = ""
    processor: Optional[str] = None  # sólo grupos de PREPLOT
    modo: Optional[str] = None  # sólo grupos de PREPLOT
    revisados: int = 0
    cambian: int = 0
    completar: int = 0
    sin_cambio: int = 0
    omitidos: int = 0  # sin CRS reconocido / sobre WGS84 / "No tocar" / no verificables
    no_verificables: int = 0  # (incluidos en omitidos) derivados que no se pudieron verificar
    medio_m: Optional[float] = None
    maximo_m: Optional[float] = None


@dataclass
class Plan:
    cambios: List[Cambio] = field(default_factory=list)
    resumenes: Dict[str, ResumenTabla] = field(default_factory=dict)  # en orden de presentación

    @property
    def n_escrituras(self) -> int:
        return len(self.cambios)

    def grupos_preplot(self) -> List[ResumenTabla]:
        return [r for r in self.resumenes.values() if r.tabla == "PREPLOT"]


class Proyector:
    """Proyección directa/inversa de un CRS proyectado desde/hacia SU PROPIO
    CRS geográfico (sin cambio de datum), y la transformación "vieja" desde
    EPSG:4326 (con la transformación de datum que elige PROJ, la misma que
    elegía QGIS en la v2.88.0)."""

    def __init__(self, crs):
        import pyproj

        self.crs = crs
        geo = crs.geodetic_crs
        self._fwd = pyproj.Transformer.from_crs(geo, crs, always_xy=True)
        self._inv = pyproj.Transformer.from_crs(crs, geo, always_xy=True)
        self._viejo_fwd = pyproj.Transformer.from_crs(pyproj.CRS.from_epsg(4326), crs, always_xy=True)

    def a_plano(self, lon, lat):
        return self._fwd.transform(lon, lat)

    def a_geo(self, este, norte):
        return self._inv.transform(este, norte)

    def a_plano_viejo(self, lon, lat):
        return self._viejo_fwd.transform(lon, lat)


def datum_es_wgs84(crs) -> bool:
    geo = crs.geodetic_crs
    try:
        nombre = geo.datum.name if geo is not None and geo.datum is not None else ""
    except Exception:
        nombre = ""
    nombre = nombre.lower()
    return "world geodetic system 1984" in nombre or "wgs 84" in nombre or "wgs84" in nombre


def crear_proyector(sistema) -> Optional[Proyector]:
    """Proyector para `sistema` (authid "EPSG:5344", WKT, o un pyproj.CRS), o None
    si no aplica: vacío, no reconocido, geográfico o con datum WGS84."""
    if sistema is None:
        return None
    try:
        import pyproj

        crs = sistema if isinstance(sistema, pyproj.CRS) else pyproj.CRS.from_user_input(str(sistema).strip())
    except Exception:
        return None
    if not crs.is_projected or crs.geodetic_crs is None or datum_es_wgs84(crs):
        return None
    try:
        return Proyector(crs)
    except Exception:
        return None


def _cache_proyectores():
    cache = {}

    def obtener(sistema):
        clave = (str(sistema).strip().upper() if sistema is not None else "")
        if clave not in cache:
            cache[clave] = crear_proyector(sistema) if clave else None
        return cache[clave]

    return obtener


def _num(v) -> Optional[float]:
    if v is None:
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(f) else f


def _tabla_existe(conn, tabla) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tabla,)).fetchone() is not None


def _columnas(conn, tabla) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({tabla})").fetchall()}  # nosec B608 - nombre fijo


def _cerca(a: Tuple[float, float], b: Tuple[float, float], tol=TOL_VERIFICACION_M) -> bool:
    return abs(a[0] - b[0]) <= tol and abs(a[1] - b[1]) <= tol


def _norm_nombre(n) -> str:
    return "" if n is None else str(n).strip().upper()


def grupos_preplot(conn) -> List[Tuple[Optional[str], int]]:
    """(Processor, cantidad) de PREPLOT, en orden de aparición."""
    if not _tabla_existe(conn, "PREPLOT"):
        return []
    return [(p, n) for p, n in conn.execute(
        "SELECT Processor, COUNT(*) FROM PREPLOT GROUP BY Processor ORDER BY MIN(rowid)"
    ).fetchall()]


@dataclass
class _Diseno:
    """Un punto de PREPLOT antes y después de la corrección, para verificar y
    recalcular los valores derivados (Offset, COMPARACION)."""
    lat_v: Optional[float]
    lon_v: Optional[float]
    este_v: Optional[float]
    norte_v: Optional[float]
    sistema_v: Optional[str]
    lat_n: Optional[float]
    lon_n: Optional[float]
    este_n: Optional[float]
    norte_n: Optional[float]
    # False si su grupo quedó en "No tocar" o su Local_System no es un CRS
    # reconocido: no se sabe cuál es el diseño verdadero, así que sus derivados
    # (Offset, COMPARACION) no se tocan -- corregirlos contra un diseño todavía
    # corrido los empeoraría.
    decidido: bool = False


def _xy_diseno_viejos(d: _Diseno, trabajo: Proyector, trabajo_id: str) -> List[Tuple[float, float]]:
    """Coordenada de diseño que pudo usar el plugin al calcular un derivado ya
    guardado: v2.88.0 (lat/lon guardada -> Helmert) y v2.89.0 sin esta
    corrección (Este/Norte guardado si su Local_System es el CRS de trabajo; si
    no, lat/lon proyectada sin datum)."""
    out = []
    if d.lat_v is not None and d.lon_v is not None:
        out.append(trabajo.a_plano_viejo(d.lon_v, d.lat_v))
    if d.este_v is not None and d.norte_v is not None and _norm_nombre(d.sistema_v) == _norm_nombre(trabajo_id):
        out.append((d.este_v, d.norte_v))
    elif d.lat_v is not None and d.lon_v is not None:
        out.append(trabajo.a_plano(d.lon_v, d.lat_v))
    return out


def _xy_diseno_nuevo(d: _Diseno, trabajo: Proyector, trabajo_id: str, sistema_n) -> Optional[Tuple[float, float]]:
    """Coordenada de diseño que usa la v2.89.0 después de la corrección."""
    if d.este_n is not None and d.norte_n is not None and _norm_nombre(sistema_n) == _norm_nombre(trabajo_id):
        return d.este_n, d.norte_n
    if d.lat_n is not None and d.lon_n is not None:
        return trabajo.a_plano(d.lon_n, d.lat_n)
    return None


def _offsets_derivados(dn, de, azimut):
    rango = math.hypot(de, dn)
    rumbo = math.degrees(math.atan2(de, dn)) % 360
    inline = crossline = None
    if azimut is not None:
        az = math.radians(azimut)
        u_e, u_n = math.sin(az), math.cos(az)
        inline = de * u_e + dn * u_n
        crossline = de * u_n - dn * u_e
    return rango, rumbo, inline, crossline


def planificar(conn: sqlite3.Connection, crs_trabajo, modos_preplot: Optional[Dict[str, str]] = None) -> Plan:
    """Calcula, SIN escribir nada, qué registros cambian. `crs_trabajo`
    (authid/WKT/pyproj.CRS) es el CRS de trabajo del proyecto: se usa para
    completar los POSTPLOT sin Local_System y para verificar/recalcular Offset y
    COMPARACION (que el plugin siempre calculó en el CRS de trabajo).
    `modos_preplot`: {Processor (None = sin Processor): modo}; lo que falte usa
    `modo_por_defecto`."""
    obtener = _cache_proyectores()
    trabajo = crear_proyector(crs_trabajo)
    trabajo_id = str(crs_trabajo).strip() if isinstance(crs_trabajo, str) else None
    if trabajo is not None and not trabajo_id:
        auth = trabajo.crs.to_authority()
        trabajo_id = f"{auth[0]}:{auth[1]}" if auth else trabajo.crs.to_wkt()
    modos_preplot = dict(modos_preplot or {})
    plan = Plan()

    # ---- PREPLOT, por grupo de Processor --------------------------------------
    disenos: Dict[str, Optional[_Diseno]] = {}  # nombre normalizado -> punto (None si el nombre se repite)
    sistemas_n: Dict[str, Optional[str]] = {}
    if _tabla_existe(conn, "PREPLOT"):
        for processor, _n in grupos_preplot(conn):
            clave = clave_grupo_preplot(processor)
            modo = modos_preplot.get(processor, modo_por_defecto(processor))
            if modo not in MODOS_PREPLOT:
                modo = NO_TOCAR
            plan.resumenes[clave] = ResumenTabla("PREPLOT", clave, processor, modo)
        filas = conn.execute(
            "SELECT rowid, Station_Text, Processor, WGS84_Latitude, WGS84_Longitude, "
            "Local_Easting, Local_Northing, Local_System FROM PREPLOT"
        ).fetchall()
        for rowid, nombre, processor, lat, lon, este, norte, sistema in filas:
            r = plan.resumenes[clave_grupo_preplot(processor)]
            r.revisados += 1
            este, norte, lat, lon = _num(este), _num(norte), _num(lat), _num(lon)
            d = _Diseno(lat, lon, este, norte, sistema, lat, lon, este, norte)
            pr = obtener(sistema)
            d.decidido = r.modo != NO_TOCAR and pr is not None
            cambio = None
            if r.modo == NO_TOCAR or pr is None:
                r.omitidos += 1
            elif r.modo == CONSERVAR_EN:
                if este is None or norte is None:
                    r.omitidos += 1
                    d.decidido = False
                else:
                    lon_n, lat_n = pr.a_geo(este, norte)
                    desp = None if lat is None or lon is None else math.hypot(
                        *(a - b for a, b in zip(pr.a_plano(lon, lat), (este, norte))))
                    if desp is not None and desp < UMBRAL_CAMBIO_M:
                        r.sin_cambio += 1
                    else:
                        cambio = Cambio("PREPLOT", rowid, TIPO_PREPLOT_LATLON,
                                        {"WGS84_Latitude": lat_n, "WGS84_Longitude": lon_n},
                                        {"WGS84_Latitude": lat, "WGS84_Longitude": lon}, desp, r.clave)
                        d.lat_n, d.lon_n = lat_n, lon_n
            else:  # CONSERVAR_LATLON
                if lat is None or lon is None:
                    r.omitidos += 1
                    d.decidido = False
                else:
                    x, y = pr.a_plano(lon, lat)
                    desp = None if este is None or norte is None else math.hypot(x - este, y - norte)
                    if desp is not None and desp < UMBRAL_CAMBIO_M:
                        r.sin_cambio += 1
                    else:
                        cambio = Cambio("PREPLOT", rowid, TIPO_PREPLOT_EN,
                                        {"Local_Easting": x, "Local_Northing": y},
                                        {"Local_Easting": este, "Local_Northing": norte}, desp, r.clave)
                        d.este_n, d.norte_n = x, y
            if cambio is not None:
                plan.cambios.append(cambio)
                if cambio.desplazamiento_m is None:
                    r.completar += 1
                else:
                    r.cambian += 1
            k = _norm_nombre(nombre)
            if k:
                if k in disenos:
                    disenos[k] = None  # nombre repetido: ambiguo para los derivados
                else:
                    disenos[k] = d
                    sistemas_n[k] = sistema

    # ---- POSTPLOT: Este/Norte ---------------------------------------------------
    campo: Dict[str, Optional[Tuple[float, float]]] = {}  # nombre -> (lon, lat) de POSTPLOT (para COMPARACION)
    if _tabla_existe(conn, "POSTPLOT"):
        cols_post = _columnas(conn, "POSTPLOT")
        r = ResumenTabla("POSTPLOT", CLAVE_POSTPLOT)
        plan.resumenes[CLAVE_POSTPLOT] = r
        filas = conn.execute(
            "SELECT rowid, Station_Text, WGS84_Latitude, WGS84_Longitude, Local_Easting, Local_Northing, Local_System "
            "FROM POSTPLOT"
        ).fetchall()
        for rowid, nombre, lat, lon, este, norte, sistema in filas:
            r.revisados += 1
            lat, lon, este, norte = _num(lat), _num(lon), _num(este), _num(norte)
            k = _norm_nombre(nombre)
            if k:
                campo[k] = None if k in campo else ((lon, lat) if lat is not None and lon is not None else None)
            if lat is None or lon is None:
                r.omitidos += 1
                continue
            tiene_sistema = sistema is not None and str(sistema).strip() != ""
            if tiene_sistema:
                pr = obtener(sistema)
                if pr is None:
                    r.omitidos += 1
                    continue
                x, y = pr.a_plano(lon, lat)
                if este is None or norte is None:
                    plan.cambios.append(Cambio("POSTPLOT", rowid, TIPO_POSTPLOT_LLENAR,
                                               {"Local_Easting": x, "Local_Northing": y},
                                               {"Local_Easting": este, "Local_Northing": norte}, None, r.clave))
                    r.completar += 1
                    continue
                desp = math.hypot(x - este, y - norte)
                if desp < UMBRAL_CAMBIO_M:
                    r.sin_cambio += 1
                    continue
                plan.cambios.append(Cambio("POSTPLOT", rowid, TIPO_POSTPLOT_EN,
                                           {"Local_Easting": x, "Local_Northing": y},
                                           {"Local_Easting": este, "Local_Northing": norte}, desp, r.clave))
                r.cambian += 1
            else:
                if trabajo is None:
                    r.omitidos += 1
                    continue
                x, y = trabajo.a_plano(lon, lat)
                plan.cambios.append(Cambio("POSTPLOT", rowid, TIPO_POSTPLOT_LLENAR,
                                           {"Local_Easting": x, "Local_Northing": y, "Local_System": trabajo_id},
                                           {"Local_Easting": este, "Local_Northing": norte, "Local_System": sistema},
                                           None, r.clave))
                r.completar += 1

        # ---- POSTPLOT: Offset contra PREPLOT ------------------------------------
        if {"Offset_North", "Offset_East"} <= cols_post:
            ro = ResumenTabla("POSTPLOT", CLAVE_OFFSETS)
            plan.resumenes[CLAVE_OFFSETS] = ro
            filas = conn.execute(
                "SELECT rowid, Station_Text, WGS84_Latitude, WGS84_Longitude, Offset_North, Offset_East, "
                "Inline_Azimuth FROM POSTPLOT WHERE Offset_North IS NOT NULL AND Offset_East IS NOT NULL"
            ).fetchall()
            for rowid, nombre, lat, lon, off_n, off_e, azimut in filas:
                ro.revisados += 1
                lat, lon, off_n, off_e, azimut = _num(lat), _num(lon), _num(off_n), _num(off_e), _num(azimut)
                k = _norm_nombre(nombre)
                d = disenos.get(k)
                if trabajo is None or lat is None or lon is None or off_n is None or off_e is None:
                    ro.omitidos += 1
                    continue
                if d is None:  # sin PREPLOT del mismo nombre, o nombre repetido
                    ro.omitidos += 1
                    ro.no_verificables += 1
                    continue
                if not d.decidido:  # PREPLOT en "No tocar" o sin CRS reconocido
                    ro.omitidos += 1
                    continue
                guardado = (off_e, off_n)
                nuevo_dis = _xy_diseno_nuevo(d, trabajo, trabajo_id, sistemas_n.get(k))
                if nuevo_dis is None:
                    ro.omitidos += 1
                    ro.no_verificables += 1
                    continue
                fx_n, fy_n = trabajo.a_plano(lon, lat)
                nuevo = (fx_n - nuevo_dis[0], fy_n - nuevo_dis[1])
                if _cerca(guardado, nuevo, UMBRAL_CAMBIO_M):
                    ro.sin_cambio += 1
                    continue
                campos_viejos = (trabajo.a_plano_viejo(lon, lat), (fx_n, fy_n))
                candidatos = [(fx - dx, fy - dy) for (fx, fy) in campos_viejos
                              for (dx, dy) in _xy_diseno_viejos(d, trabajo, trabajo_id)]
                if not any(_cerca(guardado, c) for c in candidatos):
                    ro.omitidos += 1
                    ro.no_verificables += 1
                    continue
                rango, rumbo, inline, crossline = _offsets_derivados(nuevo[1], nuevo[0], azimut)
                nuevos = {"Offset_North": nuevo[1], "Offset_East": nuevo[0], "Offset_Range": rango,
                          "Offset_Bearing": rumbo}
                if inline is not None:
                    nuevos["Offset_Inline"] = inline
                    nuevos["Offset_Crossline"] = crossline
                nuevos = {c: v for c, v in nuevos.items() if c in cols_post}
                plan.cambios.append(Cambio("POSTPLOT", rowid, TIPO_POSTPLOT_OFFSET, nuevos,
                                           {"Offset_North": off_n, "Offset_East": off_e},
                                           math.hypot(nuevo[0] - off_e, nuevo[1] - off_n), ro.clave))
                ro.cambian += 1

    # ---- COMPARACION ------------------------------------------------------------
    if _tabla_existe(conn, "COMPARACION"):
        rc = ResumenTabla("COMPARACION", CLAVE_COMPARACION)
        plan.resumenes[CLAVE_COMPARACION] = rc
        filas = conn.execute(
            "SELECT rowid, Station_Text, Este_Diseno, Norte_Diseno, Este_Levantado, Norte_Levantado, "
            "Delta_Este, Delta_Norte, Delta_Cota, Tolerancia_m, Dentro_Tolerancia FROM COMPARACION"
        ).fetchall()
        for rowid, nombre, e_d, n_d, e_l, n_l, d_e, d_n, d_c, tol, dentro in filas:
            rc.revisados += 1
            e_d, n_d, e_l, n_l = _num(e_d), _num(n_d), _num(e_l), _num(n_l)
            d_e, d_n, d_c, tol = _num(d_e), _num(d_n), _num(d_c), _num(tol)
            if trabajo is None or None in (e_d, n_d, e_l, n_l):
                rc.omitidos += 1
                continue
            k = _norm_nombre(nombre)
            # Lado levantado: lat/lon de campo del POSTPLOT del mismo nombre.
            pos = campo.get(k)
            if pos is None:
                rc.omitidos += 1
                rc.no_verificables += 1
                continue
            lev_n = trabajo.a_plano(*pos)
            if _cerca((e_l, n_l), lev_n, UMBRAL_CAMBIO_M):
                lev = (e_l, n_l)
            elif _cerca((e_l, n_l), trabajo.a_plano_viejo(*pos)):
                lev = lev_n
            else:
                rc.omitidos += 1
                rc.no_verificables += 1
                continue
            # Lado diseño: sólo si sale del PREPLOT del mismo nombre (si no, p. ej.
            # un CSV de diseño en coordenadas planas, se deja como está).
            dis = (e_d, n_d)
            d = disenos.get(k)
            if k in disenos and d is None:  # nombre repetido en PREPLOT: ambiguo
                rc.omitidos += 1
                rc.no_verificables += 1
                continue
            if d is not None and not d.decidido:  # PREPLOT en "No tocar" o sin CRS reconocido
                rc.omitidos += 1
                continue
            if d is not None:
                nuevo_dis = _xy_diseno_nuevo(d, trabajo, trabajo_id, sistemas_n.get(k))
                if nuevo_dis is not None and not _cerca(dis, nuevo_dis, UMBRAL_CAMBIO_M) and any(
                        _cerca(dis, c) for c in _xy_diseno_viejos(d, trabajo, trabajo_id)):
                    dis = nuevo_dis
            if _cerca(lev, (e_l, n_l), UMBRAL_CAMBIO_M) and _cerca(dis, (e_d, n_d), UMBRAL_CAMBIO_M):
                rc.sin_cambio += 1
                continue
            de, dn = lev[0] - dis[0], lev[1] - dis[1]
            d2 = math.hypot(de, dn)
            nuevos = {"Este_Diseno": dis[0], "Norte_Diseno": dis[1], "Este_Levantado": lev[0],
                      "Norte_Levantado": lev[1], "Delta_Este": de, "Delta_Norte": dn, "Distancia_2D": d2,
                      "Distancia_3D": math.sqrt(d2 ** 2 + d_c ** 2) if d_c is not None else d2}
            if tol is not None:
                nuevos["Dentro_Tolerancia"] = 1 if d2 <= tol else 0
            plan.cambios.append(Cambio("COMPARACION", rowid, TIPO_COMPARACION, nuevos,
                                       {"Este_Levantado": e_l, "Norte_Levantado": n_l,
                                        "Este_Diseno": e_d, "Norte_Diseno": n_d},
                                       math.hypot(de - (d_e if d_e is not None else e_l - e_d),
                                                  dn - (d_n if d_n is not None else n_l - n_d)), rc.clave))
            rc.cambian += 1

    for r in plan.resumenes.values():
        desps = [c.desplazamiento_m for c in plan.cambios if c.clave == r.clave and c.desplazamiento_m is not None]
        if desps:
            r.medio_m = sum(desps) / len(desps)
            r.maximo_m = max(desps)
    return plan


def respaldar(conn: sqlite3.Connection, db_path: str, ahora: Optional[datetime] = None,
              motivo: str = "sin_datum") -> str:
    """Copia de seguridad completa de la base abierta (API de backup de SQLite,
    consistente aunque la conexión esté abierta), junto al archivo original:
    `<nombre>_respaldo_<motivo>_AAAAMMDD_HHMMSS<ext>`. Devuelve la ruta."""
    ahora = ahora or datetime.now()
    base, ext = os.path.splitext(db_path)
    destino = f"{base}_respaldo_{motivo}_{ahora:%Y%m%d_%H%M%S}{ext or '.sqlite'}"
    n = 1
    while os.path.exists(destino):
        destino = f"{base}_respaldo_{motivo}_{ahora:%Y%m%d_%H%M%S}_{n}{ext or '.sqlite'}"
        n += 1
    dst = sqlite3.connect(destino)
    try:
        conn.commit()
        conn.backup(dst)
    finally:
        dst.close()
    return destino


def aplicar(conn: sqlite3.Connection, plan: Plan) -> int:
    """Escribe el plan en una sola transacción. Cada UPDATE exige que el registro
    siga teniendo los valores leídos al planificar (si alguien lo cambió en el
    medio, no se pisa). Devuelve cuántos cambios se escribieron."""
    n = 0
    try:
        for c in plan.cambios:
            sets = ", ".join(f"{k} = ?" for k in c.nuevos)
            conds, params_cond = [], []
            for k, v in c.anteriores.items():
                if v is None:
                    conds.append(f"{k} IS NULL")
                else:
                    conds.append(f"{k} = ?")
                    params_cond.append(v)
            # `c.tabla` es siempre PREPLOT/POSTPLOT/COMPARACION y las columnas son fijas de este módulo.
            sql = f"UPDATE {c.tabla} SET {sets} WHERE rowid = ? AND " + " AND ".join(conds)  # nosec B608
            cur = conn.execute(sql, list(c.nuevos.values()) + [c.rowid] + params_cond)
            n += cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return n
