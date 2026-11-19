# -*- coding: utf-8 -*-
"""
vibro_track_algorithm.py
------------------------
Algoritmo de Processing "Track de vibros (simulación vibroseis)" y el
proveedor de Processing de GNSSeismic.

Une QGIS con el motor puro `vibro_track.py`:
  * lee del DEM sólo la ventana que cubre el preplot (+ margen),
  * reproyecta el preplot y las capas de exclusión al CRS del DEM,
  * arma la máscara de exclusión (ráster, con GDAL) y una prueba exacta
    por geometría para cada posición candidata de VP,
  * escribe las salidas: VPs reubicados (puntos), tracks (líneas) y,
    opcionalmente, un ráster de transitabilidad.

Desde el toolbar se abre con el ícono "Track de vibros"
(`gnsseismic.py`), y también aparece en la Caja de herramientas de
Processing, grupo GNSSeismic > Sísmica.
"""

import math
import os

import numpy as np

from qgis.PyQt.QtCore import QMetaType, QVariant
from qgis.PyQt.QtGui import QIcon
from qgis.core import (
    Qgis,
    QgsCategorizedSymbolRenderer,
    QgsCoordinateTransform,
    QgsFeature,
    QgsFeatureSink,
    QgsField,
    QgsFields,
    QgsGeometry,
    QgsLineSymbol,
    QgsMarkerSymbol,
    QgsPointXY,
    QgsProcessing,
    QgsProcessingAlgorithm,
    QgsProcessingException,
    QgsProcessingLayerPostProcessorInterface,
    QgsProcessingParameterBoolean,
    QgsProcessingParameterDefinition,
    QgsProcessingParameterEnum,
    QgsProcessingParameterFeatureSink,
    QgsProcessingParameterFeatureSource,
    QgsProcessingParameterField,
    QgsProcessingParameterMultipleLayers,
    QgsProcessingParameterNumber,
    QgsProcessingParameterRasterDestination,
    QgsProcessingParameterRasterLayer,
    QgsProcessingProvider,
    QgsRendererCategory,
    QgsSpatialIndex,
    QgsWkbTypes,
)

from . import fold as fd
from . import vibro_track as vt


def _enum(clase, viejo, nuevo_grupo, nuevo):
    """Enum compatible: nombre viejo (QGIS 3.x) o el de `Qgis.*` (3.30+/4)."""
    v = getattr(clase, viejo, None)
    if v is not None:
        return v
    return getattr(getattr(Qgis, nuevo_grupo), nuevo)


_DOUBLE = _enum(QgsProcessingParameterNumber, "Double", "ProcessingNumberParameterType", "Double")
_INTEGER = _enum(QgsProcessingParameterNumber, "Integer", "ProcessingNumberParameterType", "Integer")
_T_PUNTO = _enum(QgsProcessing, "TypeVectorPoint", "ProcessingSourceType", "VectorPoint")
_T_LINEA = _enum(QgsProcessing, "TypeVectorLine", "ProcessingSourceType", "VectorLine")
_T_CUALQUIERA = _enum(QgsProcessing, "TypeVectorAnyGeometry", "ProcessingSourceType",
                      "VectorAnyGeometry")
_FLAG_AVANZADO = _enum(QgsProcessingParameterDefinition, "FlagAdvanced",
                       "ProcessingParameterFlag", "Advanced")
_WKB_PUNTO = _enum(QgsWkbTypes, "Point", "WkbType", "Point")
_WKB_LINEA = _enum(QgsWkbTypes, "LineString", "WkbType", "LineString")
_GEOM_POLIGONO = _enum(QgsWkbTypes, "PolygonGeometry", "GeometryType", "Polygon")
_FAST_INSERT = getattr(QgsFeatureSink, "FastInsert", None)
if _FAST_INSERT is None:
    _FAST_INSERT = QgsFeatureSink.Flag.FastInsert

PROVIDER_ID = "gnsseismic"
ALG_ID = "vibro_track"
ALG_FULL_ID = PROVIDER_ID + ":" + ALG_ID

# Tope de celdas del DEM leídas (≈ 60 M celdas ≈ 2-3 GB de RAM entre derivados).
_MAX_CELDAS = 60_000_000

# Campos por feature de las capas de exclusión con la distancia de seguridad
# propia (si existen); si no, se usa la distancia general.
_CAMPOS_DIST = ("DIST_SEG", "dist_seg", "BUFFER", "buffer", "DIST", "dist")


def _campo(nombre, tipo):
    """QgsField compatible con QGIS 3.16+ y QGIS 4 (QMetaType vs QVariant)."""
    if tipo == "str":
        mt, qv = "QString", "String"
    elif tipo == "int":
        mt, qv = "Int", "Int"
    else:
        mt, qv = "Double", "Double"
    try:
        return QgsField(nombre, getattr(QMetaType.Type, mt))
    except (AttributeError, TypeError):
        return QgsField(nombre, getattr(QVariant, qv))


def _num(v):
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return None
    return round(float(v), 3)


def _texto(v):
    if v is None:
        return ""
    try:
        if v.isNull():  # QVariant NULL
            return ""
    except AttributeError:
        pass
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _prueba_exacta(geoms):
    """Función (x, y) -> bool que dice si el punto cae en alguna geometría
    (índice espacial + geometrías preparadas). None si no hay geometrías."""
    if not geoms:
        return None
    indice = QgsSpatialIndex()
    for i, g in enumerate(geoms):
        f = QgsFeature(i)
        f.setGeometry(g)
        indice.addFeature(f)
    preparadas = []
    for g in geoms:
        eng = QgsGeometry.createGeometryEngine(g.constGet())
        eng.prepareGeometry()
        preparadas.append(eng)

    def dentro(x, y):
        pt = QgsGeometry.fromPointXY(QgsPointXY(x, y))
        for i in indice.intersects(pt.boundingBox()):
            if preparadas[i].intersects(pt.constGet()):
                return True
        return False
    return dentro


_COLORES_VP = {
    vt.VP_OK: "#2e7d32",
    vt.VP_MOVIDO: "#f9a825",
    vt.VP_INFILL: "#6a1b9a",
    vt.VP_SKIP: "#c62828",
    vt.VP_FUERA_DEM: "#757575",
    vt.VP_FUERA_BLOQUE: "#bdbdbd",
}
_COLORES_TRAMO = {
    vt.SEG_OK: "#1565c0",
    vt.SEG_GIRO: "#ef6c00",
    vt.SEG_SIN_PASO: "#c62828",
}


class _Estilo(QgsProcessingLayerPostProcessorInterface):
    """Simboliza por Estado las capas de salida al cargarlas."""

    _vivos = []  # evita que el recolector borre el post-procesador

    def __init__(self, colores, es_linea):
        super().__init__()
        self.colores = colores
        self.es_linea = es_linea

    @classmethod
    def crear(cls, colores, es_linea):
        obj = cls(colores, es_linea)
        cls._vivos.append(obj)
        return obj

    def postProcessLayer(self, layer, context, feedback):
        cats = []
        for estado, color in self.colores.items():
            if self.es_linea:
                sym = QgsLineSymbol.createSimple(
                    {"color": color, "width": "0.8" if estado == vt.SEG_OK else "1.2",
                     "line_style": "dash" if estado == vt.SEG_SIN_PASO else "solid"})
            else:
                sym = QgsMarkerSymbol.createSimple(
                    {"name": "circle", "color": color, "size": "2.4",
                     "outline_color": "#212121", "outline_width": "0.2"})
            cats.append(QgsRendererCategory(estado, sym, estado))
        layer.setRenderer(QgsCategorizedSymbolRenderer("Estado", cats))
        layer.triggerRepaint()


class VibroTrackAlgorithm(QgsProcessingAlgorithm):
    DEM = "DEM"
    PREPLOT = "PREPLOT"
    CAMPO_LINEA = "CAMPO_LINEA"
    CAMPO_ESTACION = "CAMPO_ESTACION"
    CAMPO_NOMBRE = "CAMPO_NOMBRE"
    EXCLUSIONES = "EXCLUSIONES"
    DIST_EXCL = "DIST_EXCL"
    BARRERAS = "BARRERAS"
    DIST_BARR = "DIST_BARR"
    DESVIO_MAX = "DESVIO_MAX"
    MODO = "MODO"
    MAX_INLINE = "MAX_INLINE"
    MAX_CROSSLINE = "MAX_CROSSLINE"
    INFILL = "INFILL"
    SEP_INFILL = "SEP_INFILL"
    MAX_INFILL = "MAX_INFILL"
    PESO_CROSSLINE = "PESO_CROSSLINE"
    LARGO = "LARGO"
    ANCHO = "ANCHO"
    PEND_LONG = "PEND_LONG"
    PEND_LAT = "PEND_LAT"
    PEND_VIBRAR = "PEND_VIBRAR"
    RADIO_GIRO = "RADIO_GIRO"
    AREA_ISLA = "AREA_ISLA"
    MARGEN = "MARGEN"
    SALIDA_VPS = "SALIDA_VPS"
    SALIDA_TRACKS = "SALIDA_TRACKS"
    SALIDA_RASTER = "SALIDA_RASTER"
    MARGEN_GRADOS_INFILL = "MARGEN_GRADOS_INFILL"
    OPTIMIZAR_RUTA = "OPTIMIZAR_RUTA"
    MIN_VPS_ZONA = "MIN_VPS_ZONA"
    BLOQUE = "BLOQUE"
    SEP_LINEAS = "SEP_LINEAS"
    SUAVIZADO_DEM = "SUAVIZADO_DEM"
    REDISTRIBUIR = "REDISTRIBUIR"
    MARGEN_DIST_INFILL = "MARGEN_DIST_INFILL"
    RECEPTORAS = "RECEPTORAS"
    CAMPO_LINEA_REC = "CAMPO_LINEA_REC"
    LINEAS_ACTIVAS = "LINEAS_ACTIVAS"
    CANALES = "CANALES"
    BIN_INLINE = "BIN_INLINE"
    BIN_CROSSLINE = "BIN_CROSSLINE"
    SALIDA_FOLD_ORIG = "SALIDA_FOLD_ORIG"
    SALIDA_FOLD_FINAL = "SALIDA_FOLD_FINAL"
    SALIDA_FOLD_DIF = "SALIDA_FOLD_DIF"

    def name(self):
        return ALG_ID

    def displayName(self):
        return "Track de vibros (simulación vibroseis)"

    def group(self):
        return "Sísmica"

    def groupId(self):
        return "sismica"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def createInstance(self):
        return VibroTrackAlgorithm()

    def shortHelpString(self):
        return (
            "<p>Simula un vibro (por defecto de ~30 t) sobre un DEM y, a partir del "
            "preplot 2D o 3D, <b>reubica los VPs</b> que caen en terreno no apto y "
            "<b>genera el track</b> que los vibros pueden recorrer entre VPs "
            "consecutivos de cada línea.</p>"
            "<p><b>Transitabilidad</b>: cabeceo (pendiente longitudinal) y rolido "
            "(pendiente lateral) se evalúan según el rumbo del vibro; la huella "
            "(ancho) tiene que caber en terreno apto. Hay dos tipos de capas: "
            "<i>offsets para vibrar</i> (ductos, pozos, casas: no se vibra cerca, "
            "pero se cruzan) y <i>barreras de tránsito</i> (lagunas, alambrados, "
            "cultivos: no se pasa ni se vibra). Cada capa se amplía con su distancia "
            "de seguridad (campo DIST_SEG o BUFFER de cada "
            "capa, o la distancia general). Las zonas aptas aisladas más chicas que "
            "el área mínima (por defecto 2 ha) se consideran inalcanzables.</p>"
            "<p><b>Reubicación</b>: corrimiento inline (2D y 3D) y crossline (sólo 3D) "
            "dentro de los máximos, eligiendo el menor. Si no hay posición válida, con "
            "<b>infill</b> (por defecto) el VP se vibra en la posición válida más cercana "
            "de su línea, pegada al borde de la zona prohibida y separada de los demás "
            "VPs; sin infill (o si no hay lugar), SKIP.</p>"
            "<p><b>Track</b>: recta si es transitable; si no, A* con costo "
            "anisotrópico. Los tramos con giros menores al radio del vibro quedan "
            "GIRO_CERRADO y los imposibles SIN_PASO.</p>"
            "<p>El DEM tiene que estar en un CRS proyectado (metros). Para trabajar "
            "sólo con fuentes, seleccione esos puntos y marque 'Sólo entidades "
            "seleccionadas'.</p>"
            "<hr><p><i>EN: Simulates a vibroseis truck on a DEM, relocates source "
            "points (VPs) that fall on unsuitable ground and generates the vibro "
            "tracks between consecutive VPs of each line (anisotropic pitch/roll "
            "limits, exclusion zones with safety buffers, turning radius check).</i></p>"
        )

    def initAlgorithm(self, config=None):
        self.addParameter(QgsProcessingParameterRasterLayer(
            self.DEM, "DEM (CRS proyectado, metros)"))
        self.addParameter(QgsProcessingParameterFeatureSource(
            self.PREPLOT, "Preplot de fuentes (VPs)", [_T_PUNTO]))
        self.addParameter(QgsProcessingParameterField(
            self.CAMPO_LINEA, "Campo de línea", "Track", self.PREPLOT))
        self.addParameter(QgsProcessingParameterField(
            self.CAMPO_ESTACION, "Campo de estación", "Bin", self.PREPLOT))
        self.addParameter(QgsProcessingParameterField(
            self.CAMPO_NOMBRE, "Campo de nombre (opcional)", "Station_Text",
            self.PREPLOT, optional=True))
        self.addParameter(QgsProcessingParameterEnum(
            self.MODO, "Tipo de levantamiento", ["2D (sólo inline)", "3D (inline y crossline)"],
            defaultValue=1))
        self.addParameter(QgsProcessingParameterNumber(
            self.MAX_INLINE, "Corrimiento máximo inline (m)",
            _DOUBLE, 12.5, minValue=0.0))
        self.addParameter(QgsProcessingParameterNumber(
            self.MAX_CROSSLINE, "Corrimiento máximo crossline (m, sólo 3D)",
            _DOUBLE, 12.5, minValue=0.0))
        self.addParameter(QgsProcessingParameterBoolean(
            self.INFILL, "Infill: vibrar los VPs que no se pueden reubicar lo más cerca posible "
            "de la zona prohibida (en vez de SKIP)", defaultValue=True))
        self.addParameter(QgsProcessingParameterBoolean(
            self.OPTIMIZAR_RUTA, "Optimizar recorrido (3D): los VPs corridos de costado que van "
            "seguidos se pasan todos al mismo lado, sobre la ruta donde se vibran más",
            defaultValue=True))
        self.addParameter(QgsProcessingParameterBoolean(
            self.REDISTRIBUIR, "Último recurso: los VPs que igual quedan SKIP o sin acceso se ubican "
            "sobre el track del vibro de su línea", defaultValue=True))
        self.addParameter(QgsProcessingParameterFeatureSource(
            self.BLOQUE, "Bloque del proyecto (límite; ningún VP se vibra afuera)",
            [_enum(QgsProcessing, "TypeVectorPolygon", "ProcessingSourceType", "VectorPolygon")],
            optional=True))
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.EXCLUSIONES, "Offsets para vibrar: no vibrar cerca, pero se puede cruzar "
            "(ductos, pozos, casas, líneas eléctricas...)",
            _T_CUALQUIERA, optional=True))
        self.addParameter(QgsProcessingParameterNumber(
            self.DIST_EXCL, "Distancia general de offset para vibrar (m)",
            _DOUBLE, 50.0, minValue=0.0))
        self.addParameter(QgsProcessingParameterMultipleLayers(
            self.BARRERAS, "Barreras de tránsito: el vibro no pasa ni vibra "
            "(lagunas, ríos, alambrados, cultivos, zonas prohibidas...)",
            _T_CUALQUIERA, optional=True))
        self.addParameter(QgsProcessingParameterNumber(
            self.DIST_BARR, "Distancia general a barreras de tránsito (m)",
            _DOUBLE, 10.0, minValue=0.0))

        perfil = vt.PerfilVibro()
        for clave, texto, valor in (
                (self.LARGO, "Vibro: largo (m)", perfil.largo),
                (self.ANCHO, "Vibro: ancho (m)", perfil.ancho),
                (self.PEND_LONG, "Vibro: pendiente longitudinal máx. (°, cabeceo)",
                 perfil.pendiente_long_max),
                (self.PEND_LAT, "Vibro: pendiente lateral máx. (°, rolido)",
                 perfil.pendiente_lat_max),
                (self.PEND_VIBRAR, "Vibro: pendiente máx. bajo la placa para vibrar (°)",
                 perfil.pendiente_vibrar_max),
                (self.RADIO_GIRO, "Vibro: radio de giro mínimo (m)", perfil.radio_giro_min)):
            self.addParameter(QgsProcessingParameterNumber(
                clave, texto, _DOUBLE, valor, minValue=0.0))

        avanzados = [
            QgsProcessingParameterNumber(
                self.PESO_CROSSLINE, "Peso del corrimiento crossline (preferir inline)",
                _DOUBLE, 2.0, minValue=0.1),
            QgsProcessingParameterNumber(
                self.AREA_ISLA, "Área mínima de una zona transitable aislada (ha; 0 = no quitar)",
                _DOUBLE, 2.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.SEP_LINEAS, "Separación mínima a los VPs de otras líneas (m; un VP se puede correr "
                "hacia la línea vecina, pero no más cerca que esto; si no hay lugar, infill)",
                _DOUBLE, 10.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.SUAVIZADO_DEM, "Suavizado del DEM antes de calcular pendientes (radio, m; borra el "
                "monte de un DEM de superficie como Copernicus; 0 = sin suavizado)",
                _DOUBLE, 30.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.MIN_VPS_ZONA, "Zona aislada sin acceso si tiene menos de estos VPs "
                "(sus VPs van a infill en una zona con acceso; 0 = no quitar)",
                _INTEGER, 10, minValue=0),
            QgsProcessingParameterNumber(
                self.DESVIO_MAX, "Desvío máximo buscado para rodear un obstáculo (m)",
                _DOUBLE, 1500.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.SEP_INFILL, "Infill: separación mínima entre VPs de la misma línea (m)",
                _DOUBLE, 5.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.MAX_INFILL, "Infill: distancia máxima de búsqueda (m)",
                _DOUBLE, 1000.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.MARGEN_GRADOS_INFILL, "Infill: margen de seguridad en pendientes (°)",
                _DOUBLE, 1.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.MARGEN_DIST_INFILL, "Infill: distancia mínima al terreno no apto (m)",
                _DOUBLE, 5.0, minValue=0.0),
            QgsProcessingParameterNumber(
                self.MARGEN, "Margen de DEM alrededor del preplot (m)",
                _DOUBLE, 500.0, minValue=0.0),
        ]
        for p in avanzados:
            p.setFlags(p.flags() | _FLAG_AVANZADO)
            self.addParameter(p)

        # -- fold (opcional): patch rectangular sobre una capa de receptoras
        self.addParameter(QgsProcessingParameterFeatureSource(
            self.RECEPTORAS, "Fold: receptoras (opcional)", [_T_PUNTO], optional=True))
        self.addParameter(QgsProcessingParameterField(
            self.CAMPO_LINEA_REC, "Fold: campo de línea de las receptoras", "Track",
            self.RECEPTORAS, optional=True))
        self.addParameter(QgsProcessingParameterNumber(
            self.LINEAS_ACTIVAS, "Fold: líneas receptoras activas por VP (1 = 2D)",
            _INTEGER, 10, minValue=1))
        self.addParameter(QgsProcessingParameterNumber(
            self.CANALES, "Fold: canales activos por línea", _INTEGER, 120, minValue=1))
        for clave, texto in ((self.BIN_INLINE, "Fold: bin inline (m; 0 = ½ intervalo de receptoras)"),
                             (self.BIN_CROSSLINE, "Fold: bin crossline (m; 0 = ½ intervalo de fuentes)")):
            p = QgsProcessingParameterNumber(clave, texto, _DOUBLE, 0.0, minValue=0.0)
            p.setFlags(p.flags() | _FLAG_AVANZADO)
            self.addParameter(p)

        self.addParameter(QgsProcessingParameterFeatureSink(
            self.SALIDA_VPS, "VPs reubicados", _T_PUNTO))
        self.addParameter(QgsProcessingParameterFeatureSink(
            self.SALIDA_TRACKS, "Tracks de vibros", _T_LINEA))
        self.addParameter(QgsProcessingParameterRasterDestination(
            self.SALIDA_RASTER, "Transitabilidad (0 no / 1 transita / 2 transita y vibra)",
            optional=True, createByDefault=False))
        for clave, texto in ((self.SALIDA_FOLD_ORIG, "Fold del preplot original"),
                             (self.SALIDA_FOLD_FINAL, "Fold final (VPs reubicados e infill)"),
                             (self.SALIDA_FOLD_DIF, "Diferencia de fold (final - original)")):
            self.addParameter(QgsProcessingParameterRasterDestination(
                clave, texto, optional=True, createByDefault=False))

    # ------------------------------------------------------------ lectura

    def _leer_dem(self, dem_layer, extent_xy, margen, feedback):
        from osgeo import gdal

        ds = gdal.Open(dem_layer.source())
        if ds is None:
            raise QgsProcessingException("No se pudo abrir el DEM con GDAL: %s" % dem_layer.source())
        gt = ds.GetGeoTransform()
        if abs(gt[2]) > 1e-12 or abs(gt[4]) > 1e-12:
            raise QgsProcessingException("El DEM está rotado; reproyéctelo/remuestréelo primero.")
        px, py = gt[1], -gt[5]
        xmin, ymin, xmax, ymax = extent_xy
        c0 = max(0, int(math.floor((xmin - margen - gt[0]) / px)))
        c1 = min(ds.RasterXSize, int(math.ceil((xmax + margen - gt[0]) / px)))
        r0 = max(0, int(math.floor((gt[3] - (ymax + margen)) / py)))
        r1 = min(ds.RasterYSize, int(math.ceil((gt[3] - (ymin - margen)) / py)))
        if c1 <= c0 or r1 <= r0:
            raise QgsProcessingException("El preplot no se superpone con el DEM.")
        celdas = (c1 - c0) * (r1 - r0)
        if celdas > _MAX_CELDAS:
            raise QgsProcessingException(
                "La zona del DEM es demasiado grande (%d celdas, máx. %d). Use un DEM "
                "de menor resolución o procese por bloques de líneas." % (celdas, _MAX_CELDAS))
        banda = ds.GetRasterBand(1)
        z = banda.ReadAsArray(c0, r0, c1 - c0, r1 - r0).astype(float)
        nd = banda.GetNoDataValue()
        if nd is not None:
            z[z == nd] = np.nan
        x0 = gt[0] + c0 * px
        y0 = gt[3] - r0 * py
        feedback.pushInfo("DEM: ventana de %d x %d celdas de %.2f x %.2f m."
                          % (c1 - c0, r1 - r0, px, py))
        return vt.Grilla(z, x0, y0, px, py), ds.GetProjection()

    def _exclusiones(self, capas, dist_general, crs_dem, context, feedback):
        geoms = []
        for capa in capas or []:
            if capa is None or not hasattr(capa, "getFeatures"):
                continue
            tr = QgsCoordinateTransform(capa.crs(), crs_dem, context.transformContext())
            nombres = [f.name() for f in capa.fields()]
            campo = next((c for c in _CAMPOS_DIST if c in nombres), None)
            n = 0
            for f in capa.getFeatures():
                g = f.geometry()
                if g is None or g.isEmpty():
                    continue
                g = QgsGeometry(g)
                try:
                    g.transform(tr)
                except Exception as e:  # geometría fuera del dominio de la proyección
                    feedback.reportError("Exclusión omitida (%s): %s" % (capa.name(), e))
                    continue
                d = dist_general
                if campo is not None:
                    try:
                        v = f[campo]
                        if v is not None and _texto(v) != "":
                            d = float(v)
                    except (TypeError, ValueError):
                        pass
                if d > 0:
                    g = g.buffer(d, 8)
                elif QgsWkbTypes.geometryType(g.wkbType()) != _GEOM_POLIGONO:
                    g = g.buffer(0.01, 4)
                if g is not None and not g.isEmpty():
                    geoms.append(g)
                    n += 1
            feedback.pushInfo("Exclusión '%s': %d entidades%s." % (
                capa.name(), n, (" (distancia del campo %s)" % campo) if campo else ""))
        return geoms

    @staticmethod
    def _rasterizar(geoms, grilla, wkt_proj):
        from osgeo import gdal, ogr, osr

        mem = gdal.GetDriverByName("MEM").Create("", grilla.cols, grilla.filas, 1, gdal.GDT_Byte)
        mem.SetGeoTransform((grilla.x0, grilla.dx, 0.0, grilla.y0, 0.0, -grilla.dy))
        if wkt_proj:
            mem.SetProjection(wkt_proj)
        # GDAL < 3.11: driver vectorial "Memory"; desde 3.11 se llama "MEM".
        drv = ogr.GetDriverByName("Memory")
        if drv is not None:
            src = drv.CreateDataSource("excl")
        else:
            src = gdal.GetDriverByName("MEM").Create("excl", 0, 0, 0, gdal.GDT_Unknown)
        srs = osr.SpatialReference()
        if wkt_proj:
            srs.ImportFromWkt(wkt_proj)
        lyr = src.CreateLayer("excl", srs=srs, geom_type=ogr.wkbUnknown)
        for g in geoms:
            f = ogr.Feature(lyr.GetLayerDefn())
            f.SetGeometry(ogr.CreateGeometryFromWkb(bytes(g.asWkb())))
            lyr.CreateFeature(f)
        gdal.RasterizeLayer(mem, [1], lyr, burn_values=[1], options=["ALL_TOUCHED=TRUE"])
        return mem.GetRasterBand(1).ReadAsArray().astype(bool)

    # ------------------------------------------------------------ proceso

    def processAlgorithm(self, parameters, context, feedback):
        dem = self.parameterAsRasterLayer(parameters, self.DEM, context)
        if dem is None:
            raise QgsProcessingException("Falta el DEM.")
        crs_dem = dem.crs()
        if crs_dem.isGeographic():
            raise QgsProcessingException(
                "El DEM está en coordenadas geográficas. Reproyéctelo a un CRS proyectado "
                "en metros (p. ej. POSGAR 2007 / Argentina 2, o MAGNA-SIRGAS Origen Nacional).")
        fuente = self.parameterAsSource(parameters, self.PREPLOT, context)
        if fuente is None:
            raise QgsProcessingException("Falta el preplot.")
        c_lin = self.parameterAsString(parameters, self.CAMPO_LINEA, context)
        c_est = self.parameterAsString(parameters, self.CAMPO_ESTACION, context)
        c_nom = self.parameterAsString(parameters, self.CAMPO_NOMBRE, context)
        es_3d = self.parameterAsEnum(parameters, self.MODO, context) == 1

        perfil = vt.PerfilVibro(
            largo=self.parameterAsDouble(parameters, self.LARGO, context),
            ancho=self.parameterAsDouble(parameters, self.ANCHO, context),
            pendiente_long_max=self.parameterAsDouble(parameters, self.PEND_LONG, context),
            pendiente_lat_max=self.parameterAsDouble(parameters, self.PEND_LAT, context),
            pendiente_vibrar_max=self.parameterAsDouble(parameters, self.PEND_VIBRAR, context),
            radio_giro_min=self.parameterAsDouble(parameters, self.RADIO_GIRO, context),
        )
        params = vt.ParamsReubicacion(
            max_inline=self.parameterAsDouble(parameters, self.MAX_INLINE, context),
            max_crossline=(self.parameterAsDouble(parameters, self.MAX_CROSSLINE, context)
                           if es_3d else 0.0),
            peso_crossline=self.parameterAsDouble(parameters, self.PESO_CROSSLINE, context),
            infill=self.parameterAsBool(parameters, self.INFILL, context),
            sep_infill=self.parameterAsDouble(parameters, self.SEP_INFILL, context),
            max_infill=self.parameterAsDouble(parameters, self.MAX_INFILL, context),
            margen_grados_infill=self.parameterAsDouble(parameters, self.MARGEN_GRADOS_INFILL, context),
            margen_dist_infill=self.parameterAsDouble(parameters, self.MARGEN_DIST_INFILL, context),
            optimizar_ruta=self.parameterAsBool(parameters, self.OPTIMIZAR_RUTA, context),
            redistribuir=self.parameterAsBool(parameters, self.REDISTRIBUIR, context),
            sep_lineas=self.parameterAsDouble(parameters, self.SEP_LINEAS, context),
        )

        # -- preplot -> CRS del DEM
        tr = QgsCoordinateTransform(fuente.sourceCrs(), crs_dem, context.transformContext())
        vps = []
        sin_geom = 0
        for f in fuente.getFeatures():
            if feedback.isCanceled():
                return {}
            g = f.geometry()
            if g is None or g.isEmpty():
                sin_geom += 1
                continue
            g = QgsGeometry(g)
            g.transform(tr)
            p = g.asPoint() if not g.isMultipart() else g.asMultiPoint()[0]
            linea = _texto(f[c_lin])
            est = _texto(f[c_est])
            nombre = _texto(f[c_nom]) if c_nom else ""
            vps.append(vt.VPEntrada(linea, est, p.x(), p.y(), nombre or (linea + est), f.id()))
        if sin_geom:
            feedback.reportError("%d punto(s) sin geometría omitidos." % sin_geom)
        if not vps:
            raise QgsProcessingException("El preplot no tiene puntos.")
        xs = [v.x for v in vps]
        ys = [v.y for v in vps]
        feedback.pushInfo("Preplot: %d VPs en %d líneas." % (len(vps), len({v.linea for v in vps})))

        margen = self.parameterAsDouble(parameters, self.MARGEN, context)
        grilla, wkt = self._leer_dem(dem, (min(xs), min(ys), max(xs), max(ys)), margen, feedback)
        feedback.setProgress(3)

        # -- offsets para vibrar y barreras de tránsito
        geoms_excl = self._exclusiones(
            self.parameterAsLayerList(parameters, self.EXCLUSIONES, context),
            self.parameterAsDouble(parameters, self.DIST_EXCL, context),
            crs_dem, context, feedback)
        geoms_barr = self._exclusiones(
            self.parameterAsLayerList(parameters, self.BARRERAS, context),
            self.parameterAsDouble(parameters, self.DIST_BARR, context),
            crs_dem, context, feedback)
        mascara = self._rasterizar(geoms_barr, grilla, wkt) if geoms_barr else None
        excluido_fn = _prueba_exacta(geoms_excl + geoms_barr)

        # -- bloque del proyecto: no se vibra afuera; el preplot de afuera no cuenta
        zona_vibrar = None
        fuera_bloque = []
        bloque = self.parameterAsSource(parameters, self.BLOQUE, context)
        if bloque is not None:
            tr_b = QgsCoordinateTransform(bloque.sourceCrs(), crs_dem, context.transformContext())
            partes = []
            for f in bloque.getFeatures():
                gb = f.geometry()
                if gb is None or gb.isEmpty():
                    continue
                gb = QgsGeometry(gb)
                gb.transform(tr_b)
                partes.append(gb)
            if not partes:
                raise QgsProcessingException("El bloque del proyecto no tiene polígonos.")
            geom_bloque = QgsGeometry.unaryUnion(partes)
            dentro_bloque = _prueba_exacta([geom_bloque])
            zona_vibrar = self._rasterizar([geom_bloque], grilla, wkt)
            fuera_bloque = [v for v in vps if not dentro_bloque(v.x, v.y)]
            if fuera_bloque:
                ids_fuera = {id(v) for v in fuera_bloque}
                vps = [v for v in vps if id(v) not in ids_fuera]
                feedback.pushInfo("Bloque: %d VP(s) del preplot fuera del bloque (no se vibran)."
                                  % len(fuera_bloque))
            if not vps:
                raise QgsProcessingException("Ningún VP del preplot cae dentro del bloque.")
            excl_previo = excluido_fn

            def excluido_fn(x, y, _e=excl_previo, _d=dentro_bloque):
                return (not _d(x, y)) or (_e is not None and _e(x, y))
        feedback.setProgress(5)

        def progreso(fr):
            feedback.setProgress(5 + 90 * fr)
            return feedback.isCanceled()

        sep_l = self.parameterAsDouble(parameters, self.SEP_LINEAS, context)
        suav = self.parameterAsDouble(parameters, self.SUAVIZADO_DEM, context)
        feedback.pushInfo("Separación mínima a los VPs de otras líneas: %.1f m. Suavizado del DEM: %s."
                          % (sep_l, ("radio %.0f m" % suav) if suav > 0 else "no"))
        area_isla = self.parameterAsDouble(parameters, self.AREA_ISLA, context) * 10000.0
        sup, res, tramos = vt.planificar(
            grilla, vps, perfil, params, mascara, excluido_fn, progreso,
            area_min_isla=area_isla,
            desvio_max=self.parameterAsDouble(parameters, self.DESVIO_MAX, context),
            min_vps_zona=self.parameterAsInt(parameters, self.MIN_VPS_ZONA, context),
            zona_vibrar=zona_vibrar, suavizado_dem=suav)
        res = list(res) + [vt.VPResultado(v, v.x, v.y, vt.VP_FUERA_BLOQUE) for v in fuera_bloque]
        if feedback.isCanceled():
            return {}

        # -- salida VPs
        campos = QgsFields()
        for n, t in (("Linea", "str"), ("Estacion", "str"), ("Nombre", "str"),
                     ("Estado", "str"), ("Dx_inline", "dbl"), ("Dy_cross", "dbl"),
                     ("Desplaz_m", "dbl"), ("X_orig", "dbl"), ("Y_orig", "dbl"),
                     ("X", "dbl"), ("Y", "dbl"), ("Pend_placa", "dbl")):
            campos.append(_campo(n, t))
        sink_v, id_v = self.parameterAsSink(parameters, self.SALIDA_VPS, context, campos,
                                            _WKB_PUNTO, crs_dem)
        for r in res:
            f = QgsFeature(campos)
            f.setGeometry(QgsGeometry.fromPointXY(QgsPointXY(r.x, r.y)))
            e = r.entrada
            f.setAttributes([e.linea, e.estacion, e.nombre, r.estado, _num(r.d_inline),
                             _num(r.d_crossline), _num(r.desplazamiento), _num(e.x), _num(e.y),
                             _num(r.x), _num(r.y), _num(r.pendiente)])
            sink_v.addFeature(f, _FAST_INSERT)

        # -- salida tracks
        campos_t = QgsFields()
        for n, t in (("Linea", "str"), ("Desde", "str"), ("Hasta", "str"), ("Estado", "str"),
                     ("Metodo", "str"), ("Long_m", "dbl"), ("Recta_m", "dbl"),
                     ("Cabeceo", "dbl"), ("Rolido", "dbl"), ("Radio_min", "dbl")):
            campos_t.append(_campo(n, t))
        sink_t, id_t = self.parameterAsSink(parameters, self.SALIDA_TRACKS, context, campos_t,
                                            _WKB_LINEA, crs_dem)
        for t in tramos:
            f = QgsFeature(campos_t)
            f.setGeometry(QgsGeometry.fromPolylineXY([QgsPointXY(x, y) for x, y in t.coords]))
            f.setAttributes([t.linea, t.est_desde, t.est_hasta, t.estado, t.metodo,
                             _num(t.longitud), _num(t.recta), _num(t.cabeceo_max),
                             _num(t.rolido_max), _num(t.radio_min)])
            sink_t.addFeature(f, _FAST_INSERT)

        salida = {self.SALIDA_VPS: id_v, self.SALIDA_TRACKS: id_t}

        # -- ráster de transitabilidad (opcional)
        destino = self.parameterAsOutputLayer(parameters, self.SALIDA_RASTER, context)
        if destino:
            from osgeo import gdal
            clase = np.zeros(grilla.z.shape, dtype=np.uint8)
            clase[sup.transitable] = 1
            with np.errstate(invalid="ignore"):
                clase[sup.transitable & (sup.pendiente_placa <= perfil.pendiente_vibrar_max)] = 2
            clase[~np.isfinite(grilla.z)] = 255
            drv = gdal.GetDriverByName("GTiff")
            out = drv.Create(destino, grilla.cols, grilla.filas, 1, gdal.GDT_Byte,
                             options=["COMPRESS=DEFLATE"])
            out.SetGeoTransform((grilla.x0, grilla.dx, 0.0, grilla.y0, 0.0, -grilla.dy))
            if wkt:
                out.SetProjection(wkt)
            b = out.GetRasterBand(1)
            b.SetNoDataValue(255)
            b.WriteArray(clase)
            out.FlushCache()
            out = None
            salida[self.SALIDA_RASTER] = destino

        # -- fold (opcional)
        salida.update(self._fold(parameters, context, feedback, crs_dem, wkt, vps, res))

        # -- estilos al cargar
        if context.willLoadLayerOnCompletion(id_v):
            context.layerToLoadOnCompletionDetails(id_v).setPostProcessor(
                _Estilo.crear(_COLORES_VP, False))
        if context.willLoadLayerOnCompletion(id_t):
            context.layerToLoadOnCompletionDetails(id_t).setPostProcessor(
                _Estilo.crear(_COLORES_TRAMO, True))

        s = vt.resumen(res, tramos)
        feedback.pushInfo("")
        feedback.pushInfo("RESUMEN")
        feedback.pushInfo("  VPs: %(vps)d  |  OK %(ok)d  |  movidos %(movidos)d  |  infill %(infill)d"
                          "  |  SKIP %(skip)d  |  fuera del DEM %(fuera_dem)d  |  fuera del bloque "
                          "%(fuera_bloque)d" % s)
        if s["infill"]:
            feedback.pushInfo("  Infill: corrimiento máximo %.1f m" % s["infill_desplaz_max"])
        feedback.pushInfo("  Corrimiento: medio %.1f m, máximo %.1f m"
                          % (s["desplaz_medio"], s["desplaz_max"]))
        feedback.pushInfo("  Tramos: %(tramos)d (A* %(tramos_astar)d, giro cerrado "
                          "%(tramos_giro)d, sin paso %(tramos_sin_paso)d)" % s)
        if s["sin_acceso"]:
            feedback.reportError("  VPs sin acceso (cortados por tramos SIN_PASO de los dos lados): %d"
                                 % s["sin_acceso"])
        feedback.pushInfo("  Track: %.2f km (en línea recta serían %.2f km)"
                          % (s["km_track"], s["km_recta"]))
        salida.update({k.upper(): v for k, v in s.items()})
        return salida


def _escribir_fold(destino, arr, grilla, wkt, nodata):
    from osgeo import gdal
    out = gdal.GetDriverByName("GTiff").Create(destino, grilla.nu, grilla.nv, 1, gdal.GDT_Int16,
                                               options=["COMPRESS=DEFLATE"])
    out.SetGeoTransform(grilla.geotransform())
    if wkt:
        out.SetProjection(wkt)
    b = out.GetRasterBand(1)
    b.SetNoDataValue(nodata)
    b.WriteArray(arr.astype(np.int16))
    out.FlushCache()
    out = None


def _fold_metodo(self, parameters, context, feedback, crs_dem, wkt, vps, res):
    """Fold del preplot original y del plan final (ver fold.py)."""
    fuente = self.parameterAsSource(parameters, self.RECEPTORAS, context)
    destinos = {k: self.parameterAsOutputLayer(parameters, k, context)
                for k in (self.SALIDA_FOLD_ORIG, self.SALIDA_FOLD_FINAL, self.SALIDA_FOLD_DIF)}
    if fuente is None or not any(destinos.values()):
        return {}
    c_lin = self.parameterAsString(parameters, self.CAMPO_LINEA_REC, context)
    if not c_lin:
        raise QgsProcessingException("Fold: falta el campo de línea de las receptoras.")
    tr = QgsCoordinateTransform(fuente.sourceCrs(), crs_dem, context.transformContext())
    rec = []
    for f in fuente.getFeatures():
        g = f.geometry()
        if g is None or g.isEmpty():
            continue
        g = QgsGeometry(g)
        g.transform(tr)
        p = g.asPoint() if not g.isMultipart() else g.asMultiPoint()[0]
        rec.append(fd.Receptora(_texto(f[c_lin]), p.x(), p.y()))
    params = fd.ParamsFold(
        lineas_activas=self.parameterAsInt(parameters, self.LINEAS_ACTIVAS, context),
        canales_por_linea=self.parameterAsInt(parameters, self.CANALES, context),
        bin_inline=self.parameterAsDouble(parameters, self.BIN_INLINE, context),
        bin_crossline=self.parameterAsDouble(parameters, self.BIN_CROSSLINE, context),
    )
    orig = [fd.Disparo(v.linea, v.estacion, v.x, v.y, v.x, v.y) for v in vps]
    final = []
    for r in res:
        e = r.entrada
        if r.estado in (vt.VP_OK, vt.VP_MOVIDO, vt.VP_INFILL):
            final.append(fd.Disparo(e.linea, e.estacion, e.x, e.y, r.x, r.y))
        elif r.estado == vt.VP_FUERA_DEM:
            final.append(fd.Disparo(e.linea, e.estacion, e.x, e.y, e.x, e.y))
    feedback.pushInfo("Fold: %d receptoras, patch de %d líneas x %d canales."
                      % (len(rec), params.lineas_activas, params.canales_por_linea))
    try:
        grilla, fo, ff, st = fd.calcular(rec, orig, final, params,
                                         lambda fr: feedback.isCanceled())
    except ValueError as e:
        raise QgsProcessingException("Fold: %s" % e)
    feedback.pushInfo("Fold: bins de %.2f x %.2f m (%d x %d)." % (grilla.bx, grilla.by, grilla.nu, grilla.nv))
    salida = {}
    if destinos[self.SALIDA_FOLD_ORIG]:
        _escribir_fold(destinos[self.SALIDA_FOLD_ORIG], fo, grilla, wkt, 0)
        salida[self.SALIDA_FOLD_ORIG] = destinos[self.SALIDA_FOLD_ORIG]
    if destinos[self.SALIDA_FOLD_FINAL]:
        _escribir_fold(destinos[self.SALIDA_FOLD_FINAL], ff, grilla, wkt, 0)
        salida[self.SALIDA_FOLD_FINAL] = destinos[self.SALIDA_FOLD_FINAL]
    if destinos[self.SALIDA_FOLD_DIF]:
        dif = ff.astype(np.int32) - fo.astype(np.int32)
        dif[(fo == 0) & (ff == 0)] = -32768
        _escribir_fold(destinos[self.SALIDA_FOLD_DIF], dif, grilla, wkt, -32768)
        salida[self.SALIDA_FOLD_DIF] = destinos[self.SALIDA_FOLD_DIF]
    feedback.pushInfo("  Fold nominal %(fold_nominal)d; en la zona de cobertura completa: mínimo "
                      "%(fold_min_zona)d, medio %(fold_medio_zona).1f (original "
                      "%(fold_medio_zona_orig).1f); %(pct_bajo_nominal).1f %% de bins bajo el "
                      "nominal; %(pct_bins_pierden).1f %% de bins pierden fold (máx. "
                      "%(perdida_max)d)." % st)
    salida.update({k.upper(): v for k, v in st.items()})
    return salida


VibroTrackAlgorithm._fold = _fold_metodo


class GNSSeismicProvider(QgsProcessingProvider):
    def id(self):
        return PROVIDER_ID

    def name(self):
        return "GNSSeismic"

    def icon(self):
        return QIcon(os.path.join(os.path.dirname(__file__), "icon.png"))

    def loadAlgorithms(self):
        self.addAlgorithm(VibroTrackAlgorithm())
