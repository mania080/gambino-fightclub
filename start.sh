#!/bin/sh
# Linux: ./start.sh   (eller: sh start.sh)
cd "$(dirname "$0")" || exit 1
command -v python3 >/dev/null 2>&1 || { echo "Python 3 mangler. Last ned og installer siste versjon fra https://www.python.org/downloads/  (eller se instruksjonene for din Linux-distribusjon der), og kjør ./start.sh igjen."; exit 1; }
exec python3 start.py "$@"
