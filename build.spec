from pathlib import Path

from PyInstaller.utils.hooks import copy_metadata

connector_imports = [
    "connectors", "connectors.twitch", "connectors.youtube", "connectors.tiktok",
] if (Path(SPECPATH) / "connectors").is_dir() else []

analysis = Analysis(
    ["main.py"],
    datas=copy_metadata("keyring"),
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
    ] + connector_imports,
    excludes=[
        "PySide6.QtWebEngine",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DRender",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DExtras",
        "PySide6.QtMultimedia",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtQuick",
        "PySide6.QtQuickWidgets",
        "PySide6.QtQml",
        "PySide6.QtPdf",
        "PySide6.QtPdfWidgets",
        "PySide6.QtSql",
        "PySide6.QtBluetooth",
        "PySide6.QtCharts",
        "PySide6.QtDataVisualization",
        "tkinter",
    ],
)
pyz = PYZ(analysis.pure)
exe = EXE(
    pyz, analysis.scripts, analysis.binaries, analysis.datas,
    name="NullChat",
    console=False,
)
