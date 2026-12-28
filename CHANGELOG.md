# Changelog

## 14.3.0 — Dec 28, 2026
- REMOVED HELLO start entirely: no fingerprint, no calibration, no boot
  screen. App opens straight to the top-right panel + overlay. HELLO
  tile replaced by SHOT (screenshot).
- ANTI-LAG: threaded latest-frame capture (never blocks, never processes
  stale frames); camera MJPG 960x540 instead of 1280x720 uncompressed
  (USB saturation was dropping many webcams to 30fps); hand tracking on
  a 640px-wide copy; deleted the fullscreen camera resize that ran every
  frame even though the camera is never shown; panel redraw throttled to
  ~12fps (instant on state change) instead of camera rate; overlay skips
  its Tk pump while hidden; cursor moves via direct SetCursorPos.
- Smoothing retuned for less lag: One Euro min_cutoff 1.2->2.4Hz,
  beta 3->7, d_cutoff 1->2Hz, plus 6ms velocity lead.

## 14.2.1 — Dec 28, 2026
- FIX: clicking KEYBOARD or WHEEL flipped the tile to OPEN but the
  holographic overlay never popped up. Root causes: Win32 exstyle
  (WS_EX_LAYERED/TRANSPARENT) was applied while the overlay window was
  still withdrawn, before Tk mapped it and set its colour-key, leaving
  it mapped-but-invisible; changing exstyle also dropped the layered
  colour-key attributes, and ctypes calls had no 64-bit prototypes
  (HWND/LONG_PTR truncation). Overlay also stayed hidden if clicked on
  the boot screen before unlock/calibration finished.
- Now: overlay draws, deiconifies/lifts, re-asserts geometry/topmost/
  colour-key after mapping, then applies exstyle with
  SetLayeredWindowAttributes + FRAMECHANGED|SHOWWINDOW; visibility
  desync self-heals every frame; KEYBOARD/WHEEL/`k`/`h` work on the
  boot screen too. Clicking KEYBOARD pops the neon keyboard up at the
  bottom, WHEEL pops the HUD up centre-screen, stuck until turned off.
## 14.2.0 — Dec 28, 2026
- HUD + keyboard are now a transparent holographic overlay layered on
  the screen itself, NOT separate windows: one fullscreen colour-key
  transparent layer, always on top until turned off, click-through to
  the app underneath except over keys / HUD sectors (Win32
  WS_EX_TRANSPARENT toggled by cursor position, WS_EX_NOACTIVATE so
  focus stays on your app).
- HUD wheel dead centre of the screen with neon corner brackets.
- Full keyboard at the bottom like the reference layout, neon blue:
  esc/F1-F12 row, numbers + delete, tab/QWERTY, caps/enter, shift row,
  ctrl/fn/win/alt/space/arrows (up/down stacked), corner brackets.
  Shift (one-shot) + caps + sticky ctrl/alt/win work; hover + fist/
  pinch tap types, real mouse click works too. x key / Esc / tile
  closes it.
- HUD and keyboard are mutually exclusive overlay modes (opening one
  closes the other) so they never overlap.
- v14.1.0 kept: collapsible top-right panel stuck on screen, minimize,
  camera only at unlock + 3s calibration, clean non-overlapping UI.

## 14.1.0 — Dec 28, 2026
- Clean UI, overlap bugs fixed (D's screenshot): neon text was drawn in
  4 thick passes so letters ghosted/doubled; now one soft halo + core.
  Boot status no longer repeats the "Touch fingerprint sensor" heading.
  Grid labels auto-fit tile width and clear the status dot (KEYBOARD /
  ON/OFF no longer collide); panel tiles fit exactly inside the panel.
- Camera hidden during normal use: fingerprint unlock -> quick 3-second
  hand calibration (countdown ring) -> camera view disappears. Gestures
  keep running; you just don't see yourself.
- Top-right systems panel stays stuck on screen (always-on-top),
  collapsible to a thin bar ([-] / [+] header button or `c` key).
- Minimize: [_] header button or `m` key minimizes the panel so the
  laptop is fully usable; gestures keep running, restore from taskbar.
- Air keyboard opens in its own always-on-top window in front of all
  other windows (bottom of screen); HUD wheel likewise centred on top.
- Re-locking via HELLO tile returns to the fullscreen fingerprint boot.

## 14.0.6 — Dec 27, 2026
- Systems grid more futuristic: sky-blue neon glow layered around every
  tile and panel (halo borders tightening to a bright core) and neon
  glow lettering on labels/state words. Green flash = active, blue =
  resting, preserved.
- Fully fullscreen: app opens filling the whole screen, camera view
  centre-cropped/scaled to fill (no distortion), grid/HUD/keyboard
  layout scales with display size, cursor mapping still proportional
  full-screen. F11 toggles windowed/fullscreen; Esc still only closes
  wheel/keyboard, q quits.
- Grid tiles are clickable buttons (real mouse click, hover glow):
  CURSOR on/off, CLICK on/off, MIC start/stop, KEYBOARD open/close,
  ON/OFF, SCROLL setting, HELLO retry (locked) / lock again (unlocked),
  WHEEL open/close.
- Easier mic gesture: "call me" phone sign (thumb + pinky out, middle
  fingers curled) hold 0.5s = mic ON, close that hand into a fist =
  mic OFF + execute. Chosen over open palm (resting open hand would
  false-trigger) and thumb-to-ear (needs face tracking); pure landmark
  ratios, 60s safety stop, must release sign before re-triggering.
  Two-fists-together still works as backup.
- Boot fingerprint redrawn Windows Hello / Lenovo-style: realistic
  ridge whorl with breaks, neon sensor frame, scanning sweep,
  "Touch fingerprint sensor". Graphic is visual only - Windows never
  gives the app your actual fingerprint image/data; real verification
  is the OS Hello prompt on the laptop sensor.

## 14.0.5 — Dec 27, 2026
- Visual overhaul: all status writing removed (top-left mic/click lines,
  bottom help line, top-right CONTROL OFF). Replaced with a futuristic
  systems grid panel top-right: 2x4 tiles CURSOR, CLICK, MIC, KEYBOARD,
  ON/OFF, SCROLL, HELLO, WHEEL. Tile flashes/glows GREEN when that
  system is active (cursor live, click down, mic recording/working,
  keyboard open, control ON, pinch-scrolling, unlocked, wheel open),
  steady BLUE when resting. Minimal label + state word inside each tile
  only (ON/OFF tile shows ON/OFF, KEYBOARD/WHEEL OPEN/SHUT, SCROLL
  shows its ON/OFF setting, HELLO OPEN/LOCKED). Grid also shows on the
  boot screen. HUD wheel stays open, proportional One Euro cursor and
  Windows Hello preserved from 14.0.3/14.0.4.

## 14.0.4 — Dec 27, 2026
- HUD wheel stays open: peace sign (hold ~0.5s) opens it and it no
  longer auto-closes / re-toggles while peace is held (edge-triggered:
  release peace before it can toggle again). Closes only on selecting a
  sector (right fist tap / left pinch tap), peace sign again, Esc, `h`,
  or CLOSE sector. Wheel shows select/close hints; hover uses the same
  proportional fingertip map as the cursor. Mic gesture suppressed
  while wheel/keyboard open so selecting can't trigger voice.
- Cursor proportional + smoother: index fingertip position in the
  camera frame maps proportionally to screen position (margins trimmed
  to 6% X / 5% Y so corners stay reachable), One Euro filter smoothing
  (min cutoff 1.2 Hz, beta 3.0) - hard smoothing at rest, near-raw when
  moving fast. Hand re-entry after >0.3s snaps to the finger instead
  of dragging across the screen; moves under 1px are not sent.

## 14.0.3 — Dec 27, 2026
- Real Windows Hello unlock at startup: OS prompt (fingerprint / face /
  PIN as enrolled) via UserConsentVerifier, attached to the app window
  with IUserConsentVerifierInterop::RequestVerificationForWindowAsync
  (ctypes/COM), winrt-Windows.Security.Credentials.UI for availability
  check + fallback prompt. Windows never exposes raw fingerprint data;
  app only learns Verified / not. Runs in background thread; gesture-hold
  unlock always remains as fallback (unavailable / not enrolled /
  declined / error), `f` retries Hello, `u` skips. Disable Hello with
  env GESTURECURSOR_NO_HELLO=1 or --no-hello. Spec collects winrt;
  workflow smoke-tests the import (no prompt on CI runner).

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
