#!/usr/bin/env bash
set -Eeuo pipefail
umask 022
cd "$(dirname "$0")"
trap 'printf "\n✗ Ошибка на строке %s. Проверьте вывод выше.\n" "$LINENO" >&2' ERR
printf '\033[1;36m\n  ◆  P U L S E    /    FUNPAY\n  ━━━━━━━━━━━━━━━━━━━━━━━━━━━━\033[0m\n'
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
printf '\n  01 / 04   Системные пакеты\n'
if [[ ${1:-} == --update ]]; then
    test -s "$conf"
else
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 python3-venv git ca-certificates openssh-client
fi
python3 -c 'import sys; sys.exit(sys.version_info < (3,11))'
install -d -m 700 /etc/funpay-pulse
install -d -m 755 "$base"
printf '\n  02 / 04   Доступ к магазину\n'
python3 configure.py "$conf"
chmod 600 "$conf"
printf '\n  03 / 04   Подготовка новой версии\n'
release=$(mktemp -d "$base/release.XXXXXXXX")
install -m 644 payout.py finance.py pacing.py notices.py publishing.py uploads_ui.py support.py admin.py inbox.py catalog.py main.py dashboard.py shop.py kosell.py settings.py requirements.txt "$release/"
install -Dm755 scripts/deps.sh "$release/scripts/deps.sh"
revision=${PULSE_REVISION:-$(git rev-parse HEAD 2>/dev/null || echo archive)}
printf '%s\n' "$revision" > "$release/revision"
chmod 755 "$release"
"$release/scripts/deps.sh"
PYTHONPATH="$release/.vendor" "$release/.venv/bin/python" "$release/main.py" --config "$conf" --check
printf '\n  04 / 04   Служба systemd\n'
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
printf '\n\033[1;32m  ✓ Служба запущена. Откройте /start в Telegram.\033[0m\n  Настройки  %s\n  Журнал     journalctl -u funpay-pulse -f\n\n' "$conf"
