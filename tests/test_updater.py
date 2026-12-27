import hashlib, io, json, os, sys, zipfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import updater


def make_zip(path, exe=True):
    with zipfile.ZipFile(path, "w") as z:
        if exe:
            z.writestr("GestureCursor/GestureCursor.exe", b"MZ fake")
        z.writestr("GestureCursor/_internal/x.txt", "hi")


def test_versions():
    assert updater.parse_version("v14.0.0") == (14, 0, 0)
    assert updater.is_newer("14.0.1", "14.0.0")
    assert updater.is_newer("v15.0.0", "14.9.9")
    assert not updater.is_newer("14.0.0", "14.0.0")
    assert not updater.is_newer("13.0.0", "14.0.0")


def test_verify_and_stage(tmp_path):
    z = str(tmp_path / "u.zip"); make_zip(z)
    sha = hashlib.sha256(open(z, "rb").read()).hexdigest()
    assert updater.verify_zip(z, sha)
    assert not updater.verify_zip(z, "0" * 64)
    staged = updater.stage_zip(z, str(tmp_path / "staged"))
    assert os.path.exists(os.path.join(staged, "GestureCursor.exe"))
    bad = str(tmp_path / "bad.zip"); make_zip(bad, exe=False)
    assert not updater.verify_zip(bad)


def test_failsafe_no_network(monkeypatch):
    def boom(*a, **k): raise OSError("no network")
    monkeypatch.setattr(updater, "fetch_latest", boom)
    cfg = {"enabled": True, "github_owner": "x", "github_repo": "y"}
    assert updater.check_and_update(log=lambda *a: None, config=cfg) is False


def test_up_to_date_and_disabled(monkeypatch):
    monkeypatch.setattr(updater, "fetch_latest",
                        lambda *a, **k: {"version": "14.0.0", "zip_url": "x", "manifest_url": None})
    cfg = {"enabled": True, "github_owner": "x", "github_repo": "y"}
    assert updater.check_and_update(log=lambda *a: None, config=cfg) is False
    assert updater.check_and_update(log=lambda *a: None,
                                    config={"enabled": False}) is False


def test_newer_verified_staged_not_applied(tmp_path, monkeypatch):
    z = str(tmp_path / "u.zip"); make_zip(z)
    sha = hashlib.sha256(open(z, "rb").read()).hexdigest()
    monkeypatch.setattr(updater, "fetch_latest",
                        lambda *a, **k: {"version": "14.1.0", "zip_url": "x",
                                         "manifest_url": "m"})
    monkeypatch.setattr(updater, "_get_json", lambda *a, **k: {"sha256": sha})
    monkeypatch.setattr(updater, "download",
                        lambda url, dest, timeout=60: __import__("shutil").copy(z, dest))
    cfg = {"enabled": True, "github_owner": "x", "github_repo": "y"}
    # apply=False: verifies + stages, returns False (no swap on this machine)
    assert updater.check_and_update(log=lambda *a: None, apply=False, config=cfg) is False
