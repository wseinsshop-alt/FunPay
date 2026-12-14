#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
rev=d813d29a0f2a6ca3476c682945c4070a8aceef50
mkdir -p .vendor
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git init -q "$tmp"
git -C "$tmp" fetch --quiet --depth=1 https://github.com/sidor0912/FunPayCardinal.git "$rev"
git -C "$tmp" archive "$rev" FunPayAPI | tar -x -C .vendor
python3 -m venv .venv
.venv/bin/python -m pip install --no-cache-dir --disable-pip-version-check -q -r requirements.txt
PYTHONPATH=.vendor .venv/bin/python -c 'import FunPayAPI, telebot'
