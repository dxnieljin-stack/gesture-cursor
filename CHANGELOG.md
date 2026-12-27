# Changelog

## 14.0.2 — Dec 27, 2026
- Fix packaged exe crash: AttributeError: module 'mediapipe' has no
  attribute 'solutions'. mediapipe 0.10.35 removed legacy mp.solutions;
  mp-solutions-compat restores it via a startup import hook PyInstaller
  does not run, and nothing imported it so it was not collected.
  gesture_cursor.py now imports mp_solutions_compat explicitly before
  mediapipe; spec collect_all/hiddenimports mp_solutions_compat +
  flatbuffers; compat pinned ==0.3.0. Note: compat downloads hand models
  on first use (network needed first launch, cached after).

## 14.0.1 — Dec 27, 2026
- Fix packaged exe crash at launch: ModuleNotFoundError: pyautogui.
  app.py loads gesture_cursor.py via runpy, so PyInstaller never saw its
  imports; spec now collect_all/hiddenimports cv2, pyautogui (+ its deps
  pygetwindow/pymsgbox/pytweening/pyscreeze/pyrect/mouseinfo/Pillow),
  mediapipe, tkinter, speech_recognition, pyaudio, numpy.
  Pillow + numpy added explicitly to requirements.txt.

## 14.0.0 — Dec 27, 2026
- Desktop app packaging (PyInstaller one-folder Windows exe)
- Built-in auto-updater: checks GitHub Releases on launch, downloads,
  verifies SHA-256, swaps files, relaunches; fail-safe offline
- v14 features: pinch scroll, air keyboard, WELCOME BOSS fingerprint
  gesture-unlock, HUD command wheel (ON/OFF inside wheel)
- v13 preserved: left index cursor, right fist click/hold,
  two-fists-together mic on / separate off+execute, full voice commands
