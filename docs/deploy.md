# Обновление VPS из GitHub

[← Главная](../README.md) · [Ручная установка и откат](operations.md)

Бот постоянно работает на VPS. GitHub Actions отмечает проверенный коммит в ветке `pulse-deploy`. Сервер проверяет эту ветку примерно раз в десять минут. GitHub не получает доступ к командной строке сервера или ключам магазина.

> Включайте механизм только для доверенного репозитория. Установщик выполняет код из основной ветки с правами root. Ограничьте запись в `main` и `pulse-deploy` и проверяйте изменения перед запуском. Для обычной установки этот механизм не нужен.

## Один раз на новом VPS

1. Установите Git и SSH-клиент, создайте отдельную пару ключей для чтения приватного репозитория. Если ключ уже существует, не перезаписывайте его.

```bash
sudo apt-get update
sudo apt-get install -y git openssh-client ca-certificates
sudo install -d -m 700 /etc/funpay-pulse
sudo ssh-keygen -t ed25519 -N '' -f /etc/funpay-pulse/github-read -C 'pulse-vps-read'
sudo cat /etc/funpay-pulse/github-read.pub
```

2. Добавьте **только публичную строку** из файла `.pub` в [Settings → Deploy keys](https://github.com/wseinsshop-alt/FunPay/settings/keys) репозитория. Оставьте **Allow write access** выключенным.
3. Подключитесь к GitHub от того же пользователя, под которым работает служба обновлений. Сверьте предложенный отпечаток с [официальными отпечатками GitHub](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/githubs-ssh-key-fingerprints). Сообщение об успешной аутентификации без доступа к shell ожидаемо. Команда может вернуть код 1.

```bash
sudo ssh -T -o IdentitiesOnly=yes -i /etc/funpay-pulse/github-read git@github.com
```

4. Запустите мастер. Если Pulse уже установлен с этой версией установщика, перейдите сразу к включению таймера.

```bash
sudo env GIT_SSH_COMMAND='ssh -o IdentitiesOnly=yes -i /etc/funpay-pulse/github-read' \
  git clone git@github.com:wseinsshop-alt/FunPay.git /opt/pulse-source
cd /opt/pulse-source
sudo bash install.sh
```

5. Откройте бота через `/start` и проверьте ID магазина. Включите таймер.

```bash
sudo systemctl enable --now pulse-update.timer
sudo systemctl list-timers pulse-update.timer
```

## Выкатить версию

- Дождитесь зелёных [проверок Pulse](https://github.com/wseinsshop-alt/FunPay/actions/workflows/check.yml) для последнего коммита `main`.
- Отправьте боту `/pause` и дождитесь завершения начатых операций.
- Откройте [Actions → Deploy to VPS](https://github.com/wseinsshop-alt/FunPay/actions/workflows/deploy.yml), выберите **Run workflow → main**. Зелёная отметка означает, что версия выбрана. Состояние реальной установки смотрите на VPS.
- Таймер подхватит изменение сам. Для немедленной проверки выполните команды ниже.

```bash
sudo systemctl start pulse-update.service
sudo journalctl -u pulse-update.service -n 40 --no-pager
sudo cat /opt/funpay-pulse/current/revision
sudo systemctl is-active funpay-pulse
```

Если на момент проверки появился следующий коммит, заново выберите свежую проверенную версию. При активной автоматизации установка откладывается. Перед переключением версия проходит проверку конфигурации, а сервер делает снимок базы. После установки проверьте раздел «Система», затем нажмите «Запустить». Ручная остановка обновлений доступна через `sudo systemctl disable --now pulse-update.timer`. Перед откатом выключите таймер.
