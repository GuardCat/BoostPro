"""Учебный источник Telegram. Вход — интерактивно; чтение — по списку чатов.
Не использует личные сессии тренера. Не содержит команд отправки/удаления.
"""
import argparse
import asyncio
import getpass
import json
import os
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path


def output(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def load_config(path):
    if not path.is_file():
        raise ValueError("not_configured")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(data.get("allowed_chat_ids", []), list):
        raise ValueError("invalid_allowlist")
    return data


def save_config(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    with temp.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    try:
        os.chmod(temp, 0o600)
    except OSError:
        pass
    os.replace(temp, path)


def session_path(config_path):
    return str(config_path.parent / "telegram-read")


def check_read_access(data, chat, limit, hours):
    allowed = data.get("allowed_chat_ids", [])
    if any(isinstance(x, bool) or not isinstance(x, int) for x in allowed):
        raise ValueError("invalid_allowlist")
    if chat not in allowed:
        raise PermissionError("chat_not_allowed")
    if not 1 <= limit <= 30 or not 1 <= hours <= 168:
        raise ValueError("read_range_outside_limit")


def read_demo(path, limit):
    if not 1 <= limit <= 30:
        raise ValueError("read_range_outside_limit")
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if data.get("training") is not True or not isinstance(data.get("messages"), list):
        raise ValueError("expected_training_fixture")
    return {"ok": True, "training": True, "source": data.get("source", "Учебная переписка"),
            "messages": data["messages"][:limit]}


async def network(args, config_path, data):
    # Импорт выполняется после проверки разрешённого диапазона.
    from telethon import TelegramClient
    from telethon.utils import get_peer_id

    if args.command == "setup":
        if not sys.stdin.isatty():
            raise ValueError("open_local_interactive_terminal_for_login")
        if data is None:
            api_id = int(input("App api_id из вашего my.telegram.org: ").strip())
            api_hash = getpass.getpass("App api_hash (ввод скрыт): ").strip()
            if api_id <= 0 or len(api_hash) != 32 or any(c not in "0123456789abcdefABCDEF" for c in api_hash):
                raise ValueError("invalid_app_credentials")
            data = {"api_id": api_id, "api_hash": api_hash, "allowed_chat_ids": []}
            save_config(config_path, data)
        client = TelegramClient(session_path(config_path), int(data["api_id"]), data["api_hash"])
        try:
            await client.start(phone=lambda: input("Ваш номер Telegram: ").strip(),
                               code_callback=lambda: getpass.getpass("Код Telegram (ввод скрыт): ").strip(),
                               password=lambda: getpass.getpass("Пароль 2FA (ввод скрыт): "))
            me = await client.get_me()
            output({"ok": True, "authorized": True, "user_id": me.id,
                    "allowed_chats": len(data.get("allowed_chat_ids", [])),
                    "next": "Выберите режим: все новые сообщения через telegram_inbox либо точечное чтение разрешённого чата."})
        finally:
            await client.disconnect()
        return

    client = TelegramClient(session_path(config_path), int(data["api_id"]), data["api_hash"])
    try:
        await client.connect()
        if not await client.is_user_authorized():
            raise PermissionError("login_required_in_local_terminal")
        if args.command == "whoami":
            me = await client.get_me()
            output({"ok": True, "user_id": me.id})
        elif args.command == "dialogs":
            items = []
            async for dialog in client.iter_dialogs(limit=args.limit):
                items.append({"id": dialog.id, "name": dialog.name,
                              "kind": "group" if dialog.is_group else "channel" if dialog.is_channel else "user"})
            output({"ok": True, "dialogs": items, "message_contents_read": False})
        elif args.command == "read":
            entity = await client.get_entity(args.chat)
            actual_id = get_peer_id(entity)
            if actual_id != args.chat:
                raise PermissionError("chat_id_mismatch")
            cutoff = datetime.now(timezone.utc) - timedelta(hours=args.hours)
            messages = []
            async for message in client.iter_messages(entity, limit=args.limit):
                if message.date < cutoff:
                    break
                if not message.message:
                    continue
                link = None
                is_channel = bool(getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False))
                if is_channel and getattr(entity, "username", None):
                    link = f"https://t.me/{entity.username}/{message.id}"
                elif actual_id < 0 and str(actual_id).startswith("-100"):
                    link = f"https://t.me/c/{str(actual_id)[4:]}/{message.id}"
                messages.append({"source_id": f"telegram:{actual_id}:{message.id}",
                                 "chat_id": actual_id, "message_id": message.id,
                                 "author_id": message.sender_id,
                                 "date": message.date.isoformat(),
                                 "text": message.message[:8000], "link": link,
                                 "media_present": bool(message.media)})
            output({"ok": True, "training": False, "chat_id": actual_id,
                    "hours": args.hours, "limit": args.limit, "messages": list(reversed(messages))})
    finally:
        await client.disconnect()


def parser():
    p = argparse.ArgumentParser(description="Telegram: выбор разрешённого источника и чтение без отправки")
    p.add_argument("--config", type=Path, help="Локальный secrets/telegram-source.json рабочей папки")
    sub = p.add_subparsers(dest="command", required=True)
    sub.add_parser("setup", help="Вход только в локальном интерактивном терминале")
    sub.add_parser("whoami", help="Проверить ID авторизованного пользователя")
    d = sub.add_parser("dialogs", help="Показать названия чатов без текстов")
    d.add_argument("--limit", type=int, default=10, choices=range(1, 21))
    a = sub.add_parser("allow", help="Разрешить чат после выбора владельца")
    a.add_argument("--chat", type=int, required=True)
    r = sub.add_parser("read", help="Прочитать только разрешённый чат")
    r.add_argument("--chat", type=int, required=True)
    r.add_argument("--limit", type=int, default=10)
    r.add_argument("--hours", type=int, default=24)
    d = sub.add_parser("demo", help="Учебный файл, без подключения к Telegram")
    d.add_argument("--file", type=Path, required=True)
    d.add_argument("--limit", type=int, default=10)
    sub.add_parser("check", help="Проверить наличие настройки без её вывода")
    return p


def main():
    args = parser().parse_args()
    if args.command == "demo":
        output(read_demo(args.file, args.limit))
        return
    if args.config is None:
        raise ValueError("config_path_required")
    config_path = args.config.expanduser().resolve()
    if args.command == "check":
        output({"ok": True, "configured": config_path.is_file(),
                "session_present": Path(session_path(config_path) + ".session").is_file()})
        return
    data = load_config(config_path) if config_path.exists() else None
    if args.command != "setup" and data is None:
        raise ValueError("not_configured")
    if args.command == "allow":
        if args.chat == 0:
            raise ValueError("invalid_chat_id")
        current = data.setdefault("allowed_chat_ids", [])
        if args.chat not in current:
            current.append(args.chat)
            save_config(config_path, data)
        output({"ok": True, "allowed_chat": args.chat, "count": len(current)})
        return
    if args.command == "read":
        check_read_access(data, args.chat, args.limit, args.hours)
    asyncio.run(network(args, config_path, data))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        main()
    except (ValueError, PermissionError) as exc:
        output({"ok": False, "error": str(exc) if str(exc) in {
            "not_configured", "config_path_required", "chat_not_allowed", "invalid_allowlist",
            "read_range_outside_limit", "expected_training_fixture", "invalid_chat_id",
            "open_local_interactive_terminal_for_login", "invalid_app_credentials",
            "login_required_in_local_terminal", "chat_id_mismatch"
        } else type(exc).__name__})
        sys.exit(2)
    except Exception as exc:
        # Исключение сторонней библиотеки может содержать номер/реквизиты.
        output({"ok": False, "error": type(exc).__name__,
                "next": "Проверьте сеть или авторизацию с куратором. Секреты в чат не отправляйте."})
        sys.exit(3)
