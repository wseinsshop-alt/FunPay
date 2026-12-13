import json
import os
import sys
from getpass import getpass
from pathlib import Path

from settings import read


def setup(path):
    if path.exists():
        read(path)
        print("  ✓ Сохраняю текущие настройки")
        return
    owner = int(input("  Ваш числовой Telegram ID › ").strip())
    token = getpass("  Токен BotFather (скрыт) › ").strip()
    key = getpass("  FunPay golden_key (скрыт) › ").strip()
    ua = input("  User-Agent браузера FunPay › ").strip()
    data = Path("config.example.toml").read_text().splitlines()
    values = dict(owner=owner, token=token, golden_key=key, user_agent=ua)
    for i, line in enumerate(data):
        k = line.partition(" = ")[0]
        if k in values:
            data[i] = f"{k} = {json.dumps(values[k], ensure_ascii=False)}"
    tmp = path.with_suffix(".tmp")
    try:
        tmp.write_text("\n".join(data) + "\n")
        read(tmp)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


if __name__ == "__main__":
    os.umask(0o077)
    try:
        setup(Path(sys.argv[1]))
    except Exception as exc:
        raise SystemExit(
            f"Проверьте параметры установки ({type(exc).__name__})"
        ) from None
