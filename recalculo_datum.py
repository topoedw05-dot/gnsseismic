# -*- coding: utf-8 -*-
"""Recalcular coordenadas de proyectos existentes sin transformación de datum (v2.89.0).

Hasta la v2.88.0 el plugin pasaba lat/lon <-> Este/Norte desde EPSG:4326 y QGIS
metía una transformación de datum (con EPSG:5344, el Helmert "Inverse of POSGAR
2007 to WGS 84 (2)", ~0.22 m Este / ~0.63 m Norte). La colectora y GPSeismic sólo
PROYECTAN. Este módulo corrige lo que quedó guardado así en la base:

- PREPLOT: el dato original es el Este/Norte de DISEÑO (Local_Easting/
  Local_Northing); la lat/lon se había calculado a partir de él con el Helmert.
  Se CONSERVA el Este/Norte y se recalcula WGS84_Latitude/WGS84_Longitude con la
  proyección inversa, sin datum, del propio Local_System del punto.
- POSTPLOT: el dato original es la lat/lon de campo. Se recalcula Local_Easting/
  Local_Northing proyectándola (sin datum) con su Local_System. Los registros
  subidos por el plugin no traen Local_System/Este/Norte (NULL): se completan con
  el CRS de trabajo del proyecto.

Sólo se tocan sistemas proyectados cuyo datum NO es WGS84 (para un CRS sobre
WGS84, como WGS 84 / UTM, la proyección sola y la transformación desde EPSG:4326
dan lo mismo). Todo con pyproj (incluido en el Python de QGIS), sin depender de
QGIS, para poder probarlo con unittest. Ver `planificar`, `resumen`, `aplicar` y
`respaldar`.
"""

import math
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

# Por debajo de esto (metros) se considera que el registro no cambia.
UMBRAL_CAMBIO_M = 0.0005

TIPO_PREPLOT_LATLON = "preplot_latlon"
TIPO_POSTPLOT_EN = "postplot_en"
TIPO_POSTPLOT_LLENAR = "postplot_llenar"


@dataclass
class Cambio:
    tabla: str
    rowid: int
    tipo: str
    nuevos: Dict[str, object]
    anteriores: Dict[str, object]
    desplazamiento_m: Optional[float]  # None cuando se completa un valor que no existía


@dataclass
class ResumenTabla:
    tabla: str
    revisados: int = 0
    cambian: int = 0
    completar: int = 0
    sin_cambio: int = 0
    omitidos: int = 0  # sin Local_System reconocido, CRS geográfico o sobre WGS84
    medio_m: Optional[float] = None
    maximo_m: Optional[float] = None


@dataclass
class Plan:
    cambios: List[Cambio] = field(default_factory=list)
    resumenes: Dict[str, ResumenTabla] = field(default_factory=dict)

    @property
    def n_escrituras(self) -> int:
        return len(self.cambios)


class Proyector:
    """Proyección directa/inversa de un CRS proyectado desde/hacia SU PROPIO
    CRS geográfico (sin cambio de datum)."""

    def __init__(self, crs):
        import pyproj

        self.crs = crs
        geo = crs.geodetic_crs
        self._fwd = pyproj.Transformer.from_crs(geo, crs, always_xy=True)
        self._inv = pyproj.Transformer.from_crs(crs, geo, always_xy=True)

    def a_plano(self, lon, lat):
        return self._fwd.transform(lon, lat)

    def a_geo(self, este, norte):
        return self._inv.transform(este, norte)


def datum_es_wgs84(crs) -> bool:
    geo = crs.geodetic_crs
    nombre = ""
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


def planificar(conn: sqlite3.Connection, crs_trabajo) -> Plan:
    """Calcula, SIN escribir nada, qué registros de PREPLOT y POSTPLOT cambian.
    `crs_trabajo` (authid/WKT/pyproj.CRS) se usa para completar los POSTPLOT sin
    Local_System; si no es un CRS proyectado con datum distinto de WGS84, esos
    registros no se completan."""
    obtener = _cache_proyectores()
    trabajo = crear_proyector(crs_trabajo)
    trabajo_id = str(crs_trabajo).strip() if isinstance(crs_trabajo, str) else None
    if trabajo is not None and not trabajo_id:
        auth = trabajo.crs.to_authority()
        trabajo_id = f"{auth[0]}:{auth[1]}" if auth else trabajo.crs.to_wkt()
    plan = Plan()

    # PREPLOT: conserva Este/Norte, recalcula lat/lon.
    if _tabla_existe(conn, "PREPLOT"):
        r = ResumenTabla("PREPLOT")
        filas = conn.execute(
            "SELECT rowid, WGS84_Latitude, WGS84_Longitude, Local_Easting, Local_Northing, Local_System FROM PREPLOT"
        ).fetchall()
        for rowid, lat, lon, este, norte, sistema in filas:
            r.revisados += 1
            este, norte, lat, lon = _num(este), _num(norte), _num(lat), _num(lon)
            pr = obtener(sistema)
            if pr is None or este is None or norte is None:
                r.omitidos += 1
                continue
            lon_n, lat_n = pr.a_geo(este, norte)
            if lat is None or lon is None:
                desp = None
            else:
                # Cuánto estaba corrida la lat/lon guardada, medido en el plano.
                x_v, y_v = pr.a_plano(lon, lat)
                desp = math.hypot(x_v - este, y_v - norte)
                if desp < UMBRAL_CAMBIO_M:
                    r.sin_cambio += 1
                    continue
            plan.cambios.append(Cambio(
                "PREPLOT", rowid, TIPO_PREPLOT_LATLON,
                {"WGS84_Latitude": lat_n, "WGS84_Longitude": lon_n},
                {"WGS84_Latitude": lat, "WGS84_Longitude": lon}, desp,
            ))
            if desp is None:
                r.completar += 1
            else:
                r.cambian += 1
        plan.resumenes["PREPLOT"] = r

    # POSTPLOT: conserva lat/lon, recalcula (o completa) Este/Norte.
    if _tabla_existe(conn, "POSTPLOT"):
        r = ResumenTabla("POSTPLOT")
        filas = conn.execute(
            "SELECT rowid, WGS84_Latitude, WGS84_Longitude, Local_Easting, Local_Northing, Local_System FROM POSTPLOT"
        ).fetchall()
        for rowid, lat, lon, este, norte, sistema in filas:
            r.revisados += 1
            lat, lon, este, norte = _num(lat), _num(lon), _num(este), _num(norte)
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
                    plan.cambios.append(Cambio(
                        "POSTPLOT", rowid, TIPO_POSTPLOT_LLENAR,
                        {"Local_Easting": x, "Local_Northing": y},
                        {"Local_Easting": este, "Local_Northing": norte}, None,
                    ))
                    r.completar += 1
                    continue
                desp = math.hypot(x - este, y - norte)
                if desp < UMBRAL_CAMBIO_M:
                    r.sin_cambio += 1
                    continue
                plan.cambios.append(Cambio(
                    "POSTPLOT", rowid, TIPO_POSTPLOT_EN,
                    {"Local_Easting": x, "Local_Northing": y},
                    {"Local_Easting": este, "Local_Northing": norte}, desp,
                ))
                r.cambian += 1
            else:
                if trabajo is None:
                    r.omitidos += 1
                    continue
                x, y = trabajo.a_plano(lon, lat)
                plan.cambios.append(Cambio(
                    "POSTPLOT", rowid, TIPO_POSTPLOT_LLENAR,
                    {"Local_Easting": x, "Local_Northing": y, "Local_System": trabajo_id},
                    {"Local_Easting": este, "Local_Northing": norte, "Local_System": sistema}, None,
                ))
                r.completar += 1
        plan.resumenes["POSTPLOT"] = r

    for tabla, r in plan.resumenes.items():
        desps = [c.desplazamiento_m for c in plan.cambios if c.tabla == tabla and c.desplazamiento_m is not None]
        if desps:
            r.medio_m = sum(desps) / len(desps)
            r.maximo_m = max(desps)
    return plan


def respaldar(conn: sqlite3.Connection, db_path: str, ahora: Optional[datetime] = None) -> str:
    """Copia de seguridad completa de la base abierta (API de backup de SQLite,
    consistente aunque la conexión esté abierta), junto al archivo original:
    `<nombre>_respaldo_sin_datum_AAAAMMDD_HHMMSS<ext>`. Devuelve la ruta."""
    ahora = ahora or datetime.now()
    base, ext = os.path.splitext(db_path)
    destino = f"{base}_respaldo_sin_datum_{ahora:%Y%m%d_%H%M%S}{ext or '.sqlite'}"
    n = 1
    while os.path.exists(destino):
        destino = f"{base}_respaldo_sin_datum_{ahora:%Y%m%d_%H%M%S}_{n}{ext or '.sqlite'}"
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
    medio, no se pisa). Devuelve cuántos registros se actualizaron."""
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
            # `c.tabla` es siempre "PREPLOT" o "POSTPLOT" y las columnas son fijas de este módulo.
            sql = f"UPDATE {c.tabla} SET {sets} WHERE rowid = ? AND " + " AND ".join(conds)  # nosec B608
            cur = conn.execute(sql, list(c.nuevos.values()) + [c.rowid] + params_cond)
            n += cur.rowcount
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return n
