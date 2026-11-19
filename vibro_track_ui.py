# -*- coding: utf-8 -*-
"""
vibro_track_ui.py
-----------------
Ventana propia de "Track de vibros" (v2.81.0), con el mismo estilo que las
demás secciones de GNSSeismic (tarjetas, rótulos tenues, acordeón, botón
principal verde, resumen con badges), en lugar del diálogo genérico de
Processing.

La ventana sólo arma los parámetros: el cálculo lo sigue haciendo el
algoritmo de Processing `gnsseismic:vibro_track` (vibro_track_algorithm.py),
que también queda disponible en la Caja de herramientas para modelos y
procesos por lotes. Se ejecuta en el hilo principal con una barra de
progreso y botón Cancelar (el algoritmo informa su avance), y al terminar
las capas de salida se agregan al proyecto en un grupo propio, ya
simbolizadas por Estado.

`VibroTrackPanel` recibe el controlador (`GNSSeismicController`) y usa sus
helpers de maquetación e i18n (`_reg`, `_tarjeta_card`, `_celda_campo`...),
así los textos se retraducen solos al cambiar de idioma.
"""

from datetime import datetime

from qgis.PyQt.QtCore import QSettings, Qt
from qgis.PyQt.QtWidgets import (
    QApplication, QButtonGroup, QGridLayout, QHBoxLayout, QLabel, QListWidgetItem, QMessageBox,
    QFrame, QPlainTextEdit, QProgressBar, QPushButton, QRadioButton, QSizePolicy, QSpinBox, QToolButton,
    QVBoxLayout, QWidget,
)
from qgis.core import (
    QgsProcessingContext, QgsProcessingFeatureSourceDefinition, QgsProcessingFeedback, QgsProject,
    QgsRasterLayer, QgsVectorLayer, QgsWkbTypes,
)

from . import gnsseismic_windows as gw
from . import vibro_track as vt
from .ui_widgets import AcordeonSeccion, ListaCompacta, ToggleSwitch

_CLAVE_AJUSTES = "GNSSeismic/vibro_track/"

# Nombres de campo preseleccionados (en orden de preferencia).
_CANDIDATOS_LINEA = ("Track", "TRACK", "Linea", "LINEA", "Line", "LINE", "line", "linea")
_CANDIDATOS_ESTACION = ("Bin", "BIN", "Estacion", "ESTACION", "Station", "STATION", "Point", "POINT",
                        "estacion", "station")
_CANDIDATOS_NOMBRE = ("Station_Text", "STATION_TEXT", "Nombre", "NOMBRE", "Name", "NAME", "name")

# Colores de los badges del resumen (los mismos de la simbología de las capas).
_COLOR_OK = "#2e7d32"
_COLOR_MOVIDO = "#f9a825"
_COLOR_INFILL = "#6a1b9a"
_COLOR_SKIP = "#c62828"
_COLOR_FUERA = "#757575"
_COLOR_TRACK = "#1565c0"
_COLOR_FOLD = "#00838f"


def _check_state(marcado):
    return gw._valor_enum(Qt, "Checked" if marcado else "Unchecked", "CheckState")


def _es_marcado(item):
    estado = item.checkState()
    return estado == gw._valor_enum(Qt, "Checked", "CheckState")


class _Feedback(QgsProcessingFeedback):
    """Feedback que además muestra los mensajes en el registro de la
    ventana y mantiene viva la interfaz mientras corre el algoritmo."""

    def __init__(self, al_mensaje):
        super().__init__()
        self._al_mensaje = al_mensaje

    def pushInfo(self, info):  # noqa: N802 - override de QGIS
        super().pushInfo(info)
        self._al_mensaje(info, False)

    def reportError(self, error, fatalError=False):  # noqa: N802 - override de QGIS
        super().reportError(error, fatalError)
        self._al_mensaje(error, True)


class VibroTrackPanel:
    """Contenido de la ventana "Track de vibros"."""

    def __init__(self, ctl):
        self.ctl = ctl
        self._feedback = None
        self._corriendo = False
        self._w = None

    # ------------------------------------------------------------------
    # atajos
    # ------------------------------------------------------------------
    def t(self, key, **kw):
        return self.ctl.t(key, **kw)

    def _reg(self, widget, key, kind="text", **kw):
        return self.ctl._reg(widget, key, kind=kind, **kw)

    @staticmethod
    def _proyecto():
        return QgsProject.instance()

    # ------------------------------------------------------------------
    # construcción
    # ------------------------------------------------------------------
    def build(self):
        w = QWidget()
        self._w = w
        v = QVBoxLayout(w)
        v.setSpacing(8)
        self.ctl._agregar_boton_ayuda(v, ["vt_help_intro", "vt_help_capas", "vt_help_salidas"],
                                      "vibro_track_title")

        grp_entrada = self._build_card_entrada()
        grp_vibro = self._build_card_vibro()
        grp_offsets = self._build_card_capas("vt_card_offsets", "vt_lbl_dist_offsets", 50.0, "offsets")
        grp_barreras = self._build_card_capas("vt_card_barreras", "vt_lbl_dist_barreras", 10.0, "barreras")

        # Dos tarjetas por fila, 50/50 (mismo patrón que Base de Datos).
        grid = QGridLayout()
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        for i, g in enumerate((grp_entrada, grp_vibro, grp_offsets, grp_barreras)):
            g.setSizePolicy(gw.SIZE_POLICY_IGNORED, g.sizePolicy().verticalPolicy())
            grid.addWidget(g, i // 2, i % 2)
        v.addLayout(grid)

        v.addWidget(self._build_acordeon_avanzado())
        v.addWidget(self._build_acordeon_fold())
        v.addLayout(self._build_zona_ejecutar())
        v.addWidget(self._build_card_resultado())
        v.addStretch(1)

        w.setStyleSheet(gw.ESTILO_TARJETAS)
        self._cargar_ajustes()
        self.refrescar_capas()
        self._on_modo_cambiado()
        self.chk_infill.toggled.connect(self._on_infill_cambiado)
        self._on_infill_cambiado()
        self._on_fold_cambiado()
        self.retranslate()
        return w

    def _boton_refrescar(self, slot):
        b = QToolButton()
        b.setText("⟳")
        b.setStyleSheet(gw.ESTILO_BTN_BARRA)
        self._reg(b, "pp_tip_refrescar_capas", kind="tooltip")
        b.clicked.connect(slot)
        return b

    def _spin(self, minimo, maximo, valor, decimales=1, sufijo=" m"):
        sp = self.ctl._spin_decimal(minimo, maximo, valor)
        sp.setDecimals(decimales)
        if sufijo:
            sp.setSuffix(sufijo)
        return sp

    def _build_card_entrada(self):
        grp, v = self.ctl._tarjeta_card("vt_card_entrada")

        cont, g = self.ctl._bloque_filas(columnas=1)
        self.cb_dem = self.ctl._combo_campo()
        self.cb_dem.setMinimumContentsLength(18)
        fila_dem = QWidget()
        h = QHBoxLayout(fila_dem)
        h.setContentsMargins(0, 0, 0, 0)
        h.addWidget(self.cb_dem, 1)
        h.addWidget(self._boton_refrescar(self.refrescar_capas))
        self.ctl._celda_campo(g, 0, 0, "vt_lbl_dem", fila_dem)
        self._reg(self.cb_dem, "vt_tip_dem", kind="tooltip")

        self.cb_preplot = self.ctl._combo_campo()
        self.cb_preplot.setMinimumContentsLength(18)
        self.ctl._celda_campo(g, 1, 0, "vt_lbl_preplot", self.cb_preplot)
        # v2.86.0: bloque del proyecto (límite): ningún VP se vibra afuera.
        self.cb_bloque = self.ctl._combo_campo()
        self.cb_bloque.setMinimumContentsLength(18)
        self.ctl._celda_campo(g, 2, 0, "vt_lbl_bloque", self.cb_bloque)
        self._reg(self.cb_bloque, "vt_tip_bloque", kind="tooltip")
        v.addWidget(cont)

        self.chk_seleccion = self._reg(ToggleSwitch(), "vt_chk_seleccion")
        self._reg(self.chk_seleccion, "vt_tip_seleccion", kind="tooltip")
        v.addWidget(self.chk_seleccion)

        cont, g = self.ctl._bloque_filas(columnas=3)
        self.cb_campo_linea = self.ctl._combo_campo()
        self.cb_campo_estacion = self.ctl._combo_campo()
        self.cb_campo_nombre = self.ctl._combo_campo()
        self.ctl._celda_campo(g, 0, 0, "vt_campo_linea", self.cb_campo_linea)
        self.ctl._celda_campo(g, 0, 1, "vt_campo_estacion", self.cb_campo_estacion)
        self.ctl._celda_campo(g, 0, 2, "vt_campo_nombre", self.cb_campo_nombre)
        v.addWidget(cont)

        fila_modo = QHBoxLayout()
        fila_modo.addWidget(self._reg(QLabel(), "vt_lbl_tipo"))
        self.rb_2d = self._reg(QRadioButton(), "vt_rb_2d")
        self.rb_3d = self._reg(QRadioButton(), "vt_rb_3d")
        grupo = QButtonGroup(grp)
        grupo.addButton(self.rb_2d)
        grupo.addButton(self.rb_3d)
        (self.rb_3d if getattr(self.ctl, "_survey_type", "3D") == "3D" else self.rb_2d).setChecked(True)
        for rb in (self.rb_2d, self.rb_3d):
            self._reg(rb, "vt_tip_modo", kind="tooltip")
        fila_modo.addWidget(self.rb_2d)
        fila_modo.addWidget(self.rb_3d)
        fila_modo.addStretch(1)
        v.addLayout(fila_modo)

        cont, g = self.ctl._bloque_filas(columnas=2)
        self.spn_max_inline = self._spin(0.0, 1000.0, 12.5)
        self.spn_max_crossline = self._spin(0.0, 1000.0, 12.5)
        self.ctl._celda_campo(g, 0, 0, "vt_lbl_max_inline", self.spn_max_inline)
        self._cel_crossline = self.ctl._celda_campo(g, 0, 1, "vt_lbl_max_crossline", self.spn_max_crossline)
        self._reg(self.spn_max_inline, "vt_tip_max_inline", kind="tooltip")
        self._reg(self.spn_max_crossline, "vt_tip_max_crossline", kind="tooltip")
        v.addWidget(cont)

        v.addStretch(1)

        self.cb_preplot.currentIndexChanged.connect(self._on_preplot_cambiado)
        self.rb_2d.toggled.connect(self._on_modo_cambiado)
        return grp

    def _build_card_vibro(self):
        grp, v = self.ctl._tarjeta_card("vt_card_vibro")
        perfil = vt.PerfilVibro()
        cont, g = self.ctl._bloque_filas(columnas=3)
        self.spn_largo = self._spin(1.0, 50.0, perfil.largo)
        self.spn_ancho = self._spin(1.0, 20.0, perfil.ancho)
        self.spn_radio = self._spin(0.0, 200.0, perfil.radio_giro_min)
        self.spn_cabeceo = self._spin(0.0, 60.0, perfil.pendiente_long_max, sufijo=" °")
        self.spn_rolido = self._spin(0.0, 60.0, perfil.pendiente_lat_max, sufijo=" °")
        self.spn_placa = self._spin(0.0, 60.0, perfil.pendiente_vibrar_max, sufijo=" °")
        for fila, col, key, sp, tip in (
                (0, 0, "vt_lbl_largo", self.spn_largo, None),
                (0, 1, "vt_lbl_ancho", self.spn_ancho, "vt_tip_ancho"),
                (0, 2, "vt_lbl_radio", self.spn_radio, "vt_tip_radio"),
                (1, 0, "vt_lbl_cabeceo", self.spn_cabeceo, "vt_tip_cabeceo"),
                (1, 1, "vt_lbl_rolido", self.spn_rolido, "vt_tip_rolido"),
                (1, 2, "vt_lbl_placa", self.spn_placa, "vt_tip_placa")):
            self.ctl._celda_campo(g, fila, col, key, sp)
            if tip:
                self._reg(sp, tip, kind="tooltip")
        v.addWidget(cont)

        self.lbl_vibro_nota = self._reg(QLabel(), "vt_nota_vibro")
        self.lbl_vibro_nota.setStyleSheet(gw.ESTILO_ROTULO_TENUE)
        self.lbl_vibro_nota.setWordWrap(True)
        v.addWidget(self.lbl_vibro_nota)

        fila = QHBoxLayout()
        fila.addStretch(1)
        btn = self._reg(QPushButton(), "vt_btn_restablecer")
        btn.setStyleSheet(gw.ESTILO_BTN_ENLACE)
        btn.clicked.connect(self._restablecer_vibro)
        fila.addWidget(btn)
        v.addLayout(fila)

        # Estrategia de reubicación (v2.87.0: en esta tarjeta, que tenía
        # espacio libre, en vez de alargar "Datos de entrada").
        linea_sep = QFrame()
        linea_sep.setFrameShape(gw._valor_enum(QFrame, "HLine", "Shape"))
        linea_sep.setStyleSheet("color: palette(mid);")
        v.addWidget(linea_sep)
        lbl = self._reg(QLabel(), "vt_lbl_estrategia")
        lbl.setStyleSheet(gw.ESTILO_ROTULO_TENUE)
        v.addWidget(lbl)
        # v2.82.0: los VPs que no se pueden reubicar se vibran en infill, lo
        # más cerca posible de la zona donde no se puede entrar (sin SKIP).
        self.chk_infill = self._reg(ToggleSwitch(), "vt_chk_infill")
        self._reg(self.chk_infill, "vt_tip_infill", kind="tooltip")
        self.chk_infill.setChecked(True)
        v.addWidget(self.chk_infill)
        # v2.84.0: desvíos de un solo lado (sin zigzag), sólo 3D.
        self.chk_ruta = self._reg(ToggleSwitch(), "vt_chk_ruta")
        self._reg(self.chk_ruta, "vt_tip_ruta", kind="tooltip")
        self.chk_ruta.setChecked(True)
        v.addWidget(self.chk_ruta)
        # v2.86.0: VPs del desvío repartidos sobre el track.
        self.chk_redistribuir = self._reg(ToggleSwitch(), "vt_chk_redistribuir")
        self._reg(self.chk_redistribuir, "vt_tip_redistribuir", kind="tooltip")
        self.chk_redistribuir.setChecked(True)
        v.addWidget(self.chk_redistribuir)
        v.addStretch(1)
        return grp

    def _build_card_capas(self, titulo_key, dist_key, dist_defecto, tipo):
        grp, v = self.ctl._tarjeta_card(titulo_key)
        nota = self._reg(QLabel(), titulo_key + "_nota")
        nota.setStyleSheet(gw.ESTILO_ROTULO_TENUE)
        nota.setWordWrap(True)
        v.addWidget(nota)
        lista = ListaCompacta()
        lista.setMinimumHeight(80)
        v.addWidget(lista, 1)
        cont, g = self.ctl._bloque_filas(columnas=2)
        spn = self._spin(0.0, 10000.0, dist_defecto)
        self.ctl._celda_campo(g, 0, 0, dist_key, spn)
        self._reg(spn, "vt_tip_dist_campo", kind="tooltip")
        lbl_sel = QLabel("")
        lbl_sel.setStyleSheet(gw.ESTILO_ROTULO_TENUE)
        lbl_sel.setAlignment(gw._valor_enum(Qt, "AlignRight", "AlignmentFlag")
                             | gw._valor_enum(Qt, "AlignBottom", "AlignmentFlag"))
        g.addWidget(lbl_sel, 0, 1)
        v.addWidget(cont)
        lista.itemChanged.connect(lambda _i: self._actualizar_conteo_capas())
        if tipo == "offsets":
            self.lst_offsets, self.spn_dist_offsets, self.lbl_sel_offsets = lista, spn, lbl_sel
        else:
            self.lst_barreras, self.spn_dist_barreras, self.lbl_sel_barreras = lista, spn, lbl_sel
        return grp

    def _build_acordeon_avanzado(self):
        self.acc_avanzado = AcordeonSeccion()
        cont = QWidget()
        lay = QVBoxLayout(cont)
        lay.setContentsMargins(0, 0, 0, 0)
        c, g = self.ctl._bloque_filas(columnas=4)
        self.spn_peso_cross = self._spin(0.1, 100.0, 2.0, decimales=1, sufijo="")
        self.spn_area_isla = self._spin(0.0, 100000.0, 2.0, decimales=2, sufijo=" ha")
        self.spn_desvio = self._spin(0.0, 100000.0, 1500.0, decimales=0)
        self.spn_margen = self._spin(0.0, 100000.0, 500.0, decimales=0)
        for col, key, sp in ((0, "vt_lbl_peso_cross", self.spn_peso_cross),
                             (1, "vt_lbl_area_isla", self.spn_area_isla),
                             (2, "vt_lbl_desvio", self.spn_desvio),
                             (3, "vt_lbl_margen", self.spn_margen)):
            self.ctl._celda_campo(g, 0, col, key, sp)
            self._reg(sp, key.replace("_lbl_", "_tip_"), kind="tooltip")
        lay.addWidget(c)
        c2, g2 = self.ctl._bloque_filas(columnas=4)
        self.spn_sep_infill = self._spin(0.0, 1000.0, 5.0)
        self.spn_max_infill = self._spin(0.0, 100000.0, 1000.0, decimales=0)
        self._cel_sep_infill = self.ctl._celda_campo(g2, 0, 0, "vt_lbl_sep_infill", self.spn_sep_infill)
        self._cel_max_infill = self.ctl._celda_campo(g2, 0, 1, "vt_lbl_max_infill", self.spn_max_infill)
        self._reg(self.spn_sep_infill, "vt_tip_sep_infill", kind="tooltip")
        self._reg(self.spn_max_infill, "vt_tip_max_infill", kind="tooltip")
        self.spn_margen_grados = self._spin(0.0, 30.0, 1.0, sufijo=" °")
        self.spn_margen_dist = self._spin(0.0, 1000.0, 5.0)
        self._cel_margen_grados = self.ctl._celda_campo(g2, 0, 2, "vt_lbl_margen_grados", self.spn_margen_grados)
        self._cel_margen_dist = self.ctl._celda_campo(g2, 0, 3, "vt_lbl_margen_dist", self.spn_margen_dist)
        self.spn_min_vps_zona = QSpinBox()
        self.spn_min_vps_zona.setRange(0, 100000)
        self.spn_min_vps_zona.setValue(10)
        self.ctl._celda_campo(g2, 1, 0, "vt_lbl_min_vps_zona", self.spn_min_vps_zona)
        self._reg(self.spn_min_vps_zona, "vt_tip_min_vps_zona", kind="tooltip")
        self.spn_sep_lineas = self._spin(0.0, 1000.0, 10.0)
        self.ctl._celda_campo(g2, 1, 1, "vt_lbl_sep_lineas", self.spn_sep_lineas)
        self._reg(self.spn_sep_lineas, "vt_tip_sep_lineas", kind="tooltip")
        self.spn_suavizado = self._spin(0.0, 1000.0, 30.0, decimales=0)
        self.ctl._celda_campo(g2, 1, 2, "vt_lbl_suavizado", self.spn_suavizado)
        self._reg(self.spn_suavizado, "vt_tip_suavizado", kind="tooltip")
        self._reg(self.spn_margen_grados, "vt_tip_margen_grados", kind="tooltip")
        self._reg(self.spn_margen_dist, "vt_tip_margen_dist", kind="tooltip")
        lay.addWidget(c2)
        self.chk_raster = self._reg(ToggleSwitch(), "vt_chk_raster")
        self._reg(self.chk_raster, "vt_tip_raster", kind="tooltip")
        lay.addWidget(self.chk_raster)
        self.acc_avanzado.set_contenido(cont)
        for sp in (self.spn_peso_cross, self.spn_area_isla, self.spn_desvio, self.spn_margen,
                   self.spn_sep_infill, self.spn_max_infill, self.spn_margen_grados, self.spn_margen_dist,
                   self.spn_suavizado, self.spn_sep_lineas):
            sp.valueChanged.connect(lambda _v: self._actualizar_resumen_avanzado())
        self.chk_raster.toggled.connect(lambda _v: self._actualizar_resumen_avanzado())
        return self.acc_avanzado

    def _build_acordeon_fold(self):
        """Fold (v2.83.0): patch rectangular sobre una capa de receptoras;
        compara el fold del preplot original con el del plan final."""
        self.acc_fold = AcordeonSeccion()
        cont = QWidget()
        lay = QVBoxLayout(cont)
        lay.setContentsMargins(0, 0, 0, 0)
        self.chk_fold = self._reg(ToggleSwitch(), "vt_chk_fold")
        self._reg(self.chk_fold, "vt_tip_fold", kind="tooltip")
        lay.addWidget(self.chk_fold)

        self._cont_fold = QWidget()
        lf = QVBoxLayout(self._cont_fold)
        lf.setContentsMargins(0, 0, 0, 0)
        c, g = self.ctl._bloque_filas(columnas=4)
        self.cb_receptoras = self.ctl._combo_campo()
        self.cb_receptoras.setMinimumContentsLength(16)
        self.cb_campo_linea_rec = self.ctl._combo_campo()
        self.ctl._celda_campo(g, 0, 0, "vt_lbl_receptoras", self.cb_receptoras, span=2)
        self.ctl._celda_campo(g, 0, 2, "vt_campo_linea_rec", self.cb_campo_linea_rec)
        self.chk_rec_seleccion = self._reg(ToggleSwitch(), "vt_chk_seleccion")
        self._reg(self.chk_rec_seleccion, "vt_tip_rec_seleccion", kind="tooltip")
        g.addWidget(self.chk_rec_seleccion, 0, 3, gw._valor_enum(Qt, "AlignBottom", "AlignmentFlag"))
        self.spn_lineas_activas = QSpinBox()
        self.spn_lineas_activas.setRange(1, 500)
        self.spn_lineas_activas.setValue(10)
        self.spn_canales = QSpinBox()
        self.spn_canales.setRange(1, 100000)
        self.spn_canales.setValue(120)
        self.spn_bin_inline = self._spin(0.0, 1000.0, 0.0, decimales=2)
        self.spn_bin_crossline = self._spin(0.0, 1000.0, 0.0, decimales=2)
        for sp in (self.spn_bin_inline, self.spn_bin_crossline):
            sp.setSpecialValueText(self.t("vt_bin_auto"))
        for col, key, sp in ((0, "vt_lbl_lineas_activas", self.spn_lineas_activas),
                             (1, "vt_lbl_canales", self.spn_canales),
                             (2, "vt_lbl_bin_inline", self.spn_bin_inline),
                             (3, "vt_lbl_bin_crossline", self.spn_bin_crossline)):
            self.ctl._celda_campo(g, 1, col, key, sp)
            self._reg(sp, key.replace("_lbl_", "_tip_"), kind="tooltip")
        lf.addWidget(c)
        lay.addWidget(self._cont_fold)
        self.acc_fold.set_contenido(cont)

        self.cb_receptoras.currentIndexChanged.connect(self._on_receptoras_cambiado)
        self.chk_fold.toggled.connect(self._on_fold_cambiado)
        for sp in (self.spn_lineas_activas, self.spn_canales):
            sp.valueChanged.connect(lambda _v: self._actualizar_resumen_fold())
        return self.acc_fold

    def _on_fold_cambiado(self, *_a):
        self._cont_fold.setEnabled(self.chk_fold.isChecked())
        self._actualizar_resumen_fold()

    def _actualizar_resumen_fold(self):
        if self.chk_fold.isChecked():
            capa = self._capa(self.cb_receptoras)
            resumen = self.t("vt_resumen_fold", n=self.spn_lineas_activas.value(),
                             m=self.spn_canales.value(),
                             capa=capa.name() if capa is not None else self.t("vt_sin_receptoras"))
        else:
            resumen = self.t("vt_fold_no")
        self.acc_fold.set_textos(self.t("vt_acc_fold"), resumen)

    def _on_receptoras_cambiado(self, _idx=None):
        capa = self._capa(self.cb_receptoras)
        nombres = [f.name() for f in capa.fields()] if capa is not None else []
        actual = self.cb_campo_linea_rec.currentText()
        self.cb_campo_linea_rec.clear()
        for n in nombres:
            self.cb_campo_linea_rec.addItem(n, n)
        elegido = actual if actual in nombres else next((c for c in _CANDIDATOS_LINEA if c in nombres), None)
        if elegido is not None:
            self.cb_campo_linea_rec.setCurrentIndex(self.cb_campo_linea_rec.findData(elegido))
        n_sel = capa.selectedFeatureCount() if capa is not None else 0
        self.chk_rec_seleccion.setEnabled(n_sel > 0)
        if n_sel == 0:
            self.chk_rec_seleccion.setChecked(False)
        self._actualizar_resumen_fold()

    def _build_zona_ejecutar(self):
        v = QVBoxLayout()
        v.setSpacing(4)
        self.btn_ejecutar = self._reg(QPushButton(), "vt_btn_ejecutar")
        self.btn_ejecutar.setStyleSheet(gw.ESTILO_BTN_SUBIR_VERDE)
        self._reg(self.btn_ejecutar, "vt_tip_ejecutar", kind="tooltip")
        self.btn_ejecutar.clicked.connect(self.ejecutar)
        v.addWidget(self.btn_ejecutar)

        fila = QHBoxLayout()
        self.barra = QProgressBar()
        self.barra.setRange(0, 100)
        self.barra.setValue(0)
        self.barra.setTextVisible(True)
        self.barra.setMaximumHeight(16)
        self.btn_cancelar = self.ctl._boton_barra("vt_btn_cancelar", "vt_tip_cancelar", self.cancelar)
        fila.addWidget(self.barra, 1)
        fila.addWidget(self.btn_cancelar)
        self._fila_progreso = QWidget()
        self._fila_progreso.setLayout(fila)
        self._fila_progreso.setVisible(False)
        v.addWidget(self._fila_progreso)
        return v

    def _build_card_resultado(self):
        grp, v = self.ctl._tarjeta_card("vt_card_resultado")
        self.grp_resultado = grp
        grp.setSizePolicy(gw._valor_enum(QSizePolicy, "Preferred", "Policy"),
                          gw._valor_enum(QSizePolicy, "Maximum", "Policy"))
        fila = QHBoxLayout()
        fila.setSpacing(6)
        self.badges = {}
        for clave, color in (("ok", _COLOR_OK), ("movidos", _COLOR_MOVIDO), ("infill", _COLOR_INFILL),
                             ("skip", _COLOR_SKIP),
                             ("fuera_dem", _COLOR_FUERA), ("fuera_bloque", _COLOR_FUERA), ("km", _COLOR_TRACK),
                             ("sin_acceso", _COLOR_SKIP), ("fold", _COLOR_FOLD), ("fold_bajo", _COLOR_SKIP)):
            b = QLabel("")
            b.setStyleSheet(gw._estilo_badge(color))
            b.setSizePolicy(gw._valor_enum(QSizePolicy, "Maximum", "Policy"),
                            gw._valor_enum(QSizePolicy, "Fixed", "Policy"))
            self.badges[clave] = b
            fila.addWidget(b)
        fila.addStretch(1)
        v.addLayout(fila)
        self.lbl_resumen = QLabel("")
        self.lbl_resumen.setWordWrap(True)
        v.addWidget(self.lbl_resumen)

        self.acc_log = AcordeonSeccion()
        self.txt_log = QPlainTextEdit()
        self.txt_log.setReadOnly(True)
        self.txt_log.setMinimumHeight(140)
        self.acc_log.set_contenido(self.txt_log)
        v.addWidget(self.acc_log)
        self._ultimo_resumen = None
        self._render_resumen()
        return grp

    # ------------------------------------------------------------------
    # capas y campos
    # ------------------------------------------------------------------
    def refrescar_capas(self):
        """(Re)llena el combo de DEM (ráster), el de preplot (puntos) y las
        listas de offsets/barreras (cualquier capa vectorial), conservando
        lo que ya estaba elegido o marcado."""
        proyecto = self._proyecto()
        capas = list(proyecto.mapLayers().values())
        punto = gw._valor_enum(QgsWkbTypes, "PointGeometry", "GeometryType")

        def rellenar(cb, filtro):
            actual = cb.currentData() if cb.count() else None
            cb.blockSignals(True)
            cb.clear()
            cb.addItem(self.t("opt_select_layer"), None)
            for capa in sorted(capas, key=lambda c: c.name().lower()):
                if filtro(capa):
                    cb.addItem(capa.name(), capa.id())
            if actual is not None and cb.findData(actual) >= 0:
                cb.setCurrentIndex(cb.findData(actual))
            elif cb.count() == 2:  # una sola candidata: se elige sola
                cb.setCurrentIndex(1)
            cb.blockSignals(False)

        rellenar(self.cb_dem, lambda c: isinstance(c, QgsRasterLayer))
        rellenar(self.cb_preplot, lambda c: isinstance(c, QgsVectorLayer) and c.geometryType() == punto)
        rellenar(self.cb_receptoras, lambda c: isinstance(c, QgsVectorLayer) and c.geometryType() == punto)
        poligono = gw._valor_enum(QgsWkbTypes, "PolygonGeometry", "GeometryType")
        actual_b = self.cb_bloque.currentData() if self.cb_bloque.count() else None
        self.cb_bloque.blockSignals(True)
        self.cb_bloque.clear()
        self.cb_bloque.addItem(self.t("vt_sin_bloque"), None)
        for capa in sorted(capas, key=lambda c: c.name().lower()):
            if isinstance(capa, QgsVectorLayer) and capa.geometryType() == poligono:
                self.cb_bloque.addItem(capa.name(), capa.id())
        if actual_b is not None and self.cb_bloque.findData(actual_b) >= 0:
            self.cb_bloque.setCurrentIndex(self.cb_bloque.findData(actual_b))
        self.cb_bloque.blockSignals(False)
        if self.cb_receptoras.count() == 2 and self.cb_receptoras.currentIndex() == 1 \
                and self.cb_receptoras.currentData() == self.cb_preplot.currentData():
            self.cb_receptoras.setCurrentIndex(0)  # una sola capa de puntos: es el preplot, no se asume

        for lista in (self.lst_offsets, self.lst_barreras):
            marcadas = {lista.item(i).data(gw._valor_enum(Qt, "UserRole", "ItemDataRole"))
                        for i in range(lista.count()) if _es_marcado(lista.item(i))}
            lista.blockSignals(True)
            lista.clear()
            for capa in sorted(capas, key=lambda c: c.name().lower()):
                if not isinstance(capa, QgsVectorLayer) or not capa.isSpatial():
                    continue
                it = QListWidgetItem(capa.name())
                it.setData(gw._valor_enum(Qt, "UserRole", "ItemDataRole"), capa.id())
                it.setFlags(it.flags() | gw._valor_enum(Qt, "ItemIsUserCheckable", "ItemFlag"))
                it.setCheckState(_check_state(capa.id() in marcadas))
                lista.addItem(it)
            lista.blockSignals(False)
        self._on_preplot_cambiado()
        self._on_receptoras_cambiado()
        self._actualizar_conteo_capas()

    def _capa(self, cb):
        lid = cb.currentData()
        return self._proyecto().mapLayer(lid) if lid else None

    def _ids_marcados(self, lista):
        rol = gw._valor_enum(Qt, "UserRole", "ItemDataRole")
        return [lista.item(i).data(rol) for i in range(lista.count()) if _es_marcado(lista.item(i))]

    def _on_preplot_cambiado(self, _idx=None):
        capa = self._capa(self.cb_preplot)
        nombres = [f.name() for f in capa.fields()] if capa is not None else []

        def rellenar(cb, candidatos, opcional):
            actual = cb.currentText()
            cb.clear()
            if opcional:
                cb.addItem(self.t("none_option"), "")
            for n in nombres:
                cb.addItem(n, n)
            elegido = actual if actual in nombres else next((c for c in candidatos if c in nombres), None)
            if elegido is not None:
                cb.setCurrentIndex(cb.findData(elegido))

        rellenar(self.cb_campo_linea, _CANDIDATOS_LINEA, False)
        rellenar(self.cb_campo_estacion, _CANDIDATOS_ESTACION, False)
        rellenar(self.cb_campo_nombre, _CANDIDATOS_NOMBRE, True)
        n_sel = capa.selectedFeatureCount() if capa is not None else 0
        self.chk_seleccion.setEnabled(n_sel > 0)
        if n_sel == 0:
            self.chk_seleccion.setChecked(False)

    def _on_modo_cambiado(self, *_a):
        self._cel_crossline.setEnabled(self.rb_3d.isChecked())
        if hasattr(self, "chk_ruta"):
            self.chk_ruta.setEnabled(self.rb_3d.isChecked())

    def _actualizar_conteo_capas(self):
        for lista, lbl in ((self.lst_offsets, self.lbl_sel_offsets), (self.lst_barreras, self.lbl_sel_barreras)):
            n = len(self._ids_marcados(lista))
            lbl.setText(self.t("vt_capas_marcadas", n=n) if n else self.t("vt_capas_ninguna"))

    def _on_infill_cambiado(self, *_a):
        for cel in (self._cel_sep_infill, self._cel_max_infill, self._cel_margen_grados, self._cel_margen_dist):
            cel.setEnabled(self.chk_infill.isChecked())
        self._actualizar_resumen_avanzado()

    def _actualizar_resumen_avanzado(self):
        resumen = self.t(
            "vt_resumen_avanzado", area=f"{self.spn_area_isla.value():g}",
            desvio=f"{self.spn_desvio.value():g}",
            raster=self.t("vt_raster_si") if self.chk_raster.isChecked() else self.t("vt_raster_no"))
        self.acc_avanzado.set_textos(self.t("vt_acc_avanzado"), resumen)

    def _restablecer_vibro(self):
        p = vt.PerfilVibro()
        self.spn_largo.setValue(p.largo)
        self.spn_ancho.setValue(p.ancho)
        self.spn_radio.setValue(p.radio_giro_min)
        self.spn_cabeceo.setValue(p.pendiente_long_max)
        self.spn_rolido.setValue(p.pendiente_lat_max)
        self.spn_placa.setValue(p.pendiente_vibrar_max)

    # ------------------------------------------------------------------
    # i18n
    # ------------------------------------------------------------------
    def retranslate(self):
        """Lo que `_reg` no cubre: textos armados (acordeones, contadores,
        resumen) y la opción "(ninguno)" del campo de nombre."""
        self._actualizar_resumen_avanzado()
        self._actualizar_conteo_capas()
        self.acc_log.set_textos(self.t("vt_acc_log"))
        self._actualizar_resumen_fold()
        for sp in (self.spn_bin_inline, self.spn_bin_crossline):
            sp.setSpecialValueText(self.t("vt_bin_auto"))
        if self.cb_campo_nombre.count():
            self.cb_campo_nombre.setItemText(0, self.t("none_option"))
        if self.cb_bloque.count():
            self.cb_bloque.setItemText(0, self.t("vt_sin_bloque"))
        for cb in (self.cb_dem, self.cb_preplot, self.cb_receptoras):
            if cb.count():
                cb.setItemText(0, self.t("opt_select_layer"))
        self._render_resumen()

    # ------------------------------------------------------------------
    # ajustes guardados (perfil del vibro, distancias, corrimientos)
    # ------------------------------------------------------------------
    def _spins_guardados(self):
        return {
            "largo": self.spn_largo, "ancho": self.spn_ancho, "radio": self.spn_radio,
            "cabeceo": self.spn_cabeceo, "rolido": self.spn_rolido, "placa": self.spn_placa,
            "max_inline": self.spn_max_inline, "max_crossline": self.spn_max_crossline,
            "dist_offsets": self.spn_dist_offsets, "dist_barreras": self.spn_dist_barreras,
            "peso_cross": self.spn_peso_cross, "area_isla": self.spn_area_isla,
            "desvio": self.spn_desvio, "margen": self.spn_margen,
            "sep_infill": self.spn_sep_infill, "max_infill": self.spn_max_infill,
            "margen_grados": self.spn_margen_grados, "margen_dist": self.spn_margen_dist,
            "min_vps_zona": self.spn_min_vps_zona,
            "sep_lineas": self.spn_sep_lineas, "suavizado": self.spn_suavizado,
            "lineas_activas": self.spn_lineas_activas, "canales": self.spn_canales,
            "bin_inline": self.spn_bin_inline, "bin_crossline": self.spn_bin_crossline,
        }

    def _cargar_ajustes(self):
        s = QSettings()
        infill = s.value(_CLAVE_AJUSTES + "infill", None)
        if infill is not None:
            self.chk_infill.setChecked(str(infill).lower() in ("true", "1"))
        redis = s.value(_CLAVE_AJUSTES + "redistribuir", None)
        if redis is not None:
            self.chk_redistribuir.setChecked(str(redis).lower() in ("true", "1"))
        ruta = s.value(_CLAVE_AJUSTES + "ruta", None)
        if ruta is not None:
            self.chk_ruta.setChecked(str(ruta).lower() in ("true", "1"))
        calc_fold = s.value(_CLAVE_AJUSTES + "fold", None)
        if calc_fold is not None:
            self.chk_fold.setChecked(str(calc_fold).lower() in ("true", "1"))
        for clave, sp in self._spins_guardados().items():
            valor = s.value(_CLAVE_AJUSTES + clave, None)
            if valor is None:
                continue
            try:
                sp.setValue(int(float(valor)) if isinstance(sp, QSpinBox) else float(valor))
            except (TypeError, ValueError):
                pass

    def _guardar_ajustes(self):
        s = QSettings()
        s.setValue(_CLAVE_AJUSTES + "infill", "true" if self.chk_infill.isChecked() else "false")
        s.setValue(_CLAVE_AJUSTES + "fold", "true" if self.chk_fold.isChecked() else "false")
        s.setValue(_CLAVE_AJUSTES + "ruta", "true" if self.chk_ruta.isChecked() else "false")
        s.setValue(_CLAVE_AJUSTES + "redistribuir", "true" if self.chk_redistribuir.isChecked() else "false")
        for clave, sp in self._spins_guardados().items():
            s.setValue(_CLAVE_AJUSTES + clave, sp.value())

    # ------------------------------------------------------------------
    # ejecución
    # ------------------------------------------------------------------
    def _validar(self):
        dem = self._capa(self.cb_dem)
        preplot = self._capa(self.cb_preplot)
        if dem is None:
            return None, "vt_err_falta_dem"
        if dem.crs().isGeographic():
            return None, "vt_err_dem_geografico"
        if preplot is None:
            return None, "vt_err_falta_preplot"
        if not self.cb_campo_linea.currentData() or not self.cb_campo_estacion.currentData():
            return None, "vt_err_faltan_campos"
        if self.cb_campo_linea.currentData() == self.cb_campo_estacion.currentData():
            return None, "vt_err_campos_iguales"
        if self.chk_fold.isChecked():
            if self._capa(self.cb_receptoras) is None:
                return None, "vt_err_falta_receptoras"
            if not self.cb_campo_linea_rec.currentData():
                return None, "vt_err_falta_campo_rec"
        return (dem, preplot), None

    def _parametros(self, dem, preplot):
        from qgis.core import QgsProcessing

        temporal = getattr(QgsProcessing, "TEMPORARY_OUTPUT", "TEMPORARY_OUTPUT")
        if self.chk_seleccion.isChecked() and self.chk_seleccion.isEnabled():
            fuente = QgsProcessingFeatureSourceDefinition(preplot.id(), True)
        else:
            fuente = preplot.id()
        params = {
            "DEM": dem.id(),
            "PREPLOT": fuente,
            "CAMPO_LINEA": self.cb_campo_linea.currentData(),
            "CAMPO_ESTACION": self.cb_campo_estacion.currentData(),
            "CAMPO_NOMBRE": self.cb_campo_nombre.currentData() or "",
            "MODO": 1 if self.rb_3d.isChecked() else 0,
            "MAX_INLINE": self.spn_max_inline.value(),
            "MAX_CROSSLINE": self.spn_max_crossline.value(),
            "EXCLUSIONES": self._ids_marcados(self.lst_offsets),
            "DIST_EXCL": self.spn_dist_offsets.value(),
            "BARRERAS": self._ids_marcados(self.lst_barreras),
            "DIST_BARR": self.spn_dist_barreras.value(),
            "LARGO": self.spn_largo.value(),
            "ANCHO": self.spn_ancho.value(),
            "PEND_LONG": self.spn_cabeceo.value(),
            "PEND_LAT": self.spn_rolido.value(),
            "PEND_VIBRAR": self.spn_placa.value(),
            "RADIO_GIRO": self.spn_radio.value(),
            "PESO_CROSSLINE": self.spn_peso_cross.value(),
            "INFILL": self.chk_infill.isChecked(),
            "SEP_INFILL": self.spn_sep_infill.value(),
            "MAX_INFILL": self.spn_max_infill.value(),
            "MARGEN_GRADOS_INFILL": self.spn_margen_grados.value(),
            "MARGEN_DIST_INFILL": self.spn_margen_dist.value(),
            "MIN_VPS_ZONA": self.spn_min_vps_zona.value(),
            "SEP_LINEAS": self.spn_sep_lineas.value(),
            "SUAVIZADO_DEM": self.spn_suavizado.value(),
            "REDISTRIBUIR": self.chk_redistribuir.isChecked(),
            "OPTIMIZAR_RUTA": self.chk_ruta.isChecked() and self.rb_3d.isChecked(),
            "AREA_ISLA": self.spn_area_isla.value(),
            "DESVIO_MAX": self.spn_desvio.value(),
            "MARGEN": self.spn_margen.value(),
            "SALIDA_VPS": temporal,
            "SALIDA_TRACKS": temporal,
        }
        if self.chk_raster.isChecked():
            params["SALIDA_RASTER"] = temporal
        bloque = self._capa(self.cb_bloque)
        if bloque is not None:
            params["BLOQUE"] = bloque.id()
        if self.chk_fold.isChecked():
            rec = self._capa(self.cb_receptoras)
            if self.chk_rec_seleccion.isChecked() and self.chk_rec_seleccion.isEnabled():
                params["RECEPTORAS"] = QgsProcessingFeatureSourceDefinition(rec.id(), True)
            else:
                params["RECEPTORAS"] = rec.id()
            params.update({
                "CAMPO_LINEA_REC": self.cb_campo_linea_rec.currentData(),
                "LINEAS_ACTIVAS": self.spn_lineas_activas.value(),
                "CANALES": self.spn_canales.value(),
                "BIN_INLINE": self.spn_bin_inline.value(),
                "BIN_CROSSLINE": self.spn_bin_crossline.value(),
                "SALIDA_FOLD_ORIG": temporal,
                "SALIDA_FOLD_FINAL": temporal,
                "SALIDA_FOLD_DIF": temporal,
            })
        return params

    def _crear_algoritmo(self):
        from qgis.core import QgsApplication
        from .vibro_track_algorithm import ALG_FULL_ID, VibroTrackAlgorithm

        alg = QgsApplication.processingRegistry().createAlgorithmById(ALG_FULL_ID)
        if alg is None:  # proveedor no registrado (p. ej. Processing desactivado)
            alg = VibroTrackAlgorithm().create()
        return alg

    def _log(self, texto, es_error=False):
        if es_error:
            texto = "⚠ " + texto
        self.txt_log.appendPlainText(texto)
        QApplication.processEvents()

    def _al_progreso(self, valor):
        self.barra.setValue(int(valor))
        QApplication.processEvents()

    def _set_corriendo(self, si):
        self._corriendo = si
        self.btn_ejecutar.setEnabled(not si)
        self._fila_progreso.setVisible(si)
        self.btn_cancelar.setEnabled(si)
        if si:
            self.barra.setValue(0)

    def cancelar(self):
        if self._feedback is not None:
            self._feedback.cancel()
            self.btn_cancelar.setEnabled(False)
            self._log(self.t("vt_log_cancelando"))

    def ejecutar(self):
        if self._corriendo:
            return
        self.refrescar_capas()
        capas, error = self._validar()
        if error:
            QMessageBox.warning(self._w, self.t("warn_missing_data_title"), self.t(error))
            return
        dem, preplot = capas
        try:
            alg = self._crear_algoritmo()
        except Exception as e:
            QMessageBox.critical(self._w, self.t("vibro_track_title"), self.t("vt_err_algoritmo", error=e))
            return
        params = self._parametros(dem, preplot)
        self._guardar_ajustes()

        self.txt_log.clear()
        self._log(self.t("vt_log_inicio", hora=datetime.now().strftime("%H:%M:%S")))
        context = QgsProcessingContext()
        context.setProject(self._proyecto())
        self._feedback = _Feedback(self._log)
        self._feedback.progressChanged.connect(self._al_progreso)
        self._set_corriendo(True)
        try:
            ok_params, msg = alg.checkParameterValues(params, context)
            if not ok_params:
                raise RuntimeError(msg)
            resultado = alg.run(params, context, self._feedback)
            resultados, ok = resultado if isinstance(resultado, tuple) else (resultado, True)
        except Exception as e:  # el algoritmo ya informa sus errores por el feedback
            resultados, ok = {}, False
            self._log(str(e), True)
        finally:
            cancelado = self._feedback.isCanceled()
            self._set_corriendo(False)
            self._feedback = None

        if cancelado:
            self._log(self.t("vt_log_cancelado"))
            return
        if not ok or not resultados:
            self.acc_log.abrir(True)
            QMessageBox.critical(self._w, self.t("vibro_track_title"), self.t("vt_err_fallo"))
            return
        n_capas = self._cargar_salidas(resultados, context)
        self._ultimo_resumen = {k.lower(): v for k, v in resultados.items() if isinstance(v, (int, float))}
        self._render_resumen()
        self._log(self.t("vt_log_fin", n=n_capas))

    def _cargar_salidas(self, resultados, context):
        """Agrega las capas de salida al proyecto, en un grupo nuevo arriba
        del árbol de capas, simbolizadas por Estado."""
        from .vibro_track_algorithm import _COLORES_TRAMO, _COLORES_VP, _Estilo

        proyecto = self._proyecto()
        raiz = proyecto.layerTreeRoot()
        grupo = raiz.insertGroup(0, self.t("vt_grupo_capas", hora=datetime.now().strftime("%H:%M")))
        n = 0
        for clave, nombre_key, colores, es_linea in (
                ("SALIDA_VPS", "vt_capa_vps", _COLORES_VP, False),
                ("SALIDA_TRACKS", "vt_capa_tracks", _COLORES_TRAMO, True)):
            ref = resultados.get(clave)
            capa = context.takeResultLayer(ref) if isinstance(ref, str) else ref
            if capa is None:
                continue
            capa.setName(self.t(nombre_key))
            _Estilo(colores, es_linea).postProcessLayer(capa, context, None)
            proyecto.addMapLayer(capa, False)
            grupo.insertLayer(0 if es_linea else n, capa)
            n += 1
        nominal = int(resultados.get("FOLD_NOMINAL", 0) or 0)
        for clave, nombre_key, es_dif in (("SALIDA_FOLD_DIF", "vt_capa_fold_dif", True),
                                          ("SALIDA_FOLD_FINAL", "vt_capa_fold_final", False),
                                          ("SALIDA_FOLD_ORIG", "vt_capa_fold_orig", False)):
            ruta_f = resultados.get(clave)
            if not ruta_f:
                continue
            capa = QgsRasterLayer(ruta_f, self.t(nombre_key))
            if not capa.isValid():
                continue
            self._estilo_fold(capa, nominal, es_dif)
            proyecto.addMapLayer(capa, False)
            nodo = grupo.addLayer(capa)
            if clave != "SALIDA_FOLD_FINAL" and nodo is not None:
                nodo.setItemVisibilityChecked(False)  # se ve el final; los otros, a un clic
            n += 1
        ruta = resultados.get("SALIDA_RASTER")
        if ruta:
            capa = QgsRasterLayer(ruta, self.t("vt_capa_raster"))
            if capa.isValid():
                self._estilo_raster(capa)
                proyecto.addMapLayer(capa, False)
                grupo.addLayer(capa)
                n += 1
        return n

    def _estilo_fold(self, capa, nominal, es_dif):
        """Rampa de color: fold de rojo (0) a verde (nominal); diferencia en
        rojo (pierde) / blanco (igual) / azul (gana)."""
        try:
            from qgis.PyQt.QtGui import QColor
            from qgis.core import QgsColorRampShader, QgsRasterShader, QgsSingleBandPseudoColorRenderer
            ramp = QgsColorRampShader()
            ramp.setColorRampType(QgsColorRampShader.Interpolated)
            item = QgsColorRampShader.ColorRampItem
            if es_dif:
                stats = capa.dataProvider().bandStatistics(1)
                m = max(1.0, abs(stats.minimumValue), abs(stats.maximumValue))
                items = [item(-m, QColor("#b71c1c"), f"-{m:g}"), item(0, QColor("#f5f5f5"), "0"),
                         item(m, QColor("#1565c0"), f"+{m:g}")]
            else:
                top = max(1, nominal)
                items = [item(1, QColor("#b71c1c"), "1"), item(top * 0.5, QColor("#fb8c00"), f"{top * 0.5:g}"),
                         item(top * 0.9, QColor("#fdd835"), f"{top * 0.9:g}"),
                         item(top, QColor("#2e7d32"), f"{top} ({self.t('vt_nominal')})"),
                         item(top * 1.5, QColor("#1b5e20"), f"{top * 1.5:g}")]
            ramp.setColorRampItemList(items)
            shader = QgsRasterShader()
            shader.setRasterShaderFunction(ramp)
            capa.setRenderer(QgsSingleBandPseudoColorRenderer(capa.dataProvider(), 1, shader))
            capa.setOpacity(0.75)
        except Exception:  # nosec B110 - sin estilo, la capa igual se carga
            pass

    def _estilo_raster(self, capa):
        """Clases 0 no transita / 1 transita / 2 transita y vibra."""
        try:
            from qgis.PyQt.QtGui import QColor
            from qgis.core import QgsPalettedRasterRenderer
            clases = [
                QgsPalettedRasterRenderer.Class(0, QColor("#c62828"), self.t("vt_raster_0")),
                QgsPalettedRasterRenderer.Class(1, QColor("#f9a825"), self.t("vt_raster_1")),
                QgsPalettedRasterRenderer.Class(2, QColor("#2e7d32"), self.t("vt_raster_2")),
            ]
            capa.setRenderer(QgsPalettedRasterRenderer(capa.dataProvider(), 1, clases))
            capa.setOpacity(0.55)
        except Exception:  # nosec B110 - sin estilo, la capa igual se carga
            pass

    def _render_resumen(self):
        s = self._ultimo_resumen
        if not s:
            for b in self.badges.values():
                b.setVisible(False)
            self.lbl_resumen.setText(self.t("vt_resumen_vacio"))
            self.lbl_resumen.setStyleSheet(gw.ESTILO_ROTULO_TENUE)
            return
        self.lbl_resumen.setStyleSheet("")
        textos = {
            "ok": self.t("vt_badge_ok", n=int(s.get("ok", 0))),
            "movidos": self.t("vt_badge_movidos", n=int(s.get("movidos", 0))),
            "infill": self.t("vt_badge_infill", n=int(s.get("infill", 0))),
            "skip": self.t("vt_badge_skip", n=int(s.get("skip", 0))),
            "fuera_dem": self.t("vt_badge_fuera", n=int(s.get("fuera_dem", 0))),
            "fuera_bloque": self.t("vt_badge_fuera_bloque", n=int(s.get("fuera_bloque", 0))),
            "km": self.t("vt_badge_km", km=f"{s.get('km_track', 0.0):.2f}"),
            "sin_acceso": self.t("vt_badge_sin_acceso", n=int(s.get("sin_acceso", 0))),
            "fold": self.t("vt_badge_fold", n=int(s.get("fold_nominal", 0))),
            "fold_bajo": self.t("vt_badge_fold_bajo", pct=f"{s.get('pct_bajo_nominal', 0.0):.1f}"),
        }
        hay_fold = "fold_nominal" in s
        for clave, b in self.badges.items():
            b.setText(textos[clave])
            if clave == "fold":
                b.setVisible(hay_fold)
            elif clave == "fold_bajo":
                b.setVisible(hay_fold and s.get("pct_bajo_nominal", 0.0) > 0)
            else:
                b.setVisible(clave in ("ok", "km") or int(s.get(clave, 0)) > 0)
        self.lbl_resumen.setText(self.t(
            "vt_resumen", vps=int(s.get("vps", 0)), medio=f"{s.get('desplaz_medio', 0.0):.1f}",
            infill=int(s.get("infill", 0)), infill_max=f"{s.get('infill_desplaz_max', 0.0):.1f}",
            maximo=f"{s.get('desplaz_max', 0.0):.1f}", tramos=int(s.get("tramos", 0)),
            astar=int(s.get("tramos_astar", 0)), giro=int(s.get("tramos_giro", 0)),
            sin_paso=int(s.get("tramos_sin_paso", 0)), sin_acceso=int(s.get("sin_acceso", 0)), km=f"{s.get('km_track', 0.0):.2f}",
            recta=f"{s.get('km_recta', 0.0):.2f}")
            + ("\n" + self.t(
                "vt_resumen_fold_res", nominal=int(s.get("fold_nominal", 0)), minimo=int(s.get("fold_min_zona", 0)),
                medio=f"{s.get('fold_medio_zona', 0.0):.1f}", medio_orig=f"{s.get('fold_medio_zona_orig', 0.0):.1f}",
                pct=f"{s.get('pct_bajo_nominal', 0.0):.1f}", pierden=f"{s.get('pct_bins_pierden', 0.0):.1f}",
                perdida=int(s.get("perdida_max", 0))) if hay_fold else ""))
