"""In-memory previews and short-lived replies, only to verified private conversations."""

from dataclasses import dataclass
from html import escape
from queue import Empty, Queue
from time import monotonic

import support


@dataclass(frozen=True)
class Preview:
    buyer: int
    chat: int
    name: str
    text: str
    event: int

    @property
    def key(self):
        return f"{self.chat}-{self.event}"

    @property
    def html(self):
        return f"💬 <b>{escape(self.name)}</b>   ·   FunPay\n\n{escape(self.text)}"


class Inbox:
    def __init__(self, db):
        self.db = db
        self.chats = {}
        self.queue = Queue(maxsize=20)

    def sync(self, fp, report, c=None):
        chats = {}
        for chat in fp.request_chats():
            buyer = chat.interlocutor_id
            if (
                not buyer
                or buyer == fp.id
                or not chat.unread
                or not chat.node_msg_id
                or chat.last_by_bot
                or chat.last_by_vertex
                or chat.last_message_type.name != "NON_SYSTEM"
            ):
                continue
            node = "users-" + "-".join(map(str, sorted((buyer, fp.id))))
            if chat.node_name != node:
                continue
            preview = Preview(
                buyer,
                chat.id,
                chat.name or str(buyer),
                chat.last_message_text[:250],
                chat.node_msg_id,
            )
            if int(self.db.get(f"reply:{chat.id}", 0)) >= preview.event:
                continue
            chats[preview.key] = preview
        if self.db.get("inbox") != "1":
            return
        self.chats = chats
        while True:
            try:
                target, answer, deadline = self.queue.get_nowait()
            except Empty:
                break
            if (
                deadline < monotonic()
                or self.chats.get(target.key) != target
                or self.db.get("inbox") != "1"
                or self.db.get("run") != "1"
            ):
                report(
                    f"Ответ для {escape(target.name)} отменён. Обновите переписку.",
                    None,
                )
                continue
            self.db.set(f"reply:{target.chat}", target.event)
            self.chats = {k: v for k, v in self.chats.items() if k != target.key}
            try:
                receipt = fp.send_message(
                    target.chat, answer, interlocutor_id=target.buyer
                )
                if not receipt.id or answer not in (receipt.text or ""):
                    raise ValueError
            except Exception:
                report(
                    f"⚠️ Проверьте доставку ответа для {escape(target.name)} в FunPay.",
                    None,
                )
            else:
                report(f"✓ Ответ отправлен · {escape(target.name)}", None)
        if c is not None:
            support.auto_chats(c, self.db, fp, self.chats, report)
        for msg in list(self.chats.values())[:10]:
            if self.db.get("inbox") != "1":
                return
            key = f"seen:{msg.chat}"
            if msg.event > int(self.db.get(key, 0)):
                self.db.set(key, msg.event)
                report(msg.html, msg.key)
