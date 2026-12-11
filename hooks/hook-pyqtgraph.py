# Custom hook-pyqtgraph.py
# Overrides the default _pyinstaller_hooks_contrib hook, which calls
# collect_submodules() and crashes (exit 0xC0000005) in PyInstaller 6
# when a Qt-dependent package is collected in the isolated subprocess.

from PyInstaller.utils.hooks import collect_data_files

# Collect only data files (colormaps, icons, Qt .ui files, etc.) — safe.
datas = collect_data_files('pyqtgraph', excludes=['examples'])

# Manually list submodules that are imported at runtime but not traced
# statically by PyInstaller.
hiddenimports = [
    'pyqtgraph',
    'pyqtgraph.Qt',
    'pyqtgraph.Qt.QtCore',
    'pyqtgraph.Qt.QtGui',
    'pyqtgraph.Qt.QtWidgets',
    'pyqtgraph.Qt.internals',
    'pyqtgraph.graphicsItems',
    'pyqtgraph.graphicsItems.PlotItem',
    'pyqtgraph.graphicsItems.PlotCurveItem',
    'pyqtgraph.graphicsItems.PlotDataItem',
    'pyqtgraph.graphicsItems.AxisItem',
    'pyqtgraph.graphicsItems.ViewBox',
    'pyqtgraph.graphicsItems.ViewBox.ViewBox',
    'pyqtgraph.graphicsItems.ViewBox.ViewBoxMenu',
    'pyqtgraph.graphicsItems.GridItem',
    'pyqtgraph.graphicsItems.LegendItem',
    'pyqtgraph.graphicsItems.InfiniteLine',
    'pyqtgraph.graphicsItems.LinearRegionItem',
    'pyqtgraph.graphicsItems.ScatterPlotItem',
    'pyqtgraph.graphicsItems.TextItem',
    'pyqtgraph.graphicsItems.ArrowItem',
    'pyqtgraph.graphicsItems.GraphicsObject',
    'pyqtgraph.graphicsItems.GraphicsWidget',
    'pyqtgraph.graphicsItems.GraphicsLayout',
    'pyqtgraph.graphicsItems.ROI',
    'pyqtgraph.graphicsItems.ImageItem',
    'pyqtgraph.graphicsItems.PColorMeshItem',
    'pyqtgraph.graphicsItems.ButtonItem',
    'pyqtgraph.graphicsItems.GradientEditorItem',
    'pyqtgraph.graphicsItems.HistogramLUTItem',
    'pyqtgraph.graphicsItems.LabelItem',
    'pyqtgraph.graphicsItems.DateAxisItem',
    'pyqtgraph.graphicsItems.TargetItem',
    'pyqtgraph.widgets',
    'pyqtgraph.widgets.PlotWidget',
    'pyqtgraph.widgets.GraphicsView',
    'pyqtgraph.widgets.GraphicsLayoutWidget',
    'pyqtgraph.widgets.ColorButton',
    'pyqtgraph.widgets.ComboBox',
    'pyqtgraph.widgets.SpinBox',
    'pyqtgraph.exporters',
    'pyqtgraph.exporters.ImageExporter',
    'pyqtgraph.exporters.SVGExporter',
    'pyqtgraph.exporters.CSVExporter',
    'pyqtgraph.colormap',
    'pyqtgraph.functions',
    'pyqtgraph.functions_qimage',
    'pyqtgraph.parametertree',
    'pyqtgraph.dockarea',
    'pyqtgraph.console',
]
