#!/usr/bin/env bash
# Builds a single-file Linux app: dist/Scrybe
set -e
cd "$(dirname "$0")"
PY=$(command -v python3 || command -v python)
if [ -z "$PY" ]; then echo "Python 3 isn't installed."; exit 1; fi
if ! "$PY" -c "import tkinter" 2>/dev/null; then
  echo "Tkinter is missing - install it first (Debian/Ubuntu: sudo apt install python3-tk)."; exit 1
fi
echo "Using: $("$PY" --version)"
"$PY" -m pip install --upgrade pyinstaller || "$PY" -m pip install --upgrade --user --break-system-packages pyinstaller
"$PY" -m PyInstaller --noconfirm --clean --onefile --windowed --name Scrybe --add-data "decks:decks" scrybe.py
echo
echo "Done! Your app is here: $(pwd)/dist/Scrybe"
