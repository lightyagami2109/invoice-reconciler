#!/bin/bash
# Double-click this file on a Mac to start Recon.
# First run: creates a private Python environment in .venv and installs the packages (about a minute).
# Every run: starts the app and opens it in your browser. Close this window to stop it.

cd "$(dirname "$0")" || exit 1

# Find a Python that's 3.10 or newer (macOS's built-in python3 is too old).
PY=""
for candidate in \
    /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.10 \
    "$HOME/.homebrew/bin/python3" /opt/homebrew/bin/python3 /usr/local/bin/python3 \
    "$HOME/.pyenv/shims/python3" /Library/Frameworks/Python.framework/Versions/Current/bin/python3 \
    python3.13 python3.12 python3.11 python3.10 python3; do
  if command -v "$candidate" >/dev/null 2>&1 && \
     "$candidate" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)' 2>/dev/null; then
    PY="$candidate"
    break
  fi
done

if [ -z "$PY" ]; then
  echo "Recon needs Python 3.10 or newer. Install it with:  brew install python@3.12"
  echo "Press any key to close."; read -r -n 1; exit 1
fi
echo "Using $("$PY" --version) at $PY"

if [ ! -x .venv/bin/python ]; then
  echo "First run: installing packages, this takes about a minute..."
  "$PY" -m venv .venv || { echo "Couldn't create .venv"; read -r -n 1; exit 1; }
  .venv/bin/python -m pip install --quiet --upgrade pip
  .venv/bin/python -m pip install --quiet -r requirements.txt || { echo "Package install failed"; read -r -n 1; exit 1; }
fi

echo "Starting Recon at http://localhost:8501  (close this window to stop it)"
(sleep 4; open "http://localhost:8501") &
exec .venv/bin/python -m streamlit run app.py --server.headless true --server.port 8501
