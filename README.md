# GNSSeismic (plugin QGIS)

Plugin **bilingüe (español / inglés)** de QGIS para topografía **GNSS/RTK
y sísmica**: gestión de proyectos con base de datos SQLite compatible con
el esquema **PREPLOT / POSTPLOT** usado habitualmente en posicionamiento
de puntos sísmicos (fuentes y receptores), importación de datos de campo
de varias marcas de equipo GNSS/RTK, comparación contra el diseño,
generación de preplot, y consulta/exportación de la base de datos.

> **Estado: EXPERIMENTAL.** Este plugin está en desarrollo activo y se
> comparte para que un grupo chico de usuarios lo pruebe con sus propios
> datos reales y ayude a encontrarle problemas antes de un lanzamiento
> más estable. Puede tener errores, cambiar de interfaz de una versión a
> otra sin aviso previo, y algunas columnas quedan deliberadamente en
> blanco cuando el plugin no tiene todavía un dato o fórmula verificada
> para tu equipo/formato en particular (ver "Notas y limitaciones
> conocidas" más abajo) -- se prefiere dejarlas vacías a inventar un
> valor. Si lo probás, reportá lo que encuentres (ver "Cómo colaborar"
> al final) -- es justamente lo que hace falta para pulirlo.

> Este plugin se llamaba **"Gestor DC Topografía"** hasta la versión
> 1.3.0. Desde la **2.0.0** se renombró a **GNSSeismic** y cambió de
> interfaz: en vez de un único diálogo con pestañas, ahora es un
> **toolbar con un ícono por sección**; cada uno abre esa sección como
> una ventana independiente, para poder tener varias abiertas a la vez.
> Internamente también cambió de identificador (`gestor_dc` →
> `gnsseismic`), así que QGIS lo trata como un plugin nuevo: si ya tenías
> instalado "Gestor DC Topografía", desinstálalo aparte para no quedar
> con dos plugins duplicados (ver "Instalación" más abajo).

Un selector de idioma en el mismo toolbar (**Idioma / Language**) cambia
toda la interfaz —de todas las ventanas que tengas abiertas— entre
español e inglés en el momento, sin reiniciar el plugin.

## Qué hace

El toolbar **GNSSeismic** tiene cinco íconos, uno por sección (Proyecto,
Preplot Sísmico, Importar datos de campo, Base de Datos y Track de vibros);
cada sección se abre en una ventana independiente y no modal (podés tener
varias abiertas a la vez).

### 1. Proyecto

Crea un proyecto nuevo como una carpeta (con subcarpetas
`database/maps/preplot/posplot`) con una base de datos SQLite propia
(tablas `POSTPLOT`, `PREPLOT`, `TableDescriptions`, `COMPARACION` y
`ProjectSettings`), o abre uno ya existente -- con una ventana **"Mis
proyectos"** para cambiar con un clic entre todos los proyectos ya
usados, sin importar en qué carpeta o unidad esté cada uno. El recuadro
"Base de datos del proyecto" (ruta, botones Nuevo/Abrir/Mis proyectos/
Actualizar conteos, y los conteos POSTPLOT/PREPLOT/COMPARACION) queda
siempre visible; debajo, un botón despliega/oculta la configuración más
detallada del proyecto:

- **CRS de trabajo** (por defecto MAGNA-SIRGAS/Origen-Nacional,
  EPSG:9377, pero ajustable a cualquier CRS proyectado -- por ejemplo
  POSGAR/Gauss-Krüger para Argentina), guardado con cada proyecto para
  que cambiar de proyecto cambie también su sistema de coordenadas.
- **Geoide del proyecto** (opcional): cualquier ráster que QGIS abra
  directamente (GeoTIFF, GTX, ASCII Grid, o el binario Surfer GRD en que
  suele distribuirse el QGeoiCol2004 de IGAC), o el formato binario
  propietario **.ggf ("TNL GRID FILE") de Trimble**, leído con un parser
  propio incluido en el plugin.
- **Tipo de levantamiento** (2D/3D) y, si es 3D, los azimutes de línea
  fuente/receptora, usados para calcular Offset/Azimut de línea al
  importar datos de campo.
- **Factor de escala del proyecto** (terreno ↔ grilla, pensado para un
  futuro módulo de Estación Total): un punto de referencia (con un botón
  para tomarlo con un clic en el mapa) calcula el factor de la
  proyección, el de elevación y el combinado.

### 2. Importar datos de campo

Importa archivos de **cuatro marcas** de equipo GNSS/RTK, agrupadas bajo
un único botón "Agregar..." con un ítem por marca:

- **Trimble** (`.dc`/`.dsc`): registros KI (cinemático) y SO (estación,
  con control de calidad).
- **Hi-Target** (CSV o el binario `.raw` propio del equipo).
- **CHCNav/LandStar** (`.rw5`).
- **Stonex** (`.PD`, en realidad una base de datos SQLite propia).
- **SurPad** (`.rw5` y `.raw`).
- **SourceLink** (`.csv` con las posiciones de los vibros; el *Unit ID* de cada disparo se sube como *Surveyor*).
- **Inova** (`.xls` de los vibros: el COG de cada VP, con la altura de antena editable en la columna HI; los vibros del VP se suben como *Surveyor*).

Para cada punto, cuando el formato lo trae, se aprovechan satélites
usados, PDOP/HDOP/VDOP, duración de la ocupación, calidad de la
solución (Fijo/Flotante/Autónomo), y la distancia/nombre de la base RTK
usada. Si hay una base RTK física detectada entre los puntos cargados
(libre, sin corregir), la sección **"Corrección de base RTK"** permite
escribir o cargar su coordenada ya corregida por post-proceso, y el
plugin traslada todos los puntos levantados con esa base antes de
subirlos. La previsualización es editable (incluido un editor en bloque
para pisar de una sola vez la altura de antena o el Descriptor de todos
los puntos incluidos), se compara automáticamente contra el PREPLOT del
proyecto para decidir qué puntos subir, admite filtros SQL con presets
predefinidos (por ejemplo "Sin PREPLOT") y un asistente para armar
filtros propios sin escribir SQL, y permite verificar duplicados contra
la base antes de subir. Si hay un geoide asignado al proyecto, calcula
también la altura ortométrica (`Local_Height = WGS84_Height − N`). Al
confirmar, los puntos se insertan en `POSTPLOT` y se crea una capa de
puntos en el proyecto de QGIS, simbolizada por tipo.

**Corrección de época opcional (VEMOS).** La sección expandible
"Corrección de época (VEMOS / VEL-Ar)" (desactivada por defecto) lleva las
coordenadas de cada punto, RTK o RTX/PPP, de su época de observación a
una época destino (2018.000 por defecto, MAGNA-SIRGAS) con los modelos de
velocidades de SIRGAS VEMOS2022, VEMOS2017, VEMOS2015 o VEMOS2009 (lista
desplegable). Interpola con los nodos vecinos por inverso de la distancia
y aplica X(t0) = X(t) + V·(t0 − t). La previsualización muestra las
coordenadas planas sin y con corrección y sólo se sube la corregida. Los
cuatro modelos vienen incluidos en la carpeta `vemos_data/` (funciona sin
internet; si la borras, se descargan de sirgas.org o se cargan desde un TXT
con "Cargar archivo..."). La cobertura depende del modelo: VEMOS2022 cubre
sobre todo Sudamérica (hasta 13°N), VEMOS2017 y VEMOS2015 llegan hasta 32°N
y VEMOS2009 hasta 20°N; los puntos fuera de la zona no se corrigen y se
avisa. Sólo cambia la época, no el marco de referencia.

Para **Argentina** la lista incluye también **VEL-Ar v2.0** (IGN), que suma
los saltos y la relajación de los terremotos de Maule (2010) e Illapel
(2015); con época destino 2006.632 el resultado es POSGAR07. Sus grillas
vienen en `velar_data/` (ver `velar_data/LEEME.txt`: origen, cita y nota de
licencia). En el centro-oeste argentino VEMOS no es válido si el intervalo
cruza un terremoto, y el plugin lo avisa.

### 3. Preplot Sísmico

Genera puntos de diseño directamente desde el plugin, sin CSV externo,
en **Grilla 3D** (origen + azimut + espaciamientos + cantidad de
líneas/estaciones) o **Línea 2D** (dos puntos, u origen + azimut +
longitud), al estilo GPSeismic. También importa un preplot ya armado en
otro software: un archivo **SPS** (SEG rev. 2.1), un archivo **.qld**
("QLD9", formato binario propietario, leído con un parser propio), o una
capa de puntos ya cargada en QGIS (Shapefile, GeoPackage, CSV). Si la capa
no trae una columna con la línea y la estación pegadas, el plugin las
concatena solo (por ejemplo 1025 + 5092 → `10255092`), lo guarda como
`Station_Text` y `Station_Value`, y avisa al usuario. Todo se guarda en la
tabla `PREPLOT`.

### 4. Base de Datos

Consola de consultas SQL de sólo lectura (`SELECT`/`WITH`) sobre la base
del proyecto, con presets comunes y un asistente de filtro (columna,
condición, valor y conector Y/O con el botón "+"; el SQL completo queda
en "Modo Desarrollador (SQL)"), además de una sección "Buscar / Buscar y
reemplazar" para no tener que escribir SQL a mano. El resultado se
muestra como capa temporal en el mapa, admite edición en línea y borrado
de filas seleccionadas, y se puede exportar a **Shapefile**, **GeoPackage**,
**CSV** o **SPS** (.S01/.R01). El mapeo de columnas y el formato de salida
están plegados bajo un único botón expandible al pie de la ventana,
"Exportar consulta a:", para dejar el máximo espacio a la tabla.

Junto a "Buscar y reemplazar" hay una fila **Comparar dos consultas SQL**
(por ejemplo PREPLOT receptoras contra POSTPLOT receptoras): se elige una
consulta A (capa 1) y una B (capa 2) de la misma lista de la consola
(precargadas, guardadas o importadas) y se pulsa el botón azul. El plugin
agrega al mapa las dos capas de puntos unidas por líneas donde el nombre
coincide exactamente (los puntos sin pareja llevan otro ícono) y muestra
cuántos puntos hay en cada capa, cuántos coinciden y cuántos no. Es sólo
de lectura: no escribe en la base.

El botón **"⋯"** junto a las consultas tiene, además de renombrar /
importar / exportar consultas, dos herramientas de corrección de la base
(las dos con previsualización, copia de seguridad junto al archivo y una
sola transacción):

- **Recalcular Este/Norte sin transformación de datum...** (v2.89.0), para
  proyectos importados antes de la opción "Proyectar sin transformación de
  datum".
- **Llevar puntos RTX (época actual) a POSGAR 2007...** (v2.90.0): pasa la
  lat/lon de POSTPLOT de su época de observación (fecha juliana o
  Survey_Time) a POSGAR 2007, época 2006.632, con VEL-Ar v2.0 del IGN (por
  defecto) o con un modelo VEMOS (2022/2017/2015/2009, con avisos en la zona
  de Maule/Illapel), y corre Este/Norte y los Offset lo mismo. Trabaja sobre las filas de la
  consulta de POSTPLOT que esté en la consola (p. ej. filtrada por
  `Download_File`) o todo POSTPLOT. Lo corregido, y lo importado con
  "Corrección de época", queda anotado en la tabla `EpochCorrections` para
  no corregirlo dos veces, con la lat/lon y el Este/Norte antes y después.
  La consulta de ejemplo "Corrección de época: antes / después (Este/Norte)"
  los muestra con sus deltas.

### Track de vibros (simulación vibroseis)

Quinto ícono del toolbar: abre una ventana propia con el mismo estilo de
las demás secciones (tarjetas "Datos de entrada", "Ficha del vibro",
"Offsets para vibrar" y "Barreras de tránsito", opciones avanzadas
plegadas, botón verde "Generar track de vibros" con barra de progreso y
Cancelar, y un resumen con indicadores OK / Movidos / SKIP / km de track).
La ficha del vibro y las distancias se recuerdan entre sesiones, y las
capas de salida se agregan al proyecto en un grupo propio, ya
simbolizadas. El mismo cálculo está en la Caja de herramientas de
Processing, grupo **GNSSeismic > Sísmica**, para modelos y lotes. Simula un vibro (por defecto
de ~30 t; largo, ancho, cabeceo, rolido, pendiente bajo la placa y radio
de giro editables) sobre un **DEM en CRS proyectado** y, a partir del
**preplot de fuentes 2D o 3D** (por ejemplo una consulta de PREPLOT cargada
como capa, con "Sólo entidades seleccionadas"):

- **reubica los VPs** que caen en terreno no apto o dentro de un offset,
  corriéndolos lo mínimo posible inline (2D/3D) o crossline (3D); si no
  hay posición válida dentro de esos máximos, con **infill** (por defecto)
  se vibran en la posición válida más cercana de su línea, pegada al borde
  de la zona prohibida y separada de los demás VPs (Estado INFILL); sin
  infill, o si no hay lugar, quedan SKIP (con margen de seguridad
  configurable en grados y en metros respecto de las pendientes); en 3D,
  con **optimizar recorrido**, los VPs corridos que van seguidos se pasan
  todos al mismo lado, sobre la ruta paralela donde se vibran más (sin
  zigzag); las zonas aisladas por el DEM con pocos VPs (mesetas, bolsones)
  se consideran sin acceso y sus VPs van a infill donde el vibro llega;
  un VP se puede correr hacia la línea vecina, pero nunca a menos de 10 m
  de un VP de otra línea (si no, infill); el DEM se puede suavizar para
  borrar el monte de un modelo de superficie; como último recurso, los VPs que
  igual quedan sin acceso se ubican sobre el track de su línea; y con un
  **bloque del proyecto** (polígono) ningún VP se vibra fuera del límite;
- **genera el track** entre VPs consecutivos de cada línea: recta si se
  puede; si no, un rodeo calculado con A* con cabeceo y rolido según el
  rumbo del vibro, y marca los tramos con giros más cerrados que el radio
  del vibro (GIRO_CERRADO) o sin paso posible (SIN_PASO).

Opcionalmente calcula el **fold** (acordeón Fold): con una capa de
receptoras y un patch rectangular de N líneas activas x M canales genera
los rásters de fold del preplot original, del plan final y la diferencia,
con el fold nominal y el % de bins bajo el nominal.

Hay dos tipos de capas: **offsets para vibrar** (ductos, pozos, casas: no
se vibra cerca, pero se cruzan) y **barreras de tránsito** (lagunas,
alambrados, cultivos: no se pasa ni se vibra), con distancia general o
por entidad (campo `DIST_SEG`/`BUFFER`). Salidas: VPs reubicados, tracks
y, opcionalmente, un ráster de transitabilidad.

## Formatos de archivo de campo soportados

| Marca | Formato | Parser propio |
|---|---|---|
| Trimble | `.dc` / `.dsc` | `dc_parser.py` |
| Hi-Target | `.csv` / `.raw` | `hitarget_parser.py` / `hitarget_raw_parser.py` |
| CHCNav / LandStar | `.rw5` | `chcnav_parser.py` |
| Stonex | `.PD` (SQLite) | `stonex_parser.py` |
| SurPad | `.rw5` / `.raw` | `chcnav_parser.py` / `surpad_parser.py` |
| SourceLink (vibros) | `.csv` | `sourcelink_parser.py` |
| Inova (vibros, COG) | `.xls` | `inova_parser.py` (+ `_xlrd/`, xlrd BSD incluido) |

Los cuatro se reconstruyeron por ingeniería inversa, verificando cada
campo contra archivos reales y, cuando estuvo disponible, contra bases
de datos POSTPLOT reales exportadas por GPSeismic -- no hay
documentación oficial pública de ninguno de los cuatro formatos. Si tu
equipo genera un archivo con una estructura distinta (otro firmware o
modelo), es muy probable que el parser necesite un ajuste menor.

## Instalación

1. Descarga/clona esta carpeta (`gnsseismic/`).
2. Si tenías instalada una versión anterior con el nombre **"Gestor DC
   Topografía"**, desinstálala primero desde `Complementos > Administrar
   e instalar complementos > Instalados` (botón "Desinstalar complemento")
   — QGIS trata a `gnsseismic` como un plugin distinto de `gestor_dc`, así
   que si no la quitas quedarán las dos instaladas a la vez.
3. Copia la carpeta `gnsseismic/` dentro de la carpeta de plugins de tu
   perfil de QGIS:
   - Windows (QGIS 4.x): `C:\Users\<usuario>\AppData\Roaming\QGIS\QGIS4\profiles\default\python\plugins\`
   - Windows (QGIS 3.x): `C:\Users\<usuario>\AppData\Roaming\QGIS\QGIS3\profiles\default\python\plugins\`
   - Linux/Mac (QGIS 3.x o 4.x): `~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/`

   (el nombre de la carpeta de perfil -- `QGIS3` o `QGIS4` -- depende de
   la versión de QGIS instalada, no del plugin; si no la encontrás, abrí
   QGIS y mirá `Configuración > Perfiles de usuario > Abrir carpeta de
   perfil activo`).
4. Al venir marcado como **experimental**, QGIS no lo muestra por
   defecto en el Administrador de complementos: primero activá
   `Complementos > Administrar e instalar complementos > Configuración >
   "Mostrar también los complementos experimentales"`.
5. En `Complementos > Administrar e instalar complementos > Instalados`,
   marca **"GNSSeismic"**.
6. Aparecerá un nuevo toolbar **"GNSSeismic"** con cinco íconos (las cuatro
   secciones y Track de vibros) y una entrada **GNSSeismic** en el menú **Complementos** con
   esas mismas cuatro acciones, por si prefieres el menú o tienes el
   toolbar oculto.

## Idioma

El toolbar del plugin incluye un selector **Idioma / Language** (Español
/ English) que cambia toda la interfaz —títulos de ventana, etiquetas,
botones, mensajes, de las cuatro secciones a la vez, estén o no abiertas
en ese momento— sin perder lo que ya se cargó (proyecto abierto,
archivos cargados, resultados de una consulta, etc.). Los datos
guardados en la base (nombres de tabla, valores de `Descriptor`, etc.)
no cambian con el idioma de la interfaz, para no romper la
compatibilidad con el software de origen.

## Estructura de archivos

- `metadata.txt`, `__init__.py`, `icon.png` — metadatos del plugin.
- `gnsseismic.py` — registro del plugin en QGIS: arma el toolbar
  "GNSSeismic" (cinco íconos + selector de idioma) y el proveedor de
  Processing y el menú de
  Complementos; delega la lógica al controlador de `gnsseismic_windows.py`.
- `gnsseismic_windows.py` — `GNSSeismicController` (estado compartido y
  lógica de las cuatro secciones) y `_SectionWindow` (la ventana no modal
  que envuelve cada sección); integración con capas/CRS/ráster de QGIS.
  Enums escopados de Qt6 + fallback PyQt5.
- `vibro_track.py` — motor del track de vibros: transitabilidad
  anisotrópica, reubicación de VPs, A* y radio de giro (sólo numpy; scipy
  opcional; sin dependencias de QGIS).
- `fold.py` — fold con patch rectangular (líneas activas x canales),
  bins alineados a las receptoras; fold original contra final (sólo numpy).
- `vibro_track_ui.py` — ventana "Track de vibros" (arma los parámetros,
  ejecuta el algoritmo con progreso/Cancelar y carga las salidas).
- `vibro_track_algorithm.py` — algoritmo de Processing "Track de vibros" y
  proveedor de Processing de GNSSeismic (lectura del DEM con GDAL,
  exclusiones, salidas y estilos).
- `vemos_data/` — los cuatro TXT originales de VEMOS (SIRGAS/DGFI-TUM) y un `LEEME.txt`.
- `vemos.py` — modelos de velocidades VEMOS: lectura de las grillas, interpolación y cambio de época (sin dependencias de QGIS).
- `i18n.py` — diccionario de traducciones ES/EN y la función `t()` que las
  aplica; sin dependencias de QGIS.
- `dc_parser.py` — lector del formato Trimble `.dc`/`.dsc`.
- `hitarget_parser.py` / `hitarget_raw_parser.py` — lectores del CSV y
  del binario `.raw` de Hi-Target.
- `chcnav_parser.py` — lector del `.rw5` de CHCNav/LandStar.
- `stonex_parser.py` — lector de la base de datos SQLite (`.PD`) de
  Stonex.
- `surpad_parser.py` — lector del `.raw` de SurPad (y despachador `.rw5`/`.raw`).
- `sourcelink_parser.py` — lector del CSV de SourceLink (posiciones de vibros).
- `tabla_fija.py` — `QTableWidget` con columnas fijas a la izquierda (previsualización de campo).
- `ui_widgets.py` — widgets propios de la interfaz: interruptor (`ToggleSwitch`), bloque desplegable (`AcordeonSeccion`), lista compacta, etiqueta con texto resumido (`EtiquetaElidida`) y pestañas que toman el alto de la activa (`PestanasAltoActual`).
- `shared_project.py` — modo compartido opcional (bloqueo de un solo editor, copia local y publicación atómica).
- `punto_nombre.py` — Station (value)/Línea/Estaca derivados del nombre del punto.
- `inova_parser.py` — lector del `.xls` de Inova (algoritmo de la macro
  `ExtraerCOG_GPSeismic`); usa la copia de xlrd de `_xlrd/` (licencia BSD).
- `db_schema.py` — esquema SQLite (POSTPLOT/PREPLOT/TableDescriptions/
  COMPARACION/ProjectSettings), funciones de inserción/consulta, el
  editor de consultas de sólo lectura y el guardado de ajustes del
  proyecto; sin dependencias de QGIS.
- `geoid_utils.py` — fórmula de altura ortométrica (`H = h - N`); sin
  dependencias de QGIS.
- `ggf_reader.py` — lector propio del `.ggf` de Trimble para modelos de
  geoide, con interpolación bilineal; sin dependencias de QGIS ni GDAL.
- `qld_reader.py` — lector propio del `.qld` ("QLD9") de diseño/QC de
  puntos sísmicos; sin dependencias de QGIS.
- `csv_matcher.py` — lectura de CSV y emparejamiento de puntos por
  nombre.
- `preplot_generator.py` — generación de puntos de preplot sísmico
  (grilla 3D y línea 2D); sin dependencias de QGIS.
- `export_writers.py` — escritura del formato sísmico SPS (SEG rev. 2.1,
  .S01/.R01); sin dependencias de QGIS.
- `test_gnsseismic.py` — pruebas unitarias de parsers/lógica de datos
  (no requieren QGIS instalado; se corren con
  `python3 -m pytest test_gnsseismic.py -v`). Cubren los parsers de
  archivo y la lógica de base de datos/filtros/exportación -- no la
  interfaz de QGIS en sí, que se verifica a mano.
- `LICENSE` — GPLv3.

## Notas y limitaciones conocidas

- Varias columnas de la previsualización de "Importar datos de campo"
  (precisión 95%, hora de levantamiento GMT/local, offset de altura de
  antena por modelo de receptor, factor de escala/convergencia) se
  calculan con fórmulas verificadas al milímetro/segundo contra archivos
  y bases de datos POSTPLOT reales del autor, pero dependen de datos que
  sólo algunos formatos traen, o de tablas de calibración que se
  completan de a un receptor/semana de trabajo por vez, a medida que
  aparece un archivo real para verificar -- si tu equipo o tu rango de
  fechas todavía no está cubierto, esas columnas quedan en blanco en vez
  de mostrar un valor adivinado. Si tenés un archivo real de un
  receptor/formato que no se complete, es justo el tipo de reporte que
  ayuda a pulir el plugin (ver "Cómo colaborar" abajo).
- La separación del nombre del punto en "Línea" (Track) y "Estaca" (Bin)
  es una heurística configurable (número de dígitos iniciales); ajústala
  a la convención de nomenclatura real de tu proyecto o desactívala
  (0 dígitos) si no aplica.
- El panel de consultas de "Base de Datos" sólo permite `SELECT`/`WITH`
  (una sola sentencia, sin `INSERT`/`UPDATE`/`DELETE`/`DROP`/`ATTACH`/
  etc.); para modificar datos usa las otras secciones del plugin, o
  "Buscar y reemplazar" dentro de la misma sección. Con el campo "Buscar"
  vacío, "Reemplazar" actualiza la columna completa (todas las filas de la
  tabla) con el valor de "Reemplazar por", siempre con una advertencia
  previa de que los datos de esa columna van a cambiar. Marcando "Bloque: solo filas de la consulta
  actual" el cambio se limita a las filas que trae la consulta SQL de la consola
  (cualquier consulta de una sola tabla, con todas las condiciones, ORDER BY y
  LIMIT que quieras; no se admite JOIN, UNION, GROUP BY ni WITH).
- La exportación SPS genera los archivos de puntos de Fuente (.S01) y
  Receptor (.R01); no genera el archivo relacional (.X01), que requiere
  información de geometría de arreglo/canales que este plugin no modela.
- El geoide se aplica sobre un único punto por vez (no una operación
  matricial); para levantamientos muy grandes esto es más lento, pero
  evita depender de que el ráster esté registrado como "vertical shift
  grid" de PROJ. Si un punto cae fuera de la extensión del geoide, esa
  fila queda sin `Geoid_Height`/`Local_Height` (no se interrumpe la
  importación).
- Los formatos `.dc`/`.dsc` (Trimble), `.raw` (Hi-Target) y `.PD`
  (Stonex) no tienen documentación oficial pública; sus parsers se
  construyeron por inspección directa de archivos reales y, cuando fue
  posible, verificación contra bases de datos POSTPLOT reales de
  GPSeismic.
- Cada sección abre en su propia ventana (no modal), y las cuatro se
  arman al activar el plugin (no sólo cuando se abren por primera vez),
  para que un cambio en "Proyecto" (por ejemplo, cargar un geoide nuevo)
  se refleje de inmediato en las otras secciones aunque todavía no se
  hayan abierto en la sesión.
- Al cerrar una ventana de sección con la X no se pierde lo que tenía
  cargado (proyecto abierto, archivos cargados, último resultado de
  comparación, etc.): simplemente se oculta, y se reconstruye tal cual
  estaba al volver a abrirla desde el toolbar.

## Cómo colaborar / reportar problemas

Este plugin se comparte como **experimental** justamente para recibir
reportes de gente que lo prueba con sus propios datos y equipos. Si
encontrás un error, un cálculo que no coincide con tu software de
referencia, o una columna que debería completarse y queda en blanco,
abrí un issue en el tracker del repositorio con, si es posible, el
archivo real (o un fragmento) que lo dispara -- es la forma más rápida
de verificarlo y corregirlo, siguiendo el mismo criterio de este plugin
de nunca adivinar un valor sin poder comprobarlo contra un dato real.

- Repositorio: https://github.com/topoedw05-dot/gnsseismic
- Reportar un problema: https://github.com/topoedw05-dot/gnsseismic/issues


## Proyecto compartido (opcional)

Para que varias oficinas (por ejemplo la oficina de campo y Buenos Aires)
vean o procesen el mismo proyecto a través de una carpeta sincronizada
(Google Drive para escritorio u otra), en la pestaña **Proyecto** use
*Compartir este proyecto...* (o responda que sí al crear uno nuevo). Es
opcional: un proyecto no compartido funciona exactamente como siempre.

- **Un solo editor a la vez.** Quien abre primero edita; el resto abre el
  proyecto en **solo lectura** (con un aviso rojo en las pestañas que
  escriben) y puede ver el avance. Un lector puede *Tomar el control* si el
  editor terminó o quedó colgado; el anterior pasa a solo lectura y sus
  cambios no publicados se guardan como respaldo en su computador.
- **Copia local + publicación.** El editor trabaja sobre una copia local y
  el plugin **publica** la base completa en la carpeta compartida (reemplazo
  atómico) después de cada cambio, cada minuto si hubo cambios, al cerrar y
  con *Publicar ahora*. Los lectores siempre reciben una versión completa
  (la última publicada) y la renuevan con *Actualizar*.
- **Archivos de campo, mapas, preplot:** viven en la misma carpeta del
  proyecto y se abren con las rutas de la unidad de Drive como cualquier
  archivo.
- Junto a la base se crean `<base>.sqlite.shared.json` (marca de proyecto
  compartido) y `<base>.sqlite.lock.json` (quién edita). No los borre a
  mano salvo que nadie esté editando. El bloqueo es un aviso: Drive tarda en
  sincronizar y en campo puede no haber internet, así que dos personas
  pueden verse libres durante unos instantes; el plugin lo detecta en el
  siguiente latido (cada minuto).
