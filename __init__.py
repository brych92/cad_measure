"""QGIS plugin entry point for CAD Measure tool."""


def classFactory(iface):
    """Create the plugin instance for QGIS."""
    from .cad_measurement_tool import CadMeasurementPlugin

    return CadMeasurementPlugin(iface)
