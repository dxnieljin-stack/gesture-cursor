# GestureCursor Desktop v14.0.0 — Windows app with auto-update

Left index cursor, right fist click/hold, two fists together = mic on /
separate = off + execute, pinch scroll, air keyboard, WELCOME BOSS
Windows Hello fingerprint unlock (+ gesture fallback), HUD command wheel (ON/OFF inside) as a transparent centre-screen
  holographic overlay (not a window).

**Honest status:** packaged on Linux. The Windows exe is built by GitHub
Actions (below) and has NOT been launch-tested on a Windows machine yet.
Updater logic is unit/mock-tested; first real update is the true test.

## One-time setup (exact steps)

1. On github.com, create a new **public** repo named `gesture-cursor`
   (public so the app can download releases without a login token).
   If you use a different name/owner, edit `update_config.json`
   (`github_owner` / `github_repo`) to match BEFORE pushing.
2. Unzip `gesture-cursor-desktop.zip`. In that folder, open a terminal:
   ```
   git init
   git add .
   git commit -m "GestureCursor v14.0.0"
   git branch -M main
   git remote add origin https://github.com/dxnieljin-stack/gesture-cursor.git
   git push -u origin main
   ```
   (Change the URL if your repo owner/name differ.)
3. Tag the first release — this triggers the Windows build:
   ```
   git tag v14.0.0
   git push origin v14.0.0
   ```
4. Wait ~5-10 min, then on GitHub open your repo → **Releases** →
   download `gesture-cursor-windows.zip`.
5. Unzip it anywhere (e.g. Desktop). Open the `GestureCursor` folder and
   double-click **GestureCursor.exe**. No Python install needed.
   - Windows SmartScreen may warn (unsigned app): **More info → Run anyway**.
   - Keep the whole folder together; `update_config.json` sits beside the exe.
   - Optional shortcut: right-click exe → Send to → Desktop.

## Auto-update (after first install: automatic)

Every launch, the app checks your repo's latest GitHub Release. If newer:
downloads `gesture-cursor-windows.zip`, verifies SHA-256 (from
`manifest.json`) and that the exe is inside, stages it, swaps files
(keeping your `update_config.json`, old exe saved to `backup_prev/`),
relaunches into the new version. No network / no release / bad download =
runs current version normally. It cannot brick itself on a failed check.
Skip once: run `GestureCursor.exe --no-update`.

## Publishing a future version (e.g. v14.1.0)

1. Edit code, bump `VERSION` in `version.py`, add a `CHANGELOG.md` entry.
2. `git add . && git commit -m "v14.1.0" && git push`
3. `git tag v14.1.0 && git push origin v14.1.0`
4. GitHub Actions builds the Windows exe and publishes the release.
   Every installed copy updates itself on next launch. Done.

## Build locally on Windows instead (optional)

Python 3.12 64-bit, in this folder:
```
pip install -r requirements.txt
pyinstaller GestureCursor.spec
```
Exe lands in `dist\GestureCursor\GestureCursor.exe`; copy
`update_config.json` beside it.

## Controls (v14)

- Left index: cursor - proportional to fingertip position in camera
  frame, One Euro smoothed. Right fist close: click/hold, open: release.
- Mic (easy gesture): "call me" phone sign (thumb + pinky out, middle
  fingers curled) hold 0.5s = mic ON, speak, close that hand into a
  fist = mic OFF + execute. Two fists together / separate also works.
- Pinch left thumb+index + move up/down: scroll.
- Peace sign (right hand) hold ~0.5s or `h`: HUD wheel opens and STAYS
  open — ON/OFF, KEYBOARD, SCROLL, MIC, SHOT, VOLUME, CLOSE. Point at a
  sector + right fist tap (or left pinch tap) to select (closes wheel);
  peace sign again or Esc closes without selecting.
- Holographic keyboard: HUD wheel or `k`. Full neon-blue keyboard
  layered on the bottom of the screen (not a window), click-through
  except keys. Hover key, tap (or mouse-click) to type; Esc/x closes.
- Startup: Windows Hello prompt (real fingerprint scanner / face / PIN
  as enrolled in Windows) unlocks; or hold left index on the on-screen
  print ~1.5s. `f` retries Hello, `u` skips. Windows never gives the app
  raw fingerprint data - it only reports Verified / not. If Hello is
  unavailable/not enrolled/declined, gesture unlock still works.
  Disable Hello: env `GESTURECURSOR_NO_HELLO=1` or `--no-hello`.
- Systems grid (top-right, sky-blue neon): tiles CURSOR / CLICK / MIC /
  KEYBOARD / ON/OFF / SCROLL / HELLO / WHEEL flash green when active,
  blue when resting. Tiles are clickable buttons (real mouse, hover
  glow): CURSOR/CLICK on/off, MIC start/stop, KEYBOARD, ON/OFF, SCROLL,
  HELLO retry/lock, WHEEL.
- App opens fully fullscreen (camera fills screen); `F11` toggles
  windowed. Boot screen is a Windows Hello-style fingerprint graphic
  ("Touch fingerprint sensor") - visual only, real verification is the
  OS Hello prompt; Windows never shares your fingerprint with the app.
- Keys: `F11` fullscreen, `h` wheel, `Esc` close wheel/keyboard,
  `k` keyboard, `o` ON/OFF, `f` retry Hello, `u` skip unlock, `q` quit.
- Full voice command list: see gesture_cursor.py / v14 README notes in code.

## Files

`app.py` launcher · `gesture_cursor.py` v14 app · `updater.py` auto-updater ·
`version.py` · `update_config.json` (fill in your repo) ·
`GestureCursor.spec` PyInstaller · `.github/workflows/build-release.yml` ·
`tests/test_updater.py` · `CHANGELOG.md`
