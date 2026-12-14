import json
import os
import re
import sys
from getpass import getpass
from pathlib import Path

from settings import read


def setup(path, extras=False):
    if path.exists():
        read(path)
        print("  ✓ Сохраняю текущие настройки")
        return
    print("  Ввод токена, cookie и ключей скрыт.")
    print("  01  Telegram  /  Владелец")
    while (
        not (owner := input("    Ваш Telegram ID › ").strip()).isascii()
        or not owner.isdecimal()
        or int(owner) < 1
    ):
        print("    Введите числовой ID без @.")
    owner = int(owner)
    while not re.fullmatch(
        r"\d+:[\w-]{25,}", token := getpass("    Токен @BotFather › ").strip()
    ):
        print("    Вставьте токен целиком.")
    print("\n  02  FunPay  /  Браузер")
    print(
        "    Откройте DevTools. Возьмите оба значения из одной сессии.\n    Application → Cookies → funpay.com"
    )
    while not (key := getpass("    golden_key · скрыт › ").strip()):
        print("    Вставьте значение cookie.")
    print("    Network → Headers → User-Agent")
    while not (ua := input("    User-Agent › ").strip()):
        print("    Вставьте строку браузера.")
    data = Path("config.example.toml").read_text().splitlines()
    values = dict(owner=owner, token=token, golden_key=key, user_agent=ua)
    for i, line in enumerate(data):
        k = line.partition(" = ")[0]
        if k in values:
            data[i] = f"{k} = {json.dumps(values[k], ensure_ascii=False)}"
    if extras:
        print("\n  03  Дополнения\n    Enter пропускает поле.")
        provider = getpass("    Ключ KOSell › ").strip()
        while True:
            keys = getpass("    Ключи OpenAI через запятую › ").strip()
            parts = [k.strip() for k in keys.split(",")]
            if not keys or (
                len(set(parts)) == len(parts) <= 20
                and all(re.fullmatch(r"\S+", k) for k in parts)
            ):
                break
            print("    До 20 разных ключей без пробелов или Enter для пропуска.")
        if provider:
            data.extend(["", "[panels.kosell]", f"key = {json.dumps(provider)}"])
        if keys:
            guide = (
                input("    Инструкция консультанту › ").strip()
                or "Товар приходит в чат FunPay. При сложностях позови продавца."
            )
            data.extend(
                [
                    "",
                    "[assistant]",
                    f"keys = {json.dumps([k.strip() for k in keys.split(',')])}",
                    'model = "gpt-4.1-mini"',
                    "daily_limit = 50",
                    f"guide = {json.dumps(guide, ensure_ascii=False)}",
                ]
            )
    tmp = path.with_suffix(".tmp")
    try:
        with tmp.open("w") as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write("\n".join(data) + "\n")
        read(tmp)
        tmp.replace(path)
        print("  ✓ Настройки проверены и сохранены.")
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        setup(Path(sys.argv[1]), extras=True)
    except Exception as exc:
        raise SystemExit(
            f"Проверьте параметры установки ({type(exc).__name__})"
        ) from None
