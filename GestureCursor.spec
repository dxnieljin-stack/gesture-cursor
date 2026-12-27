# PyInstaller one-folder Windows build. Run on Windows (or GitHub Actions):
#   pyinstaller GestureCursor.spec
# Output: dist/GestureCursor/GestureCursor.exe (+ _internal/)
#
# NOTE: app.py loads gesture_cursor.py via runpy.run_path, so PyInstaller's
# static analysis of app.py alone does NOT see gesture_cursor.py's imports
# (cv2, pyautogui, mediapipe, tkinter, speech_recognition...). Every runtime
# dependency must therefore be collected explicitly below, or the packaged
# exe crashes at launch with ModuleNotFoundError (v14.0.0: pyautogui).
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

datas = [("gesture_cursor.py", "."), ("update_config.json", ".")]
binaries = []
hidden = []

# Packages imported by gesture_cursor.py (top-level and lazy voice import),
# plus pyautogui's own runtime dependencies.
for pkg in (
    "mediapipe",
    "mp_solutions_compat",
    "flatbuffers",
    "cv2",
    "pyautogui",
    "speech_recognition",
    "pyaudio",
    "PIL",
    "numpy",
    "winrt",
    "winrt.windows.security.credentials.ui",
):
    try:
        pkg_datas, pkg_binaries, pkg_hidden = collect_all(pkg)
    except Exception:
        if not pkg.startswith("winrt"):
            raise
        pkg_datas = pkg_binaries = pkg_hidden = []
    datas += pkg_datas
    binaries += pkg_binaries
    hidden += pkg_hidden

datas += collect_data_files("mediapipe")
hidden += collect_submodules("mediapipe")
hidden += collect_submodules("mp_solutions_compat")
hidden += [
    # gesture_cursor.py direct imports
    "cv2",
    "pyautogui",
    "mediapipe",
    "mp_solutions_compat",
    "flatbuffers",
    "tkinter",
    "speech_recognition",
    "pyaudio",
    # pyautogui runtime dependencies (imported dynamically by pyautogui)
    "pygetwindow",
    "pymsgbox",
    "pytweening",
    "pyscreeze",
    "pyrect",
    "mouseinfo",
    "PIL",
    "PIL.Image",
    "numpy",
    # Windows Hello (lazy import in _hello_thread; runpy hides it too)
    "winrt",
    "winrt.windows",
    "winrt.windows.security",
    "winrt.windows.security.credentials",
    "winrt.windows.security.credentials.ui",
    "winrt.runtime",
]
hidden = sorted(set(hidden))

a = Analysis(
    ["app.py"],
    pathex=[],
    binaries=binaries,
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
