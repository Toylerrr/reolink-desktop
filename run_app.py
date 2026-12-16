"""Entry point used by `python run_app.py` and by PyInstaller."""
from reolink_desktop.app import main

if __name__ == "__main__":
    raise SystemExit(main())
