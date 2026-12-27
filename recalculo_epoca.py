# -*- coding: utf-8 -*-
"""Cambio de época de puntos de POSTPLOT (v2.90.0; destino libre desde la v2.96.0).

Lleva la coordenada de la época de observación a una época destino: POSGAR
2007 (Argentina, 2006.632), MAGNA-SIRGAS (Colombia, 2018.0) u otra. Lo que
sigue describe el caso original, POSGAR 2007 con VEL-Ar.

Caso de uso: puntos levantados con Trimble RTX (u otro servicio PPP / red en
tiempo real) que quedaron en la base con la coordenada de la ÉPOCA ACTUAL
(ITRF2020 en la fecha de medición), mientras el proyecto trabaja en POSGAR 2007
(marco oficial de Argentina, época 2006.632). Entre 2006.6 y hoy un punto de
Neuquén/Mendoza se movió del orden de 0.3-0.5 m (más los saltos de Maule 2010 e
Illapel 2015), así que esos puntos quedan corridos respecto del preplot.

Qué hace, por registro de POSTPLOT (las filas de la consulta actual o toda la
tabla):

0. Si el punto ya tiene un cambio de época aplicado (está anotado en
   `EpochCorrections` y su coordenada sigue siendo la que quedó), NO se vuelve
   a recalcular, a ninguna época ni con ningún modelo (v2.97.0).
1. Época de observación: `Julian_Date_Local` (AAAADDD), `Survey_Time_GMT` o
   `Survey_Time_Local`; si no trae fecha, la época que indique el usuario (o se
   omite).
2. Con VEL-Ar v2.0 (IGN, `velar_ar.py`, por defecto) lleva WGS84_Latitude/
   Longitude de esa época a 2006.632 y entrega la coordenada POSGAR07 (la
   oficial). Desde la v2.98.0 la altura (WGS84_Height, Local_Height y
   Offset_Height) también se corre lo que la mueve el paso POSGAR07b ->
   POSGAR07 (~1 cm), como hace la calculadora del IGN. Desde la v2.91.0
   también se puede elegir un modelo VEMOS (2022/2017/2015/2009, `vemos.py`):
   velocidad lineal, sin los saltos de Maule 2010 e Illapel 2015, así que en el
   centro-oeste argentino VEL-Ar es el que corresponde; se cuentan como avisos
   los puntos en esa zona, fuera del periodo del modelo o con nodos faltantes.
3. Local_Easting/Local_Northing se corren lo mismo que se movió el punto en el
   plano (diferencia de proyectar la lat/lon nueva y la vieja con el mismo CRS
   -- el Local_System del registro o el CRS de trabajo), así se respeta la
   forma en que se proyectó al importar (con o sin transformación de datum).
   Local_Latitude/Local_Longitude, si tienen valor, se corren lo mismo que la
   lat/lon WGS84.
4. Offset_North/East (levantado - diseño) se corren lo mismo y se recalculan
   Range/Bearing/Inline/Crossline (con el Inline_Azimuth guardado).

Cada punto corregido queda anotado en la tabla `EpochCorrections` (propia del
plugin, se crea sola) con la época de origen y destino y la lat/lon antes y
después. Así la herramienta reconoce los puntos que ya tienen un cambio de
época y no los vuelve a recalcular; la importación con "Corrección de época"
activa también anota ahí lo que sube (ver `registrar`). Para rehacer un cambio
de época hay que volver a la copia de seguridad de la base.

Módulo sin Qt/QGIS (sqlite3 + velar_ar + pyproj opcional), probado en
`test_gnsseismic.py`. Ver `planificar` y `aplicar`; la copia de seguridad la
hace `recalculo_datum.respaldar`.
"""

import math
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime
from typing import Callable, Dict, List, Optional, Tuple

try:
    from . import velar_ar
    from . import vemos
except ImportError:  # importado suelto (pruebas unitarias)
    import velar_ar
    import vemos

EPOCA_DESTINO = velar_ar.EPOCA_POSGAR07
TOL_EPOCA = 5e-4          # años: dos épocas a menos de esto son la misma
TOL_GRADOS = 1e-9         # ~0.1 mm: la lat/lon actual "es" la que quedó registrada
UMBRAL_CAMBIO_M = 0.0005  # por debajo de esto el punto no cambia

TABLA_LOG = "EpochCorrections"
MODELO_VELAR = "VEL-Ar v2.0"
CLAVE_VELAR = "VELAR"            # misma clave que usa la ventana (`gnsseismic_windows.CLAVE_VELAR`)
CLAVES_MODELOS = [CLAVE_VELAR] + list(vemos.ORDEN_MODELOS)


def nombre_modelo(clave: str) -> str:
    return MODELO_VELAR if clave == CLAVE_VELAR else str(clave)


SQL_CREATE_LOG = f"""
CREATE TABLE IF NOT EXISTS [{TABLA_LOG}] (
    Log_ID INTEGER PRIMARY KEY,
    Table_Name TEXT COLLATE NOCASE,
    Row_ID INTEGER,
    Station_Text TEXT COLLATE NOCASE,
    Model TEXT,
    Epoch_From DOUBLE,
    Epoch_To DOUBLE,
    Lat_Before DOUBLE,
    Lon_Before DOUBLE,
    Lat_After DOUBLE,
    Lon_After DOUBLE,
    Shift_m DOUBLE,
    Applied_At DATETIME,
    Source TEXT,
    Easting_Before DOUBLE,
    Northing_Before DOUBLE,
    Easting_After DOUBLE,
    Northing_After DOUBLE,
    Grid_System TEXT,
    Height_Before DOUBLE,
    Height_After DOUBLE
);
"""
# Columnas agregadas en la v2.92.0 (coordenadas planas antes/después); las
# tablas creadas por la v2.90/2.91 las reciben con ALTER TABLE.
COLUMNAS_PLANAS = (("Easting_Before", "DOUBLE"), ("Northing_Before", "DOUBLE"), ("Easting_After", "DOUBLE"),
                   ("Northing_After", "DOUBLE"), ("Grid_System", "TEXT"),
                   # v2.98.0: altura elipsoidal antes/después
                   ("Height_Before", "DOUBLE"), ("Height_After", "DOUBLE"))

# Motivos por los que un registro no se corrige (claves de `Resumen.omitidos`).
YA_EN_DESTINO = "ya_en_destino"   # su época de observación ya es la destino
YA_RECALCULADO = "ya_recalculado"  # v2.97.0: ya tiene un cambio de época aplicado: no se vuelve a recalcular
YA_POSGAR07 = YA_RECALCULADO       # nombre anterior (v2.90-2.95)
SIN_FECHA = "sin_fecha"
FUERA_COBERTURA = "fuera_cobertura"
SIN_COORDENADA = "sin_coordenada"
SIN_CAMBIO = "sin_cambio"
SIN_CRS = "sin_crs"              # con Este/Norte pero sin CRS reconocible para correrlo

ORIGEN_REGISTRO = "registro"     # época tomada de EpochCorrections
ORIGEN_FECHA = "fecha"           # de Julian_Date_Local / Survey_Time_*
ORIGEN_MANUAL = "manual"         # la que indicó el usuario


@dataclass
class Cambio:
    rowid: int
    station: Optional[str]
    epoca_obs: float
    origen_epoca: str
    nuevos: Dict[str, object]
    anteriores: Dict[str, object]
    desplazamiento_m: float          # horizontal, sobre el elipsoide
    d_este: Optional[float] = None   # corrimiento en el plano (None sin Este/Norte o sin CRS)
    d_norte: Optional[float] = None
    d_altura: Optional[float] = None  # corrimiento de la altura (None si no cambia o no hay altura)
    log: Dict[str, object] = field(default_factory=dict)


@dataclass
class Resumen:
    revisados: int = 0
    corregir: int = 0
    omitidos: Dict[str, int] = field(default_factory=dict)
    epoca_min: Optional[float] = None
    epoca_max: Optional[float] = None
    medio_m: Optional[float] = None
    maximo_m: Optional[float] = None
    por_fecha: int = 0
    por_registro: int = 0
    por_manual: int = 0
    offsets: int = 0                 # registros a los que además se les corren los Offset
    comparacion: int = 0             # filas de COMPARACION de esos puntos (a regenerar)
    # v2.97.0: (modelo, época destino) -> cantidad, de los puntos que ya tienen un cambio de época
    ya_recalculados: Dict[Tuple[str, float], int] = field(default_factory=dict)
    # Avisos (sólo con VEMOS; los puntos igual se corrigen):
    aviso_zona_sismica: int = 0      # zona de Maule/Illapel y el intervalo cruza el sismo
    aviso_vigencia: int = 0          # época de observación fuera del periodo del modelo
    aviso_parcial: int = 0           # interpolados con menos de 4 nodos

    def omitidos_por(self, motivo: str) -> int:
        return self.omitidos.get(motivo, 0)


@dataclass
class Plan:
    cambios: List[Cambio] = field(default_factory=list)
    resumen: Resumen = field(default_factory=Resumen)
    clave_modelo: str = CLAVE_VELAR
    epoca_destino: float = EPOCA_DESTINO

    @property
    def modelo(self) -> str:
        return nombre_modelo(self.clave_modelo)

    @property
    def n_escrituras(self) -> int:
        return len(self.cambios)


# --------------------------------------------------------------------------
# Época de observación
# --------------------------------------------------------------------------
_RE_FRACCION = re.compile(r"(\d{2}:\d{2}:\d{2})[.,]\d+")


def epoca_de_registro(julian, gmt, local) -> Optional[float]:
    """Año decimal de la fecha del registro: Julian_Date_Local (AAAADDD), si no
    Survey_Time_GMT y si no Survey_Time_Local (ISO, con 'T', con fracción de
    segundo o mes/día/año). None si ninguna se reconoce."""
    if julian not in (None, ""):
        txt = str(julian).strip()
        if re.fullmatch(r"\d{7}(\.0+)?", txt):
            e = vemos.epoca_desde_juliano(txt[:7])
            if e is not None:
                return e
    for valor in (gmt, local):
        if valor in (None, ""):
            continue
        s = str(valor).strip().replace("T", " ")
        s = _RE_FRACCION.sub(r"\1", s)
        s = re.sub(r"(Z|[+-]\d{2}:?\d{2})$", "", s).strip()
        e = vemos.epoca_desde_texto_fecha(s)
        if e is not None:
            return e
    return None


# --------------------------------------------------------------------------
# Proyección (para correr Este/Norte lo mismo que se movió el punto)
# --------------------------------------------------------------------------
def proyectores_pyproj(sin_datum: bool = True) -> Callable[[object], Optional[Callable[[float, float], Tuple[float, float]]]]:
    """Fábrica (con caché) `obtener(sistema) -> f(lon, lat) -> (este, norte)` con
    pyproj. None si `sistema` está vacío, no se reconoce o no es proyectado.
    `sin_datum` (como la opción "Proyectar sin transformación de datum" del
    proyecto, activada por defecto): sólo la proyección, desde el CRS
    geográfico del propio sistema; si no, desde EPSG:4326 (con la
    transformación de datum que elija PROJ). Para la DIFERENCIA entre dos
    puntos a centímetros da lo mismo; importa para el Este/Norte absoluto que
    se anota en EpochCorrections."""
    import pyproj

    cache: Dict[str, object] = {}

    def obtener(sistema):
        clave = "" if sistema is None else str(sistema).strip()
        if not clave:
            return None
        if clave not in cache:
            f = None
            try:
                crs = pyproj.CRS.from_user_input(clave)
                if crs.is_projected:
                    origen = crs.geodetic_crs if (sin_datum and crs.geodetic_crs is not None) else pyproj.CRS.from_epsg(4326)
                    tr = pyproj.Transformer.from_crs(origen, crs, always_xy=True)
                    f = tr.transform
            except Exception:
                f = None
            cache[clave] = f
        return cache[clave]

    return obtener


def _num(v) -> Optional[float]:
    if v is None or v == "":
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if math.isfinite(x) else None


def _columnas(conn, tabla) -> set:
    return {r[1] for r in conn.execute(f"PRAGMA table_info([{tabla}])").fetchall()}


def _tabla_existe(conn, tabla) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tabla,)).fetchone() is not None


def crear_tabla_log(conn: sqlite3.Connection) -> None:
    conn.execute(SQL_CREATE_LOG)
    existentes = _columnas(conn, TABLA_LOG)
    for col, tipo in COLUMNAS_PLANAS:
        if col not in existentes:
            # Nombres y tipos fijos de este módulo.
            conn.execute(f"ALTER TABLE [{TABLA_LOG}] ADD COLUMN {col} {tipo}")  # nosec B608


def _ultimo_registro(conn) -> Dict[int, Tuple[float, float, float, str]]:
    """{Row_ID: (Epoch_To, Lat_After, Lon_After, Model)} del último cambio de
    época anotado para cada registro de POSTPLOT."""
    if not _tabla_existe(conn, TABLA_LOG):
        return {}
    filas = conn.execute(
        f"SELECT Row_ID, Epoch_To, Lat_After, Lon_After, Model FROM [{TABLA_LOG}] "  # nosec B608 - nombre fijo del módulo
        "WHERE Table_Name = 'POSTPLOT' ORDER BY Log_ID"
    ).fetchall()
    return {int(r[0]): (float(r[1]), float(r[2]), float(r[3]), str(r[4] or "")) for r in filas if None not in r[:4]}


def ya_recalculado(conn, rowid: int, lat, lon, registro=None) -> bool:
    """True si el registro `rowid` de POSTPLOT ya tiene un cambio de época
    aplicado: su lat/lon actual es la que quedó anotada en EpochCorrections.
    (Si la coordenada se reemplazó después -- re-medición, edición -- ya no
    es la anotada y se trata como un dato nuevo.)"""
    previo = (registro if registro is not None else _ultimo_registro(conn)).get(int(rowid))
    la, lo = _num(lat), _num(lon)
    return (previo is not None and la is not None and lo is not None
            and abs(previo[1] - la) < TOL_GRADOS and abs(previo[2] - lo) < TOL_GRADOS)


def _offsets(dn, de, azimut):
    rango = math.hypot(de, dn)
    rumbo = math.degrees(math.atan2(de, dn)) % 360
    inline = crossline = None
    if azimut is not None:
        az = math.radians(azimut)
        u_e, u_n = math.sin(az), math.cos(az)
        inline = de * u_e + dn * u_n
        crossline = de * u_n - dn * u_e
    return rango, rumbo, inline, crossline


# --------------------------------------------------------------------------
# Plan
# --------------------------------------------------------------------------
def planificar(conn: sqlite3.Connection, modelo, ids_sql: Optional[str] = None,
               crs_trabajo=None, epoca_sin_fecha: Optional[float] = None, corregir_offsets: bool = True,
               proyectores=None, epoca_destino: float = EPOCA_DESTINO, clave_modelo: str = CLAVE_VELAR) -> Plan:
    """Calcula, SIN escribir nada, qué registros de POSTPLOT cambian.

    `modelo`: `velar_ar.ModeloVelAr` (con `clave_modelo` = CLAVE_VELAR) o la
    `vemos.VemosGrid` del modelo VEMOS `clave_modelo` ("VEMOS2022"...).

    `ids_sql`: subconsulta "SELECT ID FROM POSTPLOT ..." con las filas a revisar
    (ver `db_schema.update_scope_from_query`); None = toda la tabla.
    `crs_trabajo`: authid/WKT del CRS de trabajo, para correr Este/Norte de los
    registros sin Local_System reconocible.
    `epoca_sin_fecha`: época para los registros sin fecha; None = omitirlos.
    `proyectores`: fábrica como la de `proyectores_pyproj` (None = pyproj; si
    pyproj no está, los Este/Norte no se pueden correr y esos registros se
    omiten)."""
    plan = Plan(clave_modelo=clave_modelo, epoca_destino=epoca_destino)
    res = plan.resumen
    es_velar = clave_modelo == CLAVE_VELAR
    if not _tabla_existe(conn, "POSTPLOT"):
        return plan
    if proyectores is None:
        try:
            proyectores = proyectores_pyproj()
        except ImportError:
            proyectores = None
    cols = _columnas(conn, "POSTPLOT")
    quiero = ["Station_Text", "WGS84_Latitude", "WGS84_Longitude", "WGS84_Height", "Local_Latitude",
              "Local_Longitude", "Local_Easting", "Local_Northing", "Local_System", "Julian_Date_Local",
              "Survey_Time_GMT", "Survey_Time_Local", "Offset_North", "Offset_East", "Inline_Azimuth",
              "Local_Height", "Offset_Height"]
    presentes = [c for c in quiero if c in cols]
    if "WGS84_Latitude" not in presentes or "WGS84_Longitude" not in presentes:
        return plan
    donde = f" WHERE ID IN ({ids_sql})" if ids_sql and ids_sql.strip() else ""
    # Columnas de la lista fija de arriba; `ids_sql` es la consulta SELECT del propio usuario (ya validada).
    sql = f"SELECT rowid, {', '.join(presentes)} FROM POSTPLOT{donde} ORDER BY rowid"  # nosec B608
    registros = conn.execute(sql).fetchall()
    log = _ultimo_registro(conn)
    nombres_corregidos = set()
    desplaz = []

    def omitir(motivo):
        res.omitidos[motivo] = res.omitidos.get(motivo, 0) + 1

    for reg in registros:
        res.revisados += 1
        rowid = int(reg[0])
        d = dict(zip(presentes, reg[1:]))
        lat, lon = _num(d.get("WGS84_Latitude")), _num(d.get("WGS84_Longitude"))
        if lat is None or lon is None:
            omitir(SIN_COORDENADA)
            continue
        h = _num(d.get("WGS84_Height")) or 0.0
        # 0) v2.97.0: un punto que ya tiene un cambio de época aplicado NO se
        # vuelve a recalcular (a ninguna época, con ningún modelo). Para
        # rehacerlo hay que volver a la copia de seguridad.
        if ya_recalculado(conn, rowid, lat, lon, log):
            previo = log[rowid]
            k = (previo[3], previo[0])
            res.ya_recalculados[k] = res.ya_recalculados.get(k, 0) + 1
            omitir(YA_RECALCULADO)
            continue
        # 1) época de observación
        t_obs = epoca_de_registro(d.get("Julian_Date_Local"), d.get("Survey_Time_GMT"), d.get("Survey_Time_Local"))
        origen = ORIGEN_FECHA if t_obs is not None else None
        if t_obs is None and epoca_sin_fecha is not None:
            t_obs, origen = float(epoca_sin_fecha), ORIGEN_MANUAL
        if t_obs is None:
            omitir(SIN_FECHA)
            continue
        if abs(t_obs - epoca_destino) < TOL_EPOCA:
            omitir(YA_EN_DESTINO)
            continue
        # 2) cambio de época con VEL-Ar o VEMOS
        if es_velar:
            r = velar_ar.cambiar_epoca(modelo, lat, lon, h, t_obs, epoca_destino)
        else:
            r = vemos.cambiar_epoca(modelo, lat, lon, h, t_obs, epoca_destino)
        if r is None:
            omitir(FUERA_COBERTURA)
            continue
        if es_velar:
            lat2 = r.lat_p07 if r.lat_p07 is not None else r.lat
            lon2 = r.lon_p07 if r.lon_p07 is not None else r.lon
        else:
            lat2, lon2 = r.lat, r.lon
        dlat, dlon = lat2 - lat, lon2 - lon
        # desplazamiento horizontal real (incluye el paso POSGAR07b -> POSGAR07)
        s = velar_ar.distancia_horizontal(lat, lon, lat2, lon2)
        if s < UMBRAL_CAMBIO_M:
            omitir(SIN_CAMBIO)
            continue
        nuevos: Dict[str, object] = {"WGS84_Latitude": lat2, "WGS84_Longitude": lon2}
        anteriores: Dict[str, object] = {"WGS84_Latitude": d.get("WGS84_Latitude"),
                                         "WGS84_Longitude": d.get("WGS84_Longitude")}
        # Altura: sólo la mueve el paso POSGAR07b -> POSGAR07. Un 0.0 exacto es
        # "sin altura" (puntos KI de Trimble) y se deja como está.
        dh = None
        h0 = _num(d.get("WGS84_Height"))
        if es_velar and r.h_p07 is not None and h0:
            dh = r.h_p07 - h0
            nuevos["WGS84_Height"], anteriores["WGS84_Height"] = h0 + dh, d.get("WGS84_Height")
            local_h = _num(d.get("Local_Height"))
            if local_h is not None:
                nuevos["Local_Height"], anteriores["Local_Height"] = local_h + dh, d.get("Local_Height")
        la, lo = _num(d.get("Local_Latitude")), _num(d.get("Local_Longitude"))
        if la is not None and lo is not None:
            nuevos["Local_Latitude"], nuevos["Local_Longitude"] = la + dlat, lo + dlon
        # 3) Este/Norte: corrimiento en el plano del CRS del registro (o el de trabajo)
        de = dn = None
        plano = None  # (sistema, e_antes, n_antes, e_despues, n_despues) para EpochCorrections
        e0, n0 = _num(d.get("Local_Easting")), _num(d.get("Local_Northing"))
        if proyectores is not None:
            sistema = d.get("Local_System") if proyectores(d.get("Local_System")) else crs_trabajo
            f = proyectores(sistema)
            if f is not None:
                try:
                    x0, y0 = f(lon, lat)
                    x1, y1 = f(lon2, lat2)
                    de, dn = x1 - x0, y1 - y0
                    if not (math.isfinite(de) and math.isfinite(dn)):
                        de = dn = None
                    elif e0 is not None and n0 is not None:
                        plano = (str(sistema), e0, n0, e0 + de, n0 + dn)
                    else:
                        plano = (str(sistema), x0, y0, x1, y1)
                except Exception:
                    de = dn = None
        if e0 is not None and n0 is not None:
            if de is None:
                # Sin CRS no se puede mover el Este/Norte: corregir sólo la lat/lon
                # dejaría la fila incoherente. Se omite.
                omitir(SIN_CRS)
                continue
            nuevos["Local_Easting"], nuevos["Local_Northing"] = e0 + de, n0 + dn
            anteriores["Local_Easting"], anteriores["Local_Northing"] = d.get("Local_Easting"), d.get("Local_Northing")
        # 4) Offset (levantado - diseño)
        if corregir_offsets and de is not None:
            o_n, o_e = _num(d.get("Offset_North")), _num(d.get("Offset_East"))
            if o_n is not None and o_e is not None:
                nn, ne = o_n + dn, o_e + de
                rango, rumbo, inline, crossline = _offsets(nn, ne, _num(d.get("Inline_Azimuth")))
                nuevos.update({"Offset_North": nn, "Offset_East": ne, "Offset_Range": rango, "Offset_Bearing": rumbo})
                if inline is not None:
                    nuevos["Offset_Inline"], nuevos["Offset_Crossline"] = inline, crossline
                anteriores["Offset_North"], anteriores["Offset_East"] = d.get("Offset_North"), d.get("Offset_East")
                o_h = _num(d.get("Offset_Height"))
                if dh is not None and o_h is not None:
                    nuevos["Offset_Height"], anteriores["Offset_Height"] = o_h + dh, d.get("Offset_Height")
                res.offsets += 1
        nuevos = {c: v for c, v in nuevos.items() if c in cols}
        station = d.get("Station_Text")
        plan.cambios.append(Cambio(
            rowid, station, t_obs, origen, nuevos, anteriores, s, de, dn, dh,
            log={"Station_Text": station, "Epoch_From": t_obs, "Epoch_To": epoca_destino,
                 "Lat_Before": lat, "Lon_Before": lon, "Lat_After": lat2, "Lon_After": lon2, "Shift_m": s,
                 "Grid_System": plano[0] if plano else None, "Easting_Before": plano[1] if plano else None,
                 "Northing_Before": plano[2] if plano else None, "Easting_After": plano[3] if plano else None,
                 "Northing_After": plano[4] if plano else None,
                 "Height_Before": h0 if dh is not None else None, "Height_After": h0 + dh if dh is not None else None},
        ))
        if station not in (None, ""):
            nombres_corregidos.add(str(station).strip().upper())
        res.corregir += 1
        if not es_velar:
            if r.n_nodos < 4:
                res.aviso_parcial += 1
            if clave_modelo in vemos.MODELOS and vemos.fuera_de_vigencia(clave_modelo, t_obs):
                res.aviso_vigencia += 1
            if vemos.zona_sismica_maule_illapel(lat, lon, t_obs, epoca_destino):
                res.aviso_zona_sismica += 1
        desplaz.append(s)
        res.epoca_min = t_obs if res.epoca_min is None else min(res.epoca_min, t_obs)
        res.epoca_max = t_obs if res.epoca_max is None else max(res.epoca_max, t_obs)
        if origen == ORIGEN_REGISTRO:
            res.por_registro += 1
        elif origen == ORIGEN_MANUAL:
            res.por_manual += 1
        else:
            res.por_fecha += 1
    if desplaz:
        res.medio_m = sum(desplaz) / len(desplaz)
        res.maximo_m = max(desplaz)
    if nombres_corregidos and _tabla_existe(conn, "COMPARACION") and "Station_Text" in _columnas(conn, "COMPARACION"):
        for (nombre,) in conn.execute("SELECT Station_Text FROM COMPARACION").fetchall():
            if nombre is not None and str(nombre).strip().upper() in nombres_corregidos:
                res.comparacion += 1
    return plan


# --------------------------------------------------------------------------
# Escritura
# --------------------------------------------------------------------------
def registrar(conn: sqlite3.Connection, entradas, modelo: str = MODELO_VELAR, fuente: str = "",
              ahora: Optional[datetime] = None) -> None:
    """Anota cambios de época en `EpochCorrections` (sin commit). `entradas`:
    dicts con Row_ID, Station_Text, Epoch_From, Epoch_To, Lat_Before, Lon_Before,
    Lat_After, Lon_After y Shift_m."""
    crear_tabla_log(conn)
    momento = (ahora or datetime.now()).strftime("%Y-%m-%d %H:%M:%S")
    conn.executemany(
        f"INSERT INTO [{TABLA_LOG}] (Table_Name, Row_ID, Station_Text, Model, Epoch_From, Epoch_To, "  # nosec B608
        "Lat_Before, Lon_Before, Lat_After, Lon_After, Shift_m, Applied_At, Source, "
        "Easting_Before, Northing_Before, Easting_After, Northing_After, Grid_System, "
        "Height_Before, Height_After) "
        "VALUES ('POSTPLOT', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [(e["Row_ID"], e.get("Station_Text"), modelo, e["Epoch_From"], e["Epoch_To"], e["Lat_Before"],
          e["Lon_Before"], e["Lat_After"], e["Lon_After"], e.get("Shift_m"), momento, fuente,
          e.get("Easting_Before"), e.get("Northing_Before"), e.get("Easting_After"), e.get("Northing_After"),
          e.get("Grid_System"), e.get("Height_Before"), e.get("Height_After")) for e in entradas],
    )


def completar_planas(conn: sqlite3.Connection, crs_trabajo=None, proyectores=None) -> int:
    """Completa Easting/Northing antes y después (y Grid_System) de las
    anotaciones de EpochCorrections que no los tienen: las hechas por la
    v2.90/2.91 y las de Importar. CRS: el Local_System del registro de POSTPLOT
    o, si no se reconoce, `crs_trabajo`. Si el registro todavía tiene la
    lat/lon anotada como "después" y trae Local_Easting/Northing, el "después"
    es ese valor guardado y el "antes" se le resta el corrimiento (lo mismo
    que hizo la herramienta); si no, se proyectan las dos lat/lon. No hace
    commit. Devuelve cuántas anotaciones completó."""
    if not _tabla_existe(conn, TABLA_LOG):
        return 0
    crear_tabla_log(conn)
    filas = conn.execute(
        f"SELECT Log_ID, Row_ID, Lat_Before, Lon_Before, Lat_After, Lon_After FROM [{TABLA_LOG}] "  # nosec B608
        "WHERE Table_Name = 'POSTPLOT' AND (Easting_Before IS NULL OR Easting_After IS NULL)"
    ).fetchall()
    if not filas:
        return 0
    if proyectores is None:
        try:
            proyectores = proyectores_pyproj()
        except ImportError:
            return 0
    cols = _columnas(conn, "POSTPLOT") if _tabla_existe(conn, "POSTPLOT") else set()
    leer_post = {"Local_Easting", "Local_Northing", "Local_System", "WGS84_Latitude", "WGS84_Longitude"} <= cols
    n = 0
    for log_id, row_id, la0, lo0, la1, lo1 in filas:
        la0, lo0, la1, lo1 = _num(la0), _num(lo0), _num(la1), _num(lo1)
        if None in (la0, lo0, la1, lo1):
            continue
        post = None
        if leer_post and row_id is not None:
            post = conn.execute(
                "SELECT Local_Easting, Local_Northing, Local_System, WGS84_Latitude, WGS84_Longitude FROM POSTPLOT "
                "WHERE rowid = ?", (row_id,),
            ).fetchone()
        sistema = post[2] if (post is not None and proyectores(post[2])) else crs_trabajo
        f = proyectores(sistema)
        if f is None:
            continue
        try:
            x0, y0 = f(lo0, la0)
            x1, y1 = f(lo1, la1)
        except Exception:
            x0 = y0 = x1 = y1 = math.nan  # no se pudo proyectar: se saltea abajo
        if not all(math.isfinite(v) for v in (x0, y0, x1, y1)):
            continue
        ea, na = _num(post[0]) if post else None, _num(post[1]) if post else None
        mismo = (post is not None and _num(post[3]) is not None and _num(post[4]) is not None
                 and abs(_num(post[3]) - la1) < TOL_GRADOS and abs(_num(post[4]) - lo1) < TOL_GRADOS)
        if mismo and ea is not None and na is not None:
            valores = (ea - (x1 - x0), na - (y1 - y0), ea, na)
        else:
            valores = (x0, y0, x1, y1)
        conn.execute(
            f"UPDATE [{TABLA_LOG}] SET Easting_Before = ?, Northing_Before = ?, Easting_After = ?, "  # nosec B608
            "Northing_After = ?, Grid_System = ? WHERE Log_ID = ?", valores + (str(sistema), log_id),
        )
        n += 1
    return n


def aplicar(conn: sqlite3.Connection, plan: Plan, fuente: str = "Base de Datos") -> int:
    """Escribe el plan en una sola transacción y anota cada punto corregido en
    `EpochCorrections`. Cada UPDATE exige que el registro siga teniendo los
    valores leídos al planificar (si alguien lo cambió en el medio, no se pisa
    ni se anota). Devuelve cuántos registros se actualizaron."""
    n = 0
    entradas = []
    try:
        for c in plan.cambios:
            sets = ", ".join(f"{k} = ?" for k in c.nuevos)
            conds, params = [], []
            for k, v in c.anteriores.items():
                if v is None:
                    conds.append(f"{k} IS NULL")
                else:
                    conds.append(f"{k} = ?")
                    params.append(v)
            # Columnas fijas de este módulo (filtradas contra PRAGMA table_info).
            sql = f"UPDATE POSTPLOT SET {sets} WHERE rowid = ? AND " + " AND ".join(conds)  # nosec B608
            cur = conn.execute(sql, list(c.nuevos.values()) + [c.rowid] + params)
            if cur.rowcount:
                n += cur.rowcount
                entradas.append(dict(c.log, Row_ID=c.rowid))
        if entradas:
            registrar(conn, entradas, modelo=plan.modelo, fuente=fuente)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return n
