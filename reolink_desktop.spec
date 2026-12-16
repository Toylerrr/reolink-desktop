# PyInstaller spec: `pyinstaller reolink_desktop.spec` builds dist/ReolinkDesktop/
from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

hidden = collect_submodules("reolink_aio") + collect_submodules("keyring.backends") + collect_submodules("av")
datas = copy_metadata("reolink_aio") + copy_metadata("keyring") + collect_data_files("imageio_ffmpeg")

a = Analysis(
    ["run_app.py"],
    pathex=["."],
    hiddenimports=hidden,
    datas=datas,
    excludes=["tkinter", "PySide6.QtWebEngineCore", "PySide6.QtWebEngineWidgets", "PySide6.Qt3DCore", "PySide6.QtQuick3D"],
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="ReolinkDesktop",
    console=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="ReolinkDesktop")
