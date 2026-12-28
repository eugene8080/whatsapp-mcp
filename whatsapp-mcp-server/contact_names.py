"""Resolve WhatsApp names from the bridge's local SQLite stores."""

import logging
import sqlite3
from collections import defaultdict
from contextlib import closing
from pathlib import Path

PHONE_SERVER = "s.whatsapp.net"
LID_SERVER = "lid"
PERSON_SERVERS = {PHONE_SERVER, LID_SERVER}
PHONE_PUNCTUATION = str.maketrans("", "", "+(). -")
logger = logging.getLogger(__name__)


def open_read_only(path: str | Path) -> sqlite3.Connection:
    return sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True, timeout=0.25)


def split_jid(jid: str) -> tuple[str, str]:
    user, _, server = jid.partition("@")
    return user.split(":", 1)[0], server


def _human_name(value: str | None) -> str | None:
    name = value.strip() if value else ""
    user, server = split_jid(name)
    candidate = user if server in PERSON_SERVERS else name
    if not name or candidate.translate(PHONE_PUNCTUATION).isdecimal():
        return None
    return name


class ContactNames:
    """Keep a single set of names and aliases for the lifetime of a tool call."""

    def __init__(self, messages: sqlite3.Connection, whatsapp_path: str | Path):
        self.messages = messages
        self.lid_to_phone: dict[str, str] = {}
        self.phone_to_lid: dict[str, str] = {}
        self.contacts: dict[str, str] = {}
        try:
            with closing(open_read_only(whatsapp_path)) as whatsapp:
                tables = {row[0] for row in whatsapp.execute(
                    "SELECT name FROM sqlite_schema WHERE type = 'table'"
                )}
                if "whatsmeow_lid_map" in tables:
                    self.lid_to_phone = dict(whatsapp.execute("SELECT lid, pn FROM whatsmeow_lid_map"))
                    self.phone_to_lid = {phone: lid for lid, phone in self.lid_to_phone.items()}
                if "whatsmeow_contacts" in tables:
                    for jid, *values in whatsapp.execute("""
                        SELECT their_jid, full_name, first_name, push_name, business_name
                        FROM whatsmeow_contacts
                        ORDER BY our_jid
                    """):
                        for value in values:
                            name = _human_name(value)
                            if name:
                                self.contacts.setdefault(jid, name)
                                break
        except sqlite3.Error as error:
            # The message store still has usable names when the session store is unavailable.
            logger.warning(
                "WhatsApp contact store unavailable (%s)",
                getattr(error, "sqlite_errorname", type(error).__name__),
            )

        self.chats = dict(messages.execute("SELECT jid, name FROM chats"))
        self.jids_by_user: dict[str, set[str]] = defaultdict(set)
        for jid in self.chats.keys() | self.contacts.keys():
            user, server = split_jid(jid)
            if server in PERSON_SERVERS:
                self.jids_by_user[user].add(f"{user}@{server}")
        for lid, phone in self.lid_to_phone.items():
            self.jids_by_user[lid].add(f"{lid}@lid")
            self.jids_by_user[phone].add(f"{phone}@s.whatsapp.net")
        self.has_message_push_name = any(
            row[1] == "push_name" for row in messages.execute("PRAGMA table_info(messages)")
        )
        self.push_names: dict[tuple[str, ...], str | None] = {}

    def jid(self, identifier: str, direct_chat: str = "") -> str:
        user, server = split_jid(identifier)
        if server:
            return f"{user}@{server}" if server in PERSON_SERVERS else identifier
        user = user.removeprefix("+")
        if direct_chat and any(user == split_jid(alias)[0] for alias in self.aliases(direct_chat)):
            return direct_chat
        candidates = self.jids_by_user.get(user, ())
        if len(candidates) == 1:
            return next(iter(candidates))
        return identifier

    def aliases(self, jid: str) -> tuple[str, ...]:
        user, server = split_jid(jid)
        if server == LID_SERVER and user in self.lid_to_phone:
            return (f"{user}@lid", f"{self.lid_to_phone[user]}@s.whatsapp.net")
        if server == PHONE_SERVER and user in self.phone_to_lid:
            return (f"{user}@s.whatsapp.net", f"{self.phone_to_lid[user]}@lid")
        return (jid,)

    def sender_ids(self, identifier: str) -> tuple[str, ...]:
        aliases = self.aliases(self.jid(identifier))
        # The bridge typically stores Sender.User, but history sync can store full JIDs.
        return tuple(dict.fromkeys(
            (*aliases, *(split_jid(jid)[0] for jid in aliases))
        ))

    def phone_number(self, jid: str) -> str | None:
        user, server = split_jid(jid)
        if server == PHONE_SERVER:
            return user
        if server == LID_SERVER:
            return self.lid_to_phone.get(user)
        return None

    def _push_name(self, aliases: tuple[str, ...]) -> str | None:
        if not self.has_message_push_name:
            return None
        if aliases not in self.push_names:
            sender_ids = self.sender_ids(aliases[0])
            placeholders = ", ".join("?" for _ in sender_ids)
            rows = self.messages.execute(f"""
                SELECT push_name FROM messages
                WHERE sender IN ({placeholders}) AND NOT is_from_me AND push_name IS NOT NULL
                ORDER BY timestamp DESC
            """, sender_ids)
            self.push_names[aliases] = next(
                (name for (value,) in rows if (name := _human_name(value))), None
            )
            rows.close()
        return self.push_names[aliases]

    def chat_name(self, jid: str) -> str | None:
        if split_jid(jid)[1] not in PERSON_SERVERS:
            return self.chats.get(jid)
        return self.person_name(jid) or split_jid(jid)[0]

    def person_name(self, jid: str) -> str | None:
        return self._name_for(self.aliases(jid))

    def _name_for(self, aliases: tuple[str, ...]) -> str | None:
        # Phone records take precedence, with a LID record available even without a mapping.
        for candidate in sorted(aliases, key=lambda alias: alias.endswith("@lid")):
            if name := self.contacts.get(candidate):
                return name
        for candidate in aliases:
            if name := _human_name(self.chats.get(candidate)):
                return name
        for candidate in aliases:
            if name := self._push_name(self.aliases(candidate)):
                return name
        return None

    def sender_name(self, sender: str | None, chat_jid: str, is_from_me: bool) -> str | None:
        if is_from_me:
            return "Me"
        if sender is None:
            return None
        direct_chat = chat_jid if split_jid(chat_jid)[1] in PERSON_SERVERS else ""
        sender_jid = self.jid(sender, direct_chat)
        # Incoming direct messages come from the chat contact even if the bridge
        # saved the chat and sender under different IDs before a mapping was recorded.
        aliases = self.aliases(sender_jid)
        if direct_chat:
            aliases = tuple(dict.fromkeys((*self.aliases(direct_chat), *aliases)))
        return self._name_for(aliases) or split_jid(sender)[0]
