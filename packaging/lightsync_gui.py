"""PyInstaller entry point for the windowed app (light-sync.exe)."""

import sys

from lightsync.gui.app import main

if __name__ == "__main__":
    sys.exit(main())
