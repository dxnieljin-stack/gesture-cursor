# PyInstaller one-folder Windows build. Run on Windows (or GitHub Actions):
#   pyinstaller GestureCursor.spec
# Output: dist/GestureCursor/GestureCursor.exe (+ _internal/)
from PyInstaller.utils.hooks import collect_data_files, collect_submodules

datas = [("gesture_cursor.py", "."), ("update_config.json", ".")]
datas += collect_data_files("mediapipe")
hidden = collect_submodules("mediapipe") + ["speech_recognition", "pyaudio"]

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=[],
    datas=datas,
    hiddenimports=hidden,
    hookspath=[],
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="GestureCursor",
    console=True,          # keep console: shows version/update/camera status
    disable_windowed_traceback=False,
)
coll = COLLECT(
    exe, a.binaries, a.datas,
    strip=False, upx=False,
    name="GestureCursor",
)
