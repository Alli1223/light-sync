"""PyInstaller entry point for the console tool (light-sync-cli.exe)."""

import sys

from lightsync.cli import main

if __name__ == "__main__":
    sys.exit(main())
