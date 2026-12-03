# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (c) 2026 Stepan Brych
"""CAD-style measurement in the QGIS measurement dropdown and OSPT."""

import math
import os

from qgis.core import (
    Qgis,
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
from qgis.PyQt.QtCore import (
    QCoreApplication, QEvent, QLocale, QObject, Qt, QTranslator,
)
from qgis.PyQt.QtGui import QColor, QCursor, QIcon, QKeySequence, QPalette
from qgis.PyQt.QtWidgets import QLabel, QToolButton
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand, QgsSnapIndicator

try:
    from qgis.PyQt.QtGui import QAction, QShortcut
except ImportError:
    from qgis.PyQt.QtWidgets import QAction, QShortcut

from .OSPT_integration import uaSPT


MEASURE_SHORTCUT = QKeySequence("Ctrl+Shift+M")
DEFAULT_MEASURE_SETTING = "cad_measure/default_measure_action"
SHORTCUT_MEASURE_SETTING = "cad_measure/shortcut_measure_action"
DISPLAY_ZERO_THRESHOLD = 0.001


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

    try:
        geometry = _polygon_geometry(points)
        area = geometry.area()
        if math.isfinite(area):
            return abs(area)
    except Exception:
        # An invalid live sketch must never break the interactive map tool.
        pass

    ring = [QgsPointXY(point) for point in points]
    if ring[0] != ring[-1]:
        ring.append(QgsPointXY(ring[0]))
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


def measurement_values(
    fixed_points,
    cursor_point,
    unit_to_meters=1.0,
    fixed_length=None,
):
    """Calculate live Cartesian values for fixed vertices plus the cursor."""
    if not fixed_points or cursor_point is None:
        return None

    live_segment = segment_length(fixed_points[-1], cursor_point)
    units_known = (
        unit_to_meters is not None
        and math.isfinite(unit_to_meters)
        and unit_to_meters > 0
    )
    factor = unit_to_meters if units_known else 1.0
    if fixed_length is None:
        fixed_length = sum(
            segment_length(first, second)
            for first, second in zip(fixed_points, fixed_points[1:])
        ) * factor
    values = {
        "total_m": fixed_length + live_segment * factor,
        "segment_m": live_segment * factor,
        "angle_deg": None,
        "area_m2": 0.0,
        "units_known": units_known,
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
    distance_area=None,
    fixed_length_m=None,
):
    """Measure geographic coordinates geodesically and return metric values."""
    if not fixed_points or cursor_point is None:
        return None

    if distance_area is None:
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
    if fixed_length_m is None:
        fixed_length_m = sum(
            length_m(first, second)
            for first, second in zip(fixed_points, fixed_points[1:])
        )
    values = {
        "total_m": live_segment + fixed_length_m,
        "segment_m": live_segment,
        "angle_deg": None,
        "area_m2": 0.0,
        "units_known": True,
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
    return QLocale().toString(value, "f", decimals)


def _is_display_zero(value):
    return math.isfinite(value) and abs(value) < DISPLAY_ZERO_THRESHOLD


def _distance_unit_to_meters(crs):
    if not crs.isValid() or crs.mapUnits() == QgsUnitTypes.DistanceUnknownUnit:
        return None
    try:
        factor = QgsUnitTypes.fromUnitToUnitFactor(
            crs.mapUnits(),
            QgsUnitTypes.DistanceMeters,
        )
        if math.isfinite(factor) and factor > 0:
            return factor
    except Exception:
        pass
    return None


def _settings_value(settings, keys, default, value_type=None):
    for key in keys:
        if settings.contains(key):
            if value_type is None:
                return settings.value(key, default)
            return settings.value(key, default, type=value_type)
    return default


def _language_code():
    active_translation = getattr(QgsApplication.instance(), "translation", None)
    locale = active_translation() if active_translation is not None else ""
    locale = locale or QgsApplication.locale()
    return str(locale).replace("-", "_").split("_", 1)[0].lower()


def _arbitrary_unit_label(square=False):
    source = "a.u.²" if square else "a.u."
    translated = _tool_tr(source)
    if translated != source:
        return translated
    if _language_code() == "uk":
        return "ум. од.²" if square else "ум. од."
    return source


def _measurement_format_options(project):
    settings = QgsSettings()
    decimals = _settings_value(
        settings,
        (
            "measure/decimal-places",
            "qgis/measure/decimalplaces",
            "/qgis/measure/decimalplaces",
        ),
        3,
        int,
    )
    keep_base_unit = _settings_value(
        settings,
        (
            "measure/keep-base-unit",
            "qgis/measure/keepbaseunit",
            "/qgis/measure/keepbaseunit",
        ),
        Qgis.QGIS_VERSION_INT >= 40000,
        bool,
    )

    distance_unit = project.distanceUnits()
    if distance_unit == QgsUnitTypes.DistanceUnknownUnit:
        distance_unit = project.crs().mapUnits()

    area_unit = project.areaUnits()
    if area_unit == QgsUnitTypes.AreaUnknownUnit:
        try:
            area_unit = QgsUnitTypes.distanceToAreaUnit(project.crs().mapUnits())
        except Exception:
            area_unit = QgsUnitTypes.AreaUnknownUnit

    angle_unit_text = _settings_value(
        settings,
        ("qgis/measure/angleunits", "/qgis/measure/angleunits"),
        QgsUnitTypes.encodeUnit(QgsUnitTypes.AngleDegrees),
        str,
    )
    angle_unit, angle_ok = QgsUnitTypes.decodeAngleUnit(angle_unit_text)
    if not angle_ok:
        angle_unit = QgsUnitTypes.AngleDegrees

    return {
        "decimals": max(0, int(decimals)),
        "keep_base_unit": bool(keep_base_unit),
        "distance_unit": distance_unit,
        "area_unit": area_unit,
        "angle_unit": angle_unit,
    }


def _format_distance(value_m, options, units_known=True):
    decimals = options["decimals"]
    unit = options["distance_unit"]
    if not units_known or unit == QgsUnitTypes.DistanceUnknownUnit:
        if _is_display_zero(value_m):
            return "—"
        return f"{_format_number(value_m, decimals)} {_arbitrary_unit_label()}"
    try:
        factor = QgsUnitTypes.fromUnitToUnitFactor(
            QgsUnitTypes.DistanceMeters,
            unit,
        )
        value = value_m * factor
        keep_base_unit = options["keep_base_unit"]
        if unit in (
            QgsUnitTypes.DistanceMeters,
            QgsUnitTypes.DistanceCentimeters,
            QgsUnitTypes.DistanceMillimeters,
        ):
            if value == 0:
                return "—"
            if abs(value_m) > 10_000:
                value = value_m / 1000
                unit = QgsUnitTypes.DistanceKilometers
            elif unit == QgsUnitTypes.DistanceMeters and abs(value) < 0.5:
                value *= 100
                unit = QgsUnitTypes.DistanceCentimeters
            if unit == QgsUnitTypes.DistanceCentimeters and abs(value) < 0.5:
                value *= 10
                unit = QgsUnitTypes.DistanceMillimeters
            keep_base_unit = True
        elif _is_display_zero(value):
            return "—"
        if (
            unit == QgsUnitTypes.DistanceDegrees
            and 0 < abs(value) < 1
        ):
            decimals = max(
                decimals,
                int(round(math.log10(1.0 / abs(value)))) + 1,
            )
        return QgsDistanceArea.formatDistance(
            value,
            decimals,
            unit,
            keep_base_unit,
        )
    except Exception:
        if _is_display_zero(value_m):
            return "—"
        return f"{_format_number(value_m, decimals)} {_arbitrary_unit_label()}"


def _format_area(value_m2, options, units_known=True):
    decimals = options["decimals"]
    unit = options["area_unit"]
    if not units_known or unit == QgsUnitTypes.AreaUnknownUnit:
        if _is_display_zero(value_m2):
            return "—"
        return f"{_format_number(value_m2, decimals)} {_arbitrary_unit_label(True)}"
    try:
        if abs(value_m2) > 100_000 and unit in (
            QgsUnitTypes.AreaSquareMeters,
            QgsUnitTypes.AreaSquareCentimeters,
            QgsUnitTypes.AreaSquareMillimeters,
            QgsUnitTypes.AreaHectares,
        ):
            unit = QgsUnitTypes.AreaSquareKilometers
        factor = QgsUnitTypes.fromUnitToUnitFactor(
            QgsUnitTypes.AreaSquareMeters,
            unit,
        )
        value = value_m2 * factor
        if unit in (
            QgsUnitTypes.AreaSquareMeters,
            QgsUnitTypes.AreaSquareCentimeters,
            QgsUnitTypes.AreaSquareMillimeters,
        ):
            if value == 0:
                return "—"
            if unit == QgsUnitTypes.AreaSquareMeters and abs(value) < 0.01:
                value *= 10000
                unit = QgsUnitTypes.AreaSquareCentimeters
            if unit == QgsUnitTypes.AreaSquareCentimeters and abs(value) < 0.01:
                value *= 100
                unit = QgsUnitTypes.AreaSquareMillimeters
        elif _is_display_zero(value):
            return "—"
        return QgsDistanceArea.formatArea(
            value,
            decimals,
            unit,
            True,
        )
    except Exception:
        if _is_display_zero(value_m2):
            return "—"
        return f"{_format_number(value_m2, decimals)} {_arbitrary_unit_label(True)}"


def _format_angle(value_degrees, options):
    if value_degrees is None or not math.isfinite(value_degrees):
        return "—"
    unit = options["angle_unit"]
    try:
        factor = QgsUnitTypes.fromUnitToUnitFactor(
            QgsUnitTypes.AngleDegrees,
            unit,
        )
        value = value_degrees * factor
        if _is_display_zero(value):
            return "—"
        return QgsUnitTypes.formatAngle(
            value,
            options["decimals"],
            unit,
        )
    except Exception:
        if _is_display_zero(value_degrees):
            return "—"
        return f"{_format_number(value_degrees, options['decimals'])}°"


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
        self._fixed_length = 0.0
        self._measurement_context_key = None
        self._measurement_crs = None
        self._unit_to_meters_factor = None
        self._distance_area = None
        self._format_options = None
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
        self._prepare_measurement_context()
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
        self._fixed_length = 0.0
        if self._line_band is not None:
            self._line_band.reset(QgsWkbTypes.LineGeometry)
        if self._area_band is not None:
            self._area_band.reset(QgsWkbTypes.PolygonGeometry)
        if self._tooltip is not None:
            self._tooltip.hide()
        if self._snap_indicator is not None:
            self._snap_indicator.setMatch(QgsPointLocator.Match())

    def _current_measurement_context_key(self):
        project = QgsProject.instance()
        crs = project.crs()
        return (
            crs.srsid(),
            crs.authid(),
            crs.mapUnits(),
            str(project.ellipsoid()),
            project.distanceUnits(),
            project.areaUnits(),
        )

    def _prepare_measurement_context(self):
        project = QgsProject.instance()
        crs = project.crs()
        self._measurement_context_key = self._current_measurement_context_key()
        self._measurement_crs = crs
        self._unit_to_meters_factor = _distance_unit_to_meters(crs)
        self._format_options = _measurement_format_options(project)
        self._distance_area = None
        if crs.isGeographic():
            distance_area = QgsDistanceArea()
            distance_area.setSourceCrs(crs, project.transformContext())
            ellipsoid = project.ellipsoid()
            if ellipsoid and str(ellipsoid).upper() != "NONE":
                distance_area.setEllipsoid(ellipsoid)
            elif crs.ellipsoidAcronym():
                distance_area.setEllipsoid(crs.ellipsoidAcronym())
            self._distance_area = distance_area

    def _ensure_measurement_context(self):
        if self._measurement_context_key != self._current_measurement_context_key():
            self.reset()
            self._prepare_measurement_context()

    def _fixed_segment_length(self, first, second):
        if self._measurement_crs.isGeographic():
            measured = self._distance_area.measureLine(first, second)
            return self._distance_area.convertLengthMeasurement(
                measured,
                QgsUnitTypes.DistanceMeters,
            )
        factor = self._unit_to_meters_factor
        if factor is None:
            factor = 1.0
        return segment_length(first, second) * factor

    def _measurement_values(self):
        self._ensure_measurement_context()
        project = QgsProject.instance()
        if self._measurement_crs.isGeographic():
            return geographic_measurement_values(
                self._fixed_points,
                self._cursor_point,
                self._measurement_crs,
                project.transformContext(),
                project.ellipsoid(),
                self._distance_area,
                self._fixed_length,
            )
        return measurement_values(
            self._fixed_points,
            self._cursor_point,
            self._unit_to_meters_factor,
            self._fixed_length,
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
                _format_distance(
                    values["segment_m"],
                    self._format_options,
                    values["units_known"],
                ),
            )
        else:
            rows = "".join(
                (
                    row(
                        _tool_tr("Total length"),
                        _format_distance(
                            values["total_m"],
                            self._format_options,
                            values["units_known"],
                        ),
                    ),
                    row(
                        _tool_tr("Last segment"),
                        _format_distance(
                            values["segment_m"],
                            self._format_options,
                            values["units_known"],
                        ),
                    ),
                    row(
                        _tool_tr("Angle"),
                        _format_angle(values["angle_deg"], self._format_options),
                    ),
                    row(
                        _tool_tr("Area"),
                        _format_area(
                            values["area_m2"],
                            self._format_options,
                            values["units_known"],
                        ),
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
        if values is None:
            return
        self._tooltip.setText(self._tooltip_html(values))
        if mouse_position is not None:
            self._move_tooltip(mouse_position)
        else:
            self._tooltip.adjustSize()
        self._tooltip.show()
        self._tooltip.raise_()

    def canvasMoveEvent(self, event):
        self._ensure_measurement_context()
        # Relaxed hover snapping avoids synchronously building snapping indexes.
        snapped_point = self._snapped_point(event, relaxed=True)
        if not self._fixed_points:
            return
        self._cursor_point = snapped_point
        self._update_preview(event.pos())

    def canvasReleaseEvent(self, event):
        self._ensure_measurement_context()
        if event.button() == Qt.MouseButton.RightButton:
            self.reset()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return

        point = self._snapped_point(event)
        if self._fixed_points:
            self._fixed_length += self._fixed_segment_length(
                self._fixed_points[-1],
                point,
            )
        self._fixed_points.append(point)
        self._cursor_point = QgsPointXY(point)
        self._update_preview(event.pos())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Backspace, Qt.Key.Key_Delete):
            if self._fixed_points:
                if len(self._fixed_points) >= 2:
                    self._fixed_length = max(
                        0.0,
                        self._fixed_length
                        - self._fixed_segment_length(
                            self._fixed_points[-2],
                            self._fixed_points[-1],
                        ),
                    )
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


class CadMeasurementPlugin(QObject):
    """QGIS plugin controller and Attributes toolbar integration."""

    def __init__(self, iface):
        super().__init__(iface.mainWindow())
        self.iface = iface
        self.plugin_dir = os.path.dirname(__file__)
        self.translator = None
        self.action = None
        self.ospt_action = None
        self.ospt = None
        self.map_tool = None
        self.measure_button = None
        self.native_default = None
        self.native_measure = None
        self.shortcut_action = None
        self.fallback_shortcut = None

    def tr(self, message):
        return QCoreApplication.translate("CadMeasurementPlugin", message)

    def _load_translator(self):
        language = _language_code()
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
            self,
        )
        self.action.setObjectName("cadMeasureProjectCrsAction")
        self.action.setToolTip(
            self.tr(
                "Measure distance, angle and area in the project coordinate "
                "reference system"
            )
        )
        self.action.setCheckable(True)
        self.action.triggered.connect(self._activate_from_measure_button)
        self.ospt_action = QAction(self.action.icon(), "CAD Measure", self)
        self.ospt_action.setToolTip(self.action.toolTip())
        self.ospt_action.setCheckable(True)
        self.ospt_action.triggered.connect(self.activate_measurement_tool)
        self.map_tool.activated.connect(self._map_tool_activated)
        self.map_tool.deactivated.connect(self._map_tool_deactivated)

        self._integrate_measure_button()
        self.ospt = uaSPT(
            iface=self.iface,
            plugin_id="cad_measure",
            plugin_menu_name=self.ospt_action.text(),
            plugin_menu_icon=self.ospt_action.icon(),
        )
        self.ospt.add_action("measure", self.ospt_action, toolbar=True)

    def _integrate_measure_button(self):
        toolbar = self.iface.attributesToolBar()
        self.native_measure = self.iface.actionMeasure()
        if toolbar is None or self.native_measure is None:
            return

        for button in toolbar.findChildren(QToolButton):
            actions = button.actions()
            if self.native_measure in actions:
                self.measure_button = button
                break
        if self.measure_button is None:
            return

        self.native_default = button.defaultAction() or self.native_measure
        button.insertAction(actions[0], self.action)
        settings = QgsSettings()
        saved_default = settings.value(DEFAULT_MEASURE_SETTING, self.action.objectName(), type=str)
        default_action = next(
            (action for action in actions if action.objectName() == saved_default),
            self.action,
        )
        button.setDefaultAction(default_action)
        button.triggered.connect(self._remember_button_action)
        saved_shortcut = settings.value(SHORTCUT_MEASURE_SETTING, "", type=str)
        self.shortcut_action = (
            self.native_measure if saved_shortcut == self.native_measure.objectName()
            else self.action
        )

        # Reuse the native key binding when present so there is only one Qt shortcut.
        self.fallback_shortcut = QShortcut(MEASURE_SHORTCUT, self.iface.mainWindow())
        self.fallback_shortcut.activated.connect(self._activate_shortcut)
        self.native_measure.installEventFilter(self)
        self.native_measure.triggered.connect(self._remember_native_measure)
        self.native_measure.changed.connect(self._update_fallback_shortcut)
        self._update_fallback_shortcut()

    def _remember_button_action(self, action):
        self.measure_button.setDefaultAction(action)
        if action is not self.action:
            self.native_default = action
        QgsSettings().setValue(DEFAULT_MEASURE_SETTING, action.objectName())

    def _remember_native_measure(self):
        self._remember_shortcut_action(self.native_measure)

    def _activate_from_measure_button(self):
        self._remember_shortcut_action(self.action)
        self.activate_measurement_tool()

    def _remember_shortcut_action(self, action):
        self.shortcut_action = action
        QgsSettings().setValue(SHORTCUT_MEASURE_SETTING, action.objectName())

    def _update_fallback_shortcut(self):
        self.fallback_shortcut.setEnabled(MEASURE_SHORTCUT not in self.native_measure.shortcuts())

    def eventFilter(self, watched, event):
        if (watched is self.native_measure and event.type() == QEvent.Type.Shortcut
                and event.key() == MEASURE_SHORTCUT and not event.isAmbiguous()):
            self._activate_shortcut()
            return True
        return super().eventFilter(watched, event)

    def _activate_shortcut(self):
        self.shortcut_action.trigger()

    def _restore_measure_button(self):
        if self.measure_button is None:
            return
        self.native_measure.removeEventFilter(self)
        self.native_measure.triggered.disconnect(self._remember_native_measure)
        self.native_measure.changed.disconnect(self._update_fallback_shortcut)
        self.fallback_shortcut.setEnabled(False)
        self.fallback_shortcut.deleteLater()
        self.fallback_shortcut = None
        self.measure_button.triggered.disconnect(self._remember_button_action)
        self.measure_button.setDefaultAction(self.native_default)
        self.measure_button.removeAction(self.action)
        self.measure_button = None

    def activate_measurement_tool(self):
        if self.map_tool is None:
            return
        if self.iface.mapCanvas().mapTool() is self.map_tool:
            self._map_tool_activated()
            return
        self.map_tool.activate_tool()

    def _map_tool_activated(self):
        if self.action is not None:
            self.action.setChecked(True)
        if self.ospt_action is not None:
            self.ospt_action.setChecked(True)

    def _map_tool_deactivated(self):
        if self.action is not None:
            self.action.setChecked(False)
        if self.ospt_action is not None:
            self.ospt_action.setChecked(False)

    def unload(self):
        self._restore_measure_button()
        if self.ospt is not None:
            self.ospt.unload()
            self.ospt = None

        if self.map_tool is not None:
            self.map_tool.shutdown()
            self.map_tool = None

        if self.action is not None:
            self.action.deleteLater()
            self.action = None
        if self.ospt_action is not None:
            self.ospt_action.deleteLater()
            self.ospt_action = None

        if self.translator is not None:
            QCoreApplication.removeTranslator(self.translator)
            self.translator = None
        self.deleteLater()
