from pathlib import Path
from pkgutil import iter_modules

from PyInstaller.utils.hooks import collect_submodules, copy_metadata, is_module_or_submodule
from PySide6 import __path__ as qt_package
from PySide6.QtCore import QLibraryInfo

local_packages = ("core", "connectors", "ui", "config")
package_imports = [module for package in local_packages if (Path(SPECPATH) / package).is_dir()
                   for module in collect_submodules(package)]
imageformats = Path(QLibraryInfo.path(QLibraryInfo.LibraryPath.PluginsPath)) / "imageformats"
image_plugins = [(str(imageformats / f"{plugin}.dll"), "PySide6/plugins/imageformats")
                 for plugin in ("qgif", "qwebp", "qjpeg", "qico", "qsvg")
                 if (imageformats / f"{plugin}.dll").is_file()]
spinbox_icons = [(str(Path(SPECPATH) / "ui" / f"spinbox-{direction}.svg"), "ui")
                 for direction in ("up", "down")]

analysis = Analysis(
    ["main.py"],
    datas=copy_metadata("keyring") + spinbox_icons + [("ui/norb.png", "ui")],
    binaries=image_plugins,
    hiddenimports=[
        "keyring.backends.Windows",
        "win32ctypes",
        "win32ctypes.core",
        "win32ctypes.core.ctypes",
        "win32ctypes.pywin32",
        "win32ctypes.pywin32.win32cred",
        "TikTokLive",
        "websockets",
        "httpx",
    ] + package_imports + collect_submodules("win32ctypes", filter=lambda name: not is_module_or_submodule(name, "win32ctypes.tests")),
    excludes=["tkinter"] + [f"PySide6.{mod.name}" for mod in iter_modules(qt_package) if mod.name.startswith((
        "QtWebEngine", "Qt3D", "QtMultimedia", "QtQuick", "QtQml", "QtPdf", "QtSql", "QtBluetooth",
        "QtCharts", "QtDataVisualization",
    ))],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas,
    name="NullChat",
    console=False,
)
