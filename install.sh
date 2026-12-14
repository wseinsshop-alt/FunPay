#!/usr/bin/env bash
set -Eeuo pipefail
umask 022
cd "$(dirname "$0")"
accent='' muted='' reset='' green='' red=''
if [[ -t 1 && -z ${NO_COLOR:-} && ${TERM:-} != dumb ]]; then
    accent=$'\033[1;36m' muted=$'\033[2m' reset=$'\033[0m'
    green=$'\033[1;32m' red=$'\033[1;31m'
fi
stage='Проверка среды'
pulse_step() {
    stage=$2
    printf '\n  %s%s  %s%s  %s\n' "$accent" "${bars[$1-1]}" "$1/4" "$reset" "$stage"
}
pulse_finish() {
    printf '\n  %s✓  Pulse запущен%s\n  Откройте /start → Настройки → Система. Сверьте ID магазина.\n\n' "$green" "$reset"
    printf '  %sПроверка%s    sudo funpay-pulse doctor\n  %sЖурнал%s      sudo journalctl -u funpay-pulse -f\n  %sНастройки%s   /etc/funpay-pulse/config.toml\n\n' "$muted" "$reset" "$muted" "$reset" "$muted" "$reset"
}
trap 'printf "\\n  %s✗  %s%s · строка %s\\n  Устраните ошибку выше и повторите запуск.\\n" "$red" "$stage" "$reset" "$LINENO" >&2' ERR
bars=('━━━┄┄┄┄┄┄┄┄┄' '━━━━━━┄┄┄┄┄┄' '━━━━━━━━━┄┄┄' '━━━━━━━━━━━━')
steps=('Подготовка VPS' 'Подключение магазина' 'Сборка и проверка' 'Запуск службы')
printf '\n  %s◆  P U L S E%s   /   FunPay × Telegram\n  %s━━━╱╲━━╱╲╱╲━━━━━━━━━━━━━━━━━━━━━━━━━━%s\n' "$accent" "$reset" "$muted" "$reset"
if [[ ${1:-} == --preview ]]; then
    echo '  Демонстрация без установки и сетевых запросов'
    for i in 1 2 3 4; do pulse_step "$i" "${steps[$i-1]}"; done
    pulse_finish
    exit 0
fi
if [[ ${1:-} == --check ]]; then
    bash -n scripts/deps.sh
    ./scripts/deps.sh
    PYTHONPATH=.vendor .venv/bin/python main.py --config "${2:-config.toml}" --check
    exit 0
fi
if [[ $EUID != 0 || ! -d /run/systemd/system ]] || ! command -v apt-get >/dev/null; then
    echo 'Нужны sudo и VPS с systemd на Debian 12+ или Ubuntu 24.04+.'
    exit 1
fi
exec 9>/run/lock/funpay-pulse-install
flock -n 9 || { echo "Установка уже выполняется."; exit 1; }
base=/opt/funpay-pulse
conf=/etc/funpay-pulse/config.toml
pulse_step 1 "${steps[0]}"
if [[ ${1:-} == --update ]]; then
    test -s "$conf"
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
pulse_step 2 "${steps[1]}"
if [[ ! -s $conf && ! -t 0 ]]; then
    echo 'Для первого запуска нужен интерактивный терминал. Войдите по SSH и выполните sudo bash install.sh.'
    exit 1
fi
python3 configure.py "$conf"
chmod 600 "$conf"
pulse_step 3 "${steps[2]}"
release=$(mktemp -d "$base/release.XXXXXXXX")
install -m 644 shop_time.py renewals.py chat_bot.py supplier.py listing_ai.py payout.py finance.py pacing.py notices.py publishing.py uploads_ui.py support.py admin.py inbox.py catalog.py main.py dashboard.py shop.py kosell.py settings.py requirements.txt "$release/"
install -Dm644 docs/avatar.jpg "$release/docs/avatar.jpg"
install -Dm755 scripts/deps.sh "$release/scripts/deps.sh"
revision=${PULSE_REVISION:-$(git rev-parse HEAD 2>/dev/null || echo archive)}
printf '%s\n' "$revision" > "$release/revision"
chmod 755 "$release"
"$release/scripts/deps.sh"
PYTHONPATH="$release/.vendor" "$release/.venv/bin/python" "$release/main.py" --config "$conf" --check
pulse_step 4 "${steps[3]}"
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
pulse_finish
