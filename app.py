"""GestureCursor desktop launcher: auto-update check, then run v14."""
import os, runpy, sys

from version import VERSION


def main():
    print(f"GestureCursor v{VERSION}")
    if "--no-update" not in sys.argv and os.environ.get("GESTURECURSOR_NO_UPDATE") != "1":
        try:
            import updater
            if updater.check_and_update():
                return  # swap script relaunches the new version
        except Exception:
            pass  # updater is fail-safe; never block launch
    here = os.path.dirname(os.path.abspath(__file__)) if not getattr(sys, "frozen", False) \
        else getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
    runpy.run_path(os.path.join(here, "gesture_cursor.py"), run_name="__main__")


if __name__ == "__main__":
    main()
