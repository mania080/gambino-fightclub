#!/bin/sh
# macOS: dobbeltklikk i Finder. Første gang: høyreklikk > Åpne hvis macOS spør.
cd "$(dirname "$0")" || exit 1
if ! command -v python3 >/dev/null 2>&1; then
  echo "Python 3 mangler. Last ned og installer siste versjon fra https://www.python.org/downloads/ og dobbeltklikk dette skriptet igjen."
  open "https://www.python.org/downloads/" 2>/dev/null
  read -r _
  exit 1
fi
exec python3 start.py "$@"
