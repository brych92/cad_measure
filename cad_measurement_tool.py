"""CAD-like measurement tool integrated with the native QGIS measure menu."""

import math
import os

from qgis.core import (
    QgsApplication,
    QgsDistanceArea,
    QgsGeometry,
    QgsPointLocator,
    QgsPointXY,
    QgsProject,
    QgsSettings,
    QgsUnitTypes,
    QgsWkbTypes,
)
from qgis.PyQt.QtCore import QCoreApplication, QLocale, Qt, QTimer, QTranslator
from qgis.PyQt.QtGui import QColor, QCursor, QIcon, QPalette
from qgis.PyQt.QtWidgets import QLabel, QToolBar, QToolButton
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand, QgsSnapIndicator

try:
    # QAction moved from QtWidgets in Qt 5 to QtGui in Qt 6.
    from qgis.PyQt.QtGui import QAction
except ImportError:
    from qgis.PyQt.QtWidgets import QAction


PLUGIN_MENU = "&CAD Measure tool"
MEASURE_ACTION_NAMES = {
    "mActionMeasure",
    "mActionMeasureArea",
    "mActionMeasureAngle",
    "mActionMeasureAzimuth",
    "mActionMeasureBearing",
}


def _tool_tr(message):
    return QCoreApplication.translate("ProjectCrsMeasurementTool", message)


def segment_length(first, second):
    """Return Cartesian distance between two points in map units."""
    return math.hypot(second.x() - first.x(), second.y() - first.y())


def angle_degrees(previous, vertex, current):
    """Return the 0..180 degree angle at *vertex*, or None for zero length."""
    first_x = previous.x() - vertex.x()
    first_y = previous.y() - vertex.y()
    second_x = current.x() - vertex.x()
    second_y = current.y() - vertex.y()
    first_length = math.hypot(first_x, first_y)
    second_length = math.hypot(second_x, second_y)
    if first_length == 0 or second_length == 0:
        return None

    cosine = (first_x * second_x + first_y * second_y) / (
        first_length * second_length
    )
    return math.degrees(math.acos(max(-1.0, min(1.0, cosine))))


def polygon_area(points):
    """Return a non-negative planar area, including for self-intersections."""
    if len(points) < 3:
        return 0.0

    ring = [QgsPointXY(point) for point in points]
    if ring[0] != ring[-1]:
        ring.append(QgsPointXY(ring[0]))

    try:
        geometry = _polygon_geometry(points)
        area = geometry.area()
        if math.isfinite(area):
            return abs(area)
    except Exception:
        # An invalid live sketch must never break the interactive map tool.
        pass

    twice_area = 0.0
    for first, second in zip(ring, ring[1:]):
        twice_area += first.x() * second.y() - second.x() * first.y()
    return abs(twice_area) / 2.0


def _polygon_geometry(points):
    if len(points) < 3:
        return QgsGeometry()

    ring = [QgsPointXY(point) for point in points]
    if ring[0] != ring[-1]:
        ring.append(QgsPointXY(ring[0]))
    geometry = QgsGeometry.fromPolygonXY([ring])
    if geometry.isNull() or geometry.isEmpty():
        return QgsGeometry()
    try:
        if not geometry.isGeosValid():
            valid_geometry = geometry.makeValid()
            if not valid_geometry.isNull() and not valid_geometry.isEmpty():
                geometry = valid_geometry
    except Exception:
        pass
    return geometry


def measurement_values(fixed_points, cursor_point, unit_to_meters=1.0):
    """Calculate live Cartesian values for fixed vertices plus the cursor."""
    if not fixed_points or cursor_point is None:
        return None

    live_segment = segment_length(fixed_points[-1], cursor_point)
    fixed_length = sum(
        segment_length(first, second)
        for first, second in zip(fixed_points, fixed_points[1:])
    )
    factor = unit_to_meters if math.isfinite(unit_to_meters) else 1.0
    values = {
        "total_m": (fixed_length + live_segment) * factor,
        "segment_m": live_segment * factor,
        "angle_deg": None,
        "area_m2": 0.0,
    }
    if len(fixed_points) >= 2:
        values["angle_deg"] = angle_degrees(
            fixed_points[-2],
            fixed_points[-1],
            cursor_point,
        )
        values["area_m2"] = polygon_area(
            list(fixed_points) + [cursor_point]
        ) * factor * factor
    return values


def geographic_measurement_values(
    fixed_points,
    cursor_point,
    crs,
    transform_context,
    ellipsoid,
):
    """Measure geographic coordinates geodesically and return metric values."""
    if not fixed_points or cursor_point is None:
        return None

    distance_area = QgsDistanceArea()
    distance_area.setSourceCrs(crs, transform_context)
    if ellipsoid and str(ellipsoid).upper() != "NONE":
        distance_area.setEllipsoid(ellipsoid)
    elif crs.ellipsoidAcronym():
        distance_area.setEllipsoid(crs.ellipsoidAcronym())

    def length_m(first, second):
        measured = distance_area.measureLine(first, second)
        return distance_area.convertLengthMeasurement(
            measured,
            QgsUnitTypes.DistanceMeters,
        )

    live_segment = length_m(fixed_points[-1], cursor_point)
    values = {
        "total_m": live_segment + sum(
            length_m(first, second)
            for first, second in zip(fixed_points, fixed_points[1:])
        ),
        "segment_m": live_segment,
        "angle_deg": None,
        "area_m2": 0.0,
    }
    if len(fixed_points) < 2:
        return values

    if (
        fixed_points[-2] != fixed_points[-1]
        and fixed_points[-1] != cursor_point
    ):
        first_bearing = distance_area.bearing(
            fixed_points[-1],
            fixed_points[-2],
        )
        second_bearing = distance_area.bearing(
            fixed_points[-1],
            cursor_point,
        )
        difference = abs(
            (second_bearing - first_bearing + math.pi) % (2 * math.pi)
            - math.pi
        )
        values["angle_deg"] = math.degrees(difference)

    geometry = _polygon_geometry(list(fixed_points) + [cursor_point])
    if not geometry.isNull() and not geometry.isEmpty():
        measured_area = abs(distance_area.measureArea(geometry))
        values["area_m2"] = distance_area.convertAreaMeasurement(
            measured_area,
            QgsUnitTypes.AreaSquareMeters,
        )
    return values


def _format_number(value, decimals=2):
    if not math.isfinite(value):
        return "—"
    return f"{value:,.{decimals}f}".replace(",", " ")


def _distance_unit_to_meters(crs):
    try:
        factor = QgsUnitTypes.fromUnitToUnitFactor(
            crs.mapUnits(),
            QgsUnitTypes.DistanceMeters,
        )
        if math.isfinite(factor) and factor > 0:
            return factor
    except Exception:
        pass
    return 1.0


def _unit_label(unit, fallback):
    try:
        label = QgsUnitTypes.toAbbreviatedString(unit)
        if label:
            return label
    except Exception:
        pass
    return fallback


def _standard_measure_color():
    settings = QgsSettings()
    return QColor(
        settings.value("/qgis/default_measure_color_red", 222, type=int),
        settings.value("/qgis/default_measure_color_green", 155, type=int),
        settings.value("/qgis/default_measure_color_blue", 67, type=int),
    )


def _css_rgba(color, alpha=255):
    return f"rgba({color.red()}, {color.green()}, {color.blue()}, {alpha})"


class ProjectCrsMeasurementTool(QgsMapToolEmitPoint):
    """Measure planarly in projected CRS and geodesically in geographic CRS."""

    def __init__(self, iface):
        self.iface = iface
        self._canvas = iface.mapCanvas()
        super().__init__(self._canvas)
        self.setCursor(QCursor(Qt.CursorShape.CrossCursor))

        self._fixed_points = []
        self._cursor_point = None
        self._line_band = QgsRubberBand(
            self._canvas,
            QgsWkbTypes.LineGeometry,
        )
        self._line_band.setWidth(2)
        self._line_band.setIcon(QgsRubberBand.ICON_CIRCLE)
        self._line_band.setIconSize(7)

        self._area_band = QgsRubberBand(
            self._canvas,
            QgsWkbTypes.PolygonGeometry,
        )
        self._area_band.setWidth(1)
        self._snap_indicator = QgsSnapIndicator(self._canvas)

        self._tooltip = QLabel(self._canvas)
        self._tooltip.setObjectName("cadMeasureTooltip")
        self._tooltip.setAttribute(
            Qt.WidgetAttribute.WA_TransparentForMouseEvents,
            True,
        )
        self._tooltip.setTextFormat(Qt.TextFormat.RichText)
        self._tooltip_label_color = ""
        self._tooltip_value_color = ""
        self._apply_standard_appearance()
        self._tooltip.hide()

    def activate_tool(self):
        self.reset()
        self._apply_standard_appearance()
        self._canvas.setMapTool(self)
        self._canvas.setFocus()
        return True

    def _apply_standard_appearance(self):
        measure_color = _standard_measure_color()
        line_color = QColor(measure_color)
        line_color.setAlpha(230)
        area_stroke_color = QColor(measure_color)
        area_stroke_color.setAlpha(170)
        area_fill_color = QColor(measure_color)
        area_fill_color.setAlpha(35)
        self._line_band.setColor(line_color)
        self._area_band.setStrokeColor(area_stroke_color)
        self._area_band.setFillColor(area_fill_color)

        palette = self.iface.mainWindow().palette()
        background = palette.color(QPalette.ColorRole.Window)
        foreground = palette.color(QPalette.ColorRole.WindowText)
        muted = palette.color(
            QPalette.ColorGroup.Disabled,
            QPalette.ColorRole.WindowText,
        )
        border = palette.color(QPalette.ColorRole.Mid)
        self._tooltip_label_color = _css_rgba(muted)
        self._tooltip_value_color = _css_rgba(foreground)
        self._tooltip.setPalette(palette)
        self._tooltip.setStyleSheet(
            "QLabel {"
            f" background-color: {_css_rgba(background, 205)};"
            f" color: {_css_rgba(foreground)};"
            f" border: 1px solid {_css_rgba(border, 180)};"
            " border-radius: 4px;"
            " padding: 5px 7px;"
            " font-size: 9pt;"
            "}"
        )

    def reset(self):
        self._fixed_points = []
        self._cursor_point = None
        if self._line_band is not None:
            self._line_band.reset(QgsWkbTypes.LineGeometry)
        if self._area_band is not None:
            self._area_band.reset(QgsWkbTypes.PolygonGeometry)
        if self._tooltip is not None:
            self._tooltip.hide()
        if self._snap_indicator is not None:
            self._snap_indicator.setMatch(QgsPointLocator.Match())

    def _unit_to_meters(self):
        return _distance_unit_to_meters(QgsProject.instance().crs())

    def _measurement_values(self):
        project = QgsProject.instance()
        crs = project.crs()
        if crs.isGeographic():
            return geographic_measurement_values(
                self._fixed_points,
                self._cursor_point,
                crs,
                project.transformContext(),
                project.ellipsoid(),
            )
        return measurement_values(
            self._fixed_points,
            self._cursor_point,
            self._unit_to_meters(),
        )

    def _snapped_point(self, event, relaxed=False):
        match = self._canvas.snappingUtils().snapToMap(
            event.pos(),
            None,
            relaxed,
        )
        self._snap_indicator.setMatch(match)
        if match.isValid():
            return QgsPointXY(match.point())
        return QgsPointXY(event.mapPoint())

    def _tooltip_html(self, values):
        distance_unit = _unit_label(QgsUnitTypes.DistanceMeters, "m")
        area_unit = _unit_label(QgsUnitTypes.AreaSquareMeters, "m²")
        label_style = (
            f"color:{self._tooltip_label_color}; padding-right:12px;"
        )
        value_style = (
            f"color:{self._tooltip_value_color};"
            " font-weight:600; text-align:right;"
        )

        def row(label, value):
            return (
                f'<tr><td style="{label_style}">{label}</td>'
                f'<td style="{value_style}">{value}</td></tr>'
            )

        if len(self._fixed_points) == 1:
            rows = row(
                _tool_tr("Length"),
                f"{_format_number(values['segment_m'])} {distance_unit}",
            )
        else:
            angle = values["angle_deg"]
            angle_text = "—" if angle is None else f"{_format_number(angle, 1)}°"
            rows = "".join(
                (
                    row(
                        _tool_tr("Total length"),
                        f"{_format_number(values['total_m'])} {distance_unit}",
                    ),
                    row(
                        _tool_tr("Last segment"),
                        f"{_format_number(values['segment_m'])} {distance_unit}",
                    ),
                    row(_tool_tr("Angle"), angle_text),
                    row(
                        _tool_tr("Area"),
                        f"{_format_number(values['area_m2'])} {area_unit}",
                    ),
                )
            )
        return f'<table cellspacing="0" cellpadding="1">{rows}</table>'

    def _move_tooltip(self, mouse_position):
        self._tooltip.adjustSize()
        margin = 6
        x = mouse_position.x() + 18
        y = mouse_position.y() + 18
        x = min(
            x,
            max(margin, self._canvas.width() - self._tooltip.width() - margin),
        )
        y = min(
            y,
            max(margin, self._canvas.height() - self._tooltip.height() - margin),
        )
        self._tooltip.move(max(margin, x), max(margin, y))

    def _update_preview(self, mouse_position=None):
        if not self._fixed_points or self._cursor_point is None:
            self._tooltip.hide()
            return

        live_points = self._fixed_points + [self._cursor_point]
        line_geometry = QgsGeometry.fromPolylineXY(live_points)
        self._line_band.setToGeometry(line_geometry, None)
        self._line_band.show()

        if len(live_points) >= 3:
            ring = live_points + [live_points[0]]
            self._area_band.setToGeometry(
                QgsGeometry.fromPolygonXY([ring]),
                None,
            )
            self._area_band.show()
        else:
            self._area_band.reset(QgsWkbTypes.PolygonGeometry)

        values = self._measurement_values()
        self._tooltip.setText(self._tooltip_html(values))
        self._tooltip.adjustSize()
        if mouse_position is not None:
            self._move_tooltip(mouse_position)
        self._tooltip.show()
        self._tooltip.raise_()

    def canvasMoveEvent(self, event):
        # Relaxed hover snapping avoids synchronously building snapping indexes.
        snapped_point = self._snapped_point(event, relaxed=True)
        if not self._fixed_points:
            return
        self._cursor_point = snapped_point
        self._update_preview(event.pos())

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self.reset()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return

        point = self._snapped_point(event)
        self._fixed_points.append(point)
        self._cursor_point = QgsPointXY(point)
        self._update_preview(event.pos())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            if self._fixed_points:
                self._fixed_points.pop()
                if self._fixed_points:
                    self._update_preview()
                else:
                    self.reset()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            if self._fixed_points:
                self.reset()
            else:
                self._canvas.unsetMapTool(self)
            event.accept()
            return
        super().keyPressEvent(event)

    def deactivate(self):
        self.reset()
        super().deactivate()

    def shutdown(self):
        if self._canvas.mapTool() is self:
            self._canvas.unsetMapTool(self)
        self.reset()
        for band in (self._line_band, self._area_band):
            if band is not None:
                self._canvas.scene().removeItem(band)
        self._line_band = None
        self._area_band = None
        if self._snap_indicator is not None:
            self._snap_indicator.setMatch(QgsPointLocator.Match())
            self._snap_indicator = None
        if self._tooltip is not None:
            self._tooltip.deleteLater()
            self._tooltip = None
        self.deleteLater()


class CadMeasurementPlugin:
    """QGIS plugin controller and native UI integration."""

    def __init__(self, iface):
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.translator = None
        self.action = None
        self.map_tool = None
        self.native_menu = None
        self.attributes_toolbar = None
        self.action_group = None
        self.fallback_toolbar_icon = False

    def tr(self, message):
        return QCoreApplication.translate("CadMeasurementPlugin", message)

    def _load_translator(self):
        locale = QgsSettings().value("locale/userLocale", "", type=str)
        if not locale:
            locale = QLocale.system().name()
        language = str(locale).split("_", 1)[0].lower()
        translation_path = os.path.join(
            self.plugin_dir,
            "i18n",
            f"cad_measure_{language}.qm",
        )
        if not os.path.exists(translation_path):
            return

        translator = QTranslator()
        if translator.load(translation_path):
            QCoreApplication.installTranslator(translator)
            self.translator = translator

    def initGui(self):
        self._load_translator()
        self.map_tool = ProjectCrsMeasurementTool(self.iface)
        self.action = QAction(
            QIcon(os.path.join(self.plugin_dir, "icon.png")),
            self.tr("CAD measurement in project CRS"),
            self.iface.mainWindow(),
        )
        self.action.setObjectName("cadMeasureProjectCrsAction")
        self.action.setToolTip(
            self.tr(
                "Measure distance, angle and area in the project coordinate "
                "reference system"
            )
        )
        self.action.setCheckable(True)
        self.action.triggered.connect(self.activate_measurement_tool)
        self.map_tool.activated.connect(self._map_tool_activated)
        self.map_tool.deactivated.connect(self._map_tool_deactivated)

        self.iface.addPluginToMenu(PLUGIN_MENU, self.action)
        self._add_action_to_measure_dropdown()
        # In some QGIS builds the toolbar tool button gets its menu after
        # Python plugins are initialized. Retry after the event loop starts.
        QTimer.singleShot(0, self._ensure_action_in_measure_dropdown)
        QTimer.singleShot(750, self._ensure_action_in_measure_dropdown)

    def _native_measure_action(self):
        action_getter = getattr(self.iface, "actionMeasure", None)
        return action_getter() if action_getter is not None else None

    def _attributes_tool_bar(self):
        toolbar_getter = getattr(self.iface, "attributesToolBar", None)
        if toolbar_getter is not None:
            toolbar = toolbar_getter()
            if toolbar is not None:
                return toolbar

        for toolbar in self.iface.mainWindow().findChildren(QToolBar):
            if toolbar.objectName() in {
                "mAttributesToolBar",
                "Attributes",
            }:
                return toolbar
        return None

    def _find_measure_menu(self, toolbar, native_measure_action):
        def is_measure_menu(menu):
            if menu is None:
                return False
            menu_actions = menu.actions()
            return native_measure_action in menu_actions or any(
                action.objectName() in MEASURE_ACTION_NAMES
                for action in menu_actions
            )

        def menu_from_button(tool_button):
            if not isinstance(tool_button, QToolButton):
                return None
            menu = tool_button.menu()
            if menu is None:
                return None
            default_action = tool_button.defaultAction()
            if (
                default_action is native_measure_action
                or (
                    default_action is not None
                    and default_action.objectName() in MEASURE_ACTION_NAMES
                )
                or is_measure_menu(menu)
            ):
                return menu
            return None

        # The toolbar dropdown is not the main-window QMenu named
        # "mMenuMeasure". Resolve the actual widget created for the native
        # toolbar action first.
        if toolbar is not None:
            toolbar_actions = []
            if native_measure_action is not None:
                toolbar_actions.append(native_measure_action)
            toolbar_actions.extend(
                action
                for action in toolbar.actions()
                if action.objectName() in MEASURE_ACTION_NAMES
                and action not in toolbar_actions
            )
            for action in toolbar_actions:
                menu = menu_from_button(toolbar.widgetForAction(action))
                if menu is not None:
                    return menu

        containers = []
        if toolbar is not None:
            containers.append(toolbar)
        containers.append(self.iface.mainWindow())
        seen_buttons = set()
        for container in containers:
            for tool_button in container.findChildren(QToolButton):
                button_id = id(tool_button)
                if button_id in seen_buttons:
                    continue
                seen_buttons.add(button_id)
                menu = menu_from_button(tool_button)
                if menu is not None:
                    return menu

        # Some builds attach the dropdown directly to the native QAction.
        if native_measure_action is not None:
            action_menu = native_measure_action.menu()
            if is_measure_menu(action_menu):
                return action_menu
        return None

    def _add_action_to_measure_dropdown(self):
        if not self._ensure_action_in_measure_dropdown():
            toolbar = self._attributes_tool_bar()
            if toolbar is not None:
                toolbar.addAction(self.action)
                self.attributes_toolbar = toolbar
            else:
                self.iface.addToolBarIcon(self.action)
                self.fallback_toolbar_icon = True

    def _ensure_action_in_measure_dropdown(self):
        if self.action is None:
            return False

        native_action = self._native_measure_action()
        toolbar = self._attributes_tool_bar()
        native_menu = self._find_measure_menu(toolbar, native_action)

        if native_action is not None and self.action_group is None:
            action_group = native_action.actionGroup()
            if action_group is not None:
                action_group.addAction(self.action)
                self.action_group = action_group

        if native_menu is not None:
            if self.attributes_toolbar is not None:
                self.attributes_toolbar.removeAction(self.action)
                self.attributes_toolbar = None
            if self.fallback_toolbar_icon:
                self.iface.removeToolBarIcon(self.action)
                self.fallback_toolbar_icon = False
            if self.action not in native_menu.actions():
                native_menu.addAction(self.action)
            self.native_menu = native_menu
            return True
        return False

    def _remove_action_from_measure_tools(self):
        if self.native_menu is not None:
            self.native_menu.removeAction(self.action)
        if self.attributes_toolbar is not None:
            self.attributes_toolbar.removeAction(self.action)
        if self.fallback_toolbar_icon and self.action is not None:
            self.iface.removeToolBarIcon(self.action)

        if self.action_group is not None:
            self.action_group.removeAction(self.action)

        self.native_menu = None
        self.attributes_toolbar = None
        self.action_group = None
        self.fallback_toolbar_icon = False

    def activate_measurement_tool(self, checked=False):
        if self.map_tool is None:
            return
        if not checked and self.iface.mapCanvas().mapTool() is self.map_tool:
            self.action.setChecked(True)
            return
        self.map_tool.activate_tool()

    def _map_tool_activated(self):
        if self.action is not None:
            self.action.setChecked(True)

    def _map_tool_deactivated(self):
        if self.action is not None:
            self.action.setChecked(False)

    def unload(self):
        if self.action is not None:
            self.iface.removePluginMenu(PLUGIN_MENU, self.action)
            self._remove_action_from_measure_tools()

        if self.map_tool is not None:
            self.map_tool.shutdown()
            self.map_tool = None

        if self.action is not None:
            self.action.deleteLater()
            self.action = None

        if self.translator is not None:
            QCoreApplication.removeTranslator(self.translator)
            self.translator = None
