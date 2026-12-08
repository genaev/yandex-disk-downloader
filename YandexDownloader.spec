# -*- mode: python ; coding: utf-8 -*-
# Сборка:  pyinstaller --noconfirm YandexDownloader.spec
# По умолчанию — папка dist\YandexDownloader\ (быстрый запуск).
# set ONEFILE=1 перед сборкой — один файл dist\YandexDownloader.exe.
import os

ONEFILE = os.environ.get("ONEFILE") == "1"

a = Analysis(
    ["yandex_gui.py"],
    pathex=["."],
    binaries=[],
    datas=[("app.ico", ".")],
    hiddenimports=["YandexCLI", "truststore"],
    hookspath=[],
    runtime_hooks=[],
    excludes=["tkinter", "unittest", "pydoc", "test", "lib2to3", "sqlite3"],
    noarchive=False,
)
# Убираем из дистрибутива то, что приложению не нужно (~30 МБ).
_drop = {
    "opengl32sw.dll", "qdirect2d.dll", "qminimal.dll", "qoffscreen.dll",
    "qtuiotouchplugin.dll", "qnetworklistmanager.dll",
    "qtiff.dll", "qwebp.dll", "qjpeg.dll", "qgif.dll", "qicns.dll", "qtga.dll", "qwbmp.dll",
    "qopensslbackend.dll", "qcertonlybackend.dll", "qschannelbackend.dll",
}
a.binaries = [b for b in a.binaries if os.path.basename(b[0]).lower() not in _drop]
a.datas = [d for d in a.datas
           if not ("translations" in d[0].replace("\\", "/") and not d[0].endswith("_ru.qm"))]

pyz = PYZ(a.pure)

exe_kwargs = dict(
    name="YandexDownloader",
    debug=False,
    strip=False,
    upx=False,
    console=False,
    icon="app.ico",
    version="version_info.txt",
)

if ONEFILE:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], runtime_tmpdir=None, **exe_kwargs)
else:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, **exe_kwargs)
    coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="YandexDownloader")
