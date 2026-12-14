#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
export NO_COLOR=1 LC_ALL=C.UTF-8
bash -n install.sh
help=$(bash install.sh --help)
[[ $help == *--preview* ]]
preview=$(COLUMNS=80 bash install.sh --preview)
[[ $preview == *'ПРЕДПРОСМОТР'* && $preview == *'Pulse'* ]]
[[ $preview == *'04/04'* && $preview == *'journalctl -u funpay-pulse '* ]]
[[ $preview != *$'\033'* && $preview == *'/start'* ]]
compact=$(COLUMNS=28 bash install.sh --preview)
[[ $compact != *'█'* && $compact == *'Pulse'* ]]
if bash install.sh --preview --invalid >/dev/null 2>&1; then exit 1; fi
[[ $preview == *'План установки'* && $preview == *'│'* && $preview != *'запущен'* ]]
[[ $compact == *'04/04'* && $compact != *'│'* ]]
# Keep copyable shell commands on one line even when the terminal wraps them.
while IFS= read -r line; do
  [[ $line == '  sudo '* || $line == '  ssh '* || ${#line} -le 28 ]]
done <<<"$compact"
[[ $preview == *'/check'* && $preview == *'doctor'* ]]
if bash install.sh --check --preview >/dev/null 2>&1; then exit 1; fi
if bash install.sh --preveiw >/dev/null 2>&1; then exit 1; fi
echo 'Pulse · проверка установщика пройдена'
