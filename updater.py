"""Fail-safe auto-updater for GestureCursor (one-folder Windows build).

On launch: check GitHub Releases latest for owner/repo in update_config.json.
If a newer version exists, download gesture-cursor-windows.zip, verify it
(SHA-256 from manifest.json release asset if present, zip integrity, exe
present), stage it, write a swap script that copies staged files over the
install folder (preserving update_config.json), relaunches, and exits so the
swap can happen. ANY failure (no network, no release, bad zip, timeout)
returns False and the app runs normally. Never bricks the install: the swap
only runs after a verified download, and keeps a backup folder.
"""
import hashlib, json, os, shutil, subprocess, sys, tempfile, urllib.request, zipfile

from version import VERSION, APP_NAME

ASSET_NAME = "gesture-cursor-windows.zip"
MANIFEST_NAME = "manifest.json"


def parse_version(v):
    v = str(v).strip().lstrip("vV").split("-")[0]
    parts = []
    for p in v.split("."):
        digits = "".join(c for c in p if c.isdigit())
        parts.append(int(digits) if digits else 0)
    while len(parts) < 3:
        parts.append(0)
    return tuple(parts[:3])


def is_newer(remote, local=VERSION):
    return parse_version(remote) > parse_version(local)


def install_dir():
    if getattr(sys, "frozen", False):
        return os.path.dirname(sys.executable)
    return os.path.dirname(os.path.abspath(__file__))


def load_config(base=None):
    path = os.path.join(base or install_dir(), "update_config.json")
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _get_json(url, timeout):
    req = urllib.request.Request(url, headers={"User-Agent": APP_NAME,
                                                "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def fetch_latest(owner, repo, timeout=5):
    """Return dict(version, zip_url, manifest_url) or None."""
    data = _get_json(f"https://api.github.com/repos/{owner}/{repo}/releases/latest", timeout)
    tag = data.get("tag_name", "")
    zip_url = manifest_url = None
    for a in data.get("assets", []):
        if a.get("name") == ASSET_NAME:
            zip_url = a.get("browser_download_url")
        if a.get("name") == MANIFEST_NAME:
            manifest_url = a.get("browser_download_url")
    if not tag or not zip_url:
        return None
    return {"version": tag.lstrip("vV"), "zip_url": zip_url, "manifest_url": manifest_url}


def download(url, dest, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": APP_NAME})
    with urllib.request.urlopen(req, timeout=timeout) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f)


def sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_zip(path, expected_sha=None):
    if expected_sha and sha256_file(path).lower() != expected_sha.lower():
        return False
    try:
        with zipfile.ZipFile(path) as z:
            if z.testzip() is not None:
                return False
            names = [n.replace("\\", "/") for n in z.namelist()]
    except Exception:
        return False
    return any(n.endswith(f"{APP_NAME}.exe") for n in names)


def stage_zip(path, staging):
    with zipfile.ZipFile(path) as z:
        for m in z.infolist():
            # zip-slip guard
            target = os.path.normpath(os.path.join(staging, m.filename))
            if not target.startswith(os.path.normpath(staging)):
                raise ValueError("unsafe path in zip")
        z.extractall(staging)
    # zip may wrap files in GestureCursor/ folder; flatten to that folder
    inner = os.path.join(staging, APP_NAME)
    if os.path.isdir(inner):
        return inner
    return staging


def write_swap_script(staged, target, exe_name=f"{APP_NAME}.exe"):
    """Windows .bat: wait for app exit, backup, copy over (keep config), relaunch."""
    bat = os.path.join(tempfile.gettempdir(), "gesturecursor_update.bat")
    lines = [
        "@echo off",
        "timeout /t 2 /nobreak >nul",
        f'if exist "{target}\\backup_prev" rmdir /s /q "{target}\\backup_prev"',
        f'mkdir "{target}\\backup_prev"',
        f'xcopy "{target}\\{exe_name}" "{target}\\backup_prev\\" /y >nul',
        f'robocopy "{staged}" "{target}" /e /xf update_config.json >nul',
        f'start "" "{target}\\{exe_name}"',
        f'rmdir /s /q "{os.path.dirname(staged)}"',
        'del "%~f0"',
    ]
    with open(bat, "w", encoding="utf-8") as f:
        f.write("\r\n".join(lines) + "\r\n")
    return bat


def check_and_update(log=print, apply=True, config=None, base=None):
    """True if an update was staged and the caller should exit/relaunch.
    False in every other case (up to date, disabled, any error)."""
    try:
        cfg = config if config is not None else load_config(base)
        if not cfg.get("enabled", True):
            return False
        owner, repo = cfg.get("github_owner"), cfg.get("github_repo")
        if not owner or not repo:
            return False
        timeout = float(cfg.get("check_timeout_seconds", 5))
        latest = fetch_latest(owner, repo, timeout)
        if not latest or not is_newer(latest["version"]):
            log(f"GestureCursor {VERSION}: up to date")
            return False
        log(f"Update {VERSION} -> {latest['version']}: downloading...")
        expected_sha = None
        if latest.get("manifest_url"):
            try:
                man = _get_json(latest["manifest_url"], timeout)
                expected_sha = man.get("sha256")
            except Exception:
                pass
        tmp = tempfile.mkdtemp(prefix="gesturecursor_update_")
        zpath = os.path.join(tmp, ASSET_NAME)
        download(latest["zip_url"], zpath)
        if not verify_zip(zpath, expected_sha):
            log("Update download failed verification; running current version")
            shutil.rmtree(tmp, ignore_errors=True)
            return False
        staged = stage_zip(zpath, os.path.join(tmp, "staged"))
        if not apply or sys.platform != "win32":
            log(f"Update {latest['version']} verified and staged at {staged} (not applied)")
            return False
        bat = write_swap_script(staged, base or install_dir())
        subprocess.Popen(["cmd", "/c", bat], creationflags=0x08000000)  # no window
        log("Update staged; restarting into new version...")
        return True
    except Exception as e:  # fail-safe: never block launch
        try:
            log(f"Update check skipped ({e}); running current version")
        except Exception:
            pass
        return False
