#!/usr/bin/env bash
set -Eeuo pipefail
umask 022
cd "$(dirname "$0")"
accent='' second='' bold='' green='' red='' reset=''
if [[ -t 1 && -t 2 && ${TERM:-dumb} != dumb && ! -v NO_COLOR ]]; then
  accent=$'\033[1;36m' second=$'\033[1;34m'
  if [[ $TERM == *256color* || ${COLORTERM:-} == truecolor ]]; then
    accent=$'\033[38;5;85m' second=$'\033[38;5;117m'
  fi
  bold=$'\033[1m' green=$'\033[1;32m' red=$'\033[1;31m' reset=$'\033[0m'
fi

phases=(
  'Подготовка VPS'
  'Настройки магазина'
  'Проверка сборки'
  'Запуск Pulse'
)
hints=(
  'Python и системные пакеты'
  'Telegram и FunPay'
  'Клиент и конфигурация'
  'Служба systemd'
)

# Keep the installer self-contained for downloads and SSH sessions.
ui_width=${COLUMNS:-}
if [[ -z $ui_width && -t 1 ]] && ui_size=$(stty size 2>/dev/null <&1); then
  ui_width=${ui_size##* }
fi
if [[ $ui_width =~ ^[0-9]{1,4}$ ]] && (( 10#$ui_width > 0 )); then
  ui_width=$((10#$ui_width))
else
  ui_width=80
fi

banner() {
  printf '\n'
  if (( ui_width >= 60 )); then
    printf '  %s%s %s%s%s\n' "$accent" '█▀▀▄ █  █' "$second" '█   ▄▀▀▀ █▀▀▀' "$reset"
    printf '  %s%s %s%s%s\n' "$accent" '█▄▄▀ █  █' "$second" '█   ▀▀▀▄ █▀▀' "$reset"
    printf '  %s%s %s%s%s\n' "$accent" '█    ▀▄▄▀' "$second" '█▄▄ ▄▄▄▀ █▄▄▄' "$reset"
    printf '  %s%s%s   /   %s\n' "$bold" 'Pulse' "$reset" 'FunPay × Telegram'
    printf '  %s%s%s   ·   %s\n' "$second" "$1" "$reset" 'Python 3.11+  ·  SQLite 3.35+'
  else
    printf '  %s%s%s' "$accent" 'Pulse' "$reset"
    if (( ui_width < 32 )); then printf '\n  '; else printf '  ·  '; fi
    printf '%s%s%s\n' "$second" "$1" "$reset"
  fi
}

section() {
  printf '\n  %s◆%s  %s%s%s\n' "$accent" "$reset" "$bold" "$1" "$reset"
}

# The preview is a plan. The progress bar is for the running installer only.
preview_plan() {
  local LC_ALL=C.UTF-8 i total=${#phases[@]}
  section 'План установки'
  for ((i=0; i<total; i++)); do
    printf '  %s%02d/%02d%s  %s' "$accent" "$((i+1))" "$total" "$reset" "${phases[i]}"
    if (( ui_width >= 60 )); then
      printf '%*s%s│%s  %s' "$((22-${#phases[i]}))" '' "$second" "$reset" "${hints[i]}"
    fi
    printf '\n'
  done
}

stage() {
  current_step=${phases[$1-1]}
  local LC_ALL=C.UTF-8 i total=${#phases[@]}
  printf '\n  %s%02d/%02d%s  %s%s%s' "$accent" "$1" "$total" "$reset" "$bold" "${phases[$1-1]}" "$reset"
  if (( ui_width >= 48 )); then
    printf '%*s%s' "$((22-${#phases[$1-1]}))" '' "$second"
    for ((i=1; i<=total; i++)); do
      if (( i <= $1 )); then printf '━━'; else printf '┄┄'; fi
    done
    printf '%s' "$reset"
  fi
  printf '\n'
}

fail() {
  printf '\n  %s×%s  %s\n\n' "$red" "$reset" "$1" >&2
  exit 1
}

commands() {
  section 'Управление на VPS'
  printf '  %s\n' 'sudo systemctl status funpay-pulse --no-pager' \
    'sudo journalctl -u funpay-pulse -n 30 -f'
  printf '\n'
}

next_steps() {
  section 'После установки'
  printf '  /start в Telegram\n  Настройки → Система\n  Сверьте ID магазина.\n  /check → Проверьте склад.\n'
  printf '  sudo funpay-pulse doctor\n'
  commands
}

case "$#:${1:-}" in
  1:--help|1:-h)
    printf '%s\n' 'Pulse  /  FunPay × Telegram' \
      '  sudo bash install.sh              Установить Pulse' \
      '  sudo bash install.sh --update     Обновить с резервной копией' \
      '  bash install.sh --preview         Показать план без установки' \
      '  bash install.sh --check [ФАЙЛ]    Загрузить зависимости и проверить настройки' \
      '  NO_COLOR=1                        Отключить цвет'
    exit 0 ;;
  1:--preview)
    banner 'ПРЕДПРОСМОТР'
    printf '  Без изменений на сервере.\n'
    preview_plan
    next_steps
    exit 0 ;;
  2:--check) [[ -n $2 && $2 != -* ]] || fail 'После --check укажите путь к файлу.' ;;
  0:|1:--update|1:--check) ;;
  *) fail 'Проверьте параметры. См. bash install.sh --help.' ;;
esac
mode='УСТАНОВКА'
case ${1:-} in
  --update) mode='ОБНОВЛЕНИЕ' ;;
  --check) mode='ПРОВЕРКА' ;;
esac
banner "$mode"
current_step='Проверка среды'
trap 'printf "\n  %s×  %s%s · строка %s\n  Проверьте сообщение выше.\n" "$red" "$current_step" "$reset" "$LINENO" >&2' ERR
if [[ ${1:-} == --check ]]; then
    current_step='Проверка зависимостей и настроек'
    bash -n scripts/deps.sh
    ./scripts/deps.sh
    PYTHONPATH=.vendor .venv/bin/python main.py --config "${2:-config.toml}" --check
    exit 0
fi
if [[ $EUID != 0 || ! -d /run/systemd/system ]] || ! command -v apt-get >/dev/null; then
    fail 'Нужны права root, apt и systemd. См. раздел «Требования» в README.'
fi
exec 9>/run/lock/funpay-pulse-install
flock -n 9 || { echo "Установка уже выполняется."; exit 1; }
base=/opt/funpay-pulse
conf=/etc/funpay-pulse/config.toml
stage 1
if [[ ${1:-} == --update ]]; then
    [[ -s $conf ]] || fail 'Для обновления нужны настройки. Сначала выполните sudo bash install.sh.'
else
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv git ca-certificates openssh-client
fi
python3 - <<'PYTHON'
import sqlite3, ssl, sys
if sys.version_info < (3,11):
    sys.exit("Для Pulse нужен Python 3.11 или новее.")
if sqlite3.sqlite_version_info < (3,35):
    sys.exit("Для журнала заказов нужен SQLite 3.35 или новее.")
PYTHON
install -d -m 700 /etc/funpay-pulse
install -d -m 755 "$base"
stage 2
if [[ ! -s $conf && ! -t 0 ]]; then
    echo 'Для первого запуска нужен интерактивный терминал. Войдите по SSH и выполните sudo bash install.sh.'
    exit 1
fi
python3 configure.py "$conf"
chmod 600 "$conf"
stage 3
release=$(mktemp -d "$base/release.XXXXXXXX")
install -m 644 shop_time.py renewals.py chat_bot.py supplier.py listing_ai.py payout.py finance.py pacing.py notices.py publishing.py uploads_ui.py support.py admin.py inbox.py catalog.py main.py dashboard.py shop.py kosell.py settings.py requirements.txt "$release/"
install -Dm644 docs/avatar.jpg "$release/docs/avatar.jpg"
install -Dm755 scripts/deps.sh "$release/scripts/deps.sh"
revision=${PULSE_REVISION:-$(git rev-parse HEAD 2>/dev/null || echo archive)}
printf '%s\n' "$revision" > "$release/revision"
chmod 755 "$release"
"$release/scripts/deps.sh"
PYTHONPATH="$release/.vendor" "$release/.venv/bin/python" "$release/main.py" --config "$conf" --check
stage 4
if [[ ${1:-} == --update ]]; then
    /usr/local/sbin/funpay-pulse ready
    /usr/local/sbin/funpay-pulse backup
fi
install -m 644 scripts/pulse.service /etc/systemd/system/funpay-pulse.service
install -Dm755 scripts/funpay-pulse /usr/local/sbin/funpay-pulse
install -Dm755 scripts/pulse-update /usr/local/sbin/pulse-update
install -m 644 scripts/pulse-update.service scripts/pulse-update.timer /etc/systemd/system/
old=$(readlink "$base/current" || true)
if [[ -n $old ]]; then
    ln -sfn "$old" "$base/previous"
fi
ln -sfn "$release" "$base/next"
mv -Tf "$base/next" "$base/current"
systemctl daemon-reload
systemctl enable funpay-pulse
systemctl restart funpay-pulse
sleep 4
systemctl is-active --quiet funpay-pulse
printf '\n  %s✓  Pulse запущен%s\n' "$green" "$reset"
printf '  Настройки  /etc/funpay-pulse/config.toml\n'
next_steps
