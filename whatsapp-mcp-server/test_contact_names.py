import asyncio
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import main
import whatsapp
from contact_names import open_read_only


LID_CHAT = "90001@lid"
PHONE_CHAT = "15550102@s.whatsapp.net"
GROUP_CHAT = "group-example@g.us"
UNKNOWN_CHAT = "90003@lid"


class ContactNameTests(unittest.TestCase):
    def setUp(self):
        store = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.messages_path = store / "messages.db"
        self.contacts_path = store / "whatsapp.db"
        self.enterContext(patch.object(whatsapp, "MESSAGES_DB_PATH", self.messages_path))
        with closing(sqlite3.connect(self.messages_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE chats (jid TEXT PRIMARY KEY, name TEXT, last_message_time TIMESTAMP);
                CREATE TABLE messages (
                    id TEXT, chat_jid TEXT, sender TEXT, content TEXT, timestamp TIMESTAMP,
                    is_from_me BOOLEAN, media_type TEXT, PRIMARY KEY (id, chat_jid)
                );
            """)
            conn.executemany("INSERT INTO chats VALUES (?, ?, ?)", [
                (LID_CHAT, "Older name", "2026-01-01 09:04:00"),
                (PHONE_CHAT, "15550102", "2026-01-01 09:02:00"),
                (GROUP_CHAT, "Book club", "2026-01-01 09:03:00"),
                (UNKNOWN_CHAT, "90003", "2026-01-01 09:01:00"),
            ])
            conn.executemany("INSERT INTO messages VALUES (?, ?, ?, ?, ?, ?, ?)", [
                ("1", LID_CHAT, "90001", "First", "2026-01-01 09:00:00", 0, None),
                ("2", UNKNOWN_CHAT, "90003", "Unknown", "2026-01-01 09:01:00", 0, None),
                ("3", PHONE_CHAT, "15550102", "Phone", "2026-01-01 09:02:00", 0, None),
                ("4", GROUP_CHAT, "90001@lid", "Group", "2026-01-01 09:03:00", 0, None),
                ("5", LID_CHAT, "15550101", "Last", "2026-01-01 09:04:00", 0, None),
            ])
        with closing(sqlite3.connect(self.contacts_path)) as conn, conn:
            conn.executescript("""
                CREATE TABLE whatsmeow_lid_map (lid TEXT PRIMARY KEY, pn TEXT UNIQUE NOT NULL);
                CREATE TABLE whatsmeow_contacts (
                    our_jid TEXT, their_jid TEXT, full_name TEXT, first_name TEXT,
                    push_name TEXT, business_name TEXT, PRIMARY KEY (our_jid, their_jid)
                );
            """)
            conn.execute("INSERT INTO whatsmeow_lid_map VALUES (?, ?)", ("90001", "15550101"))
            conn.executemany("INSERT INTO whatsmeow_contacts VALUES (?, ?, ?, ?, ?, ?)", [
                ("self", "15550101@s.whatsapp.net", "Ada Example", "Ada", "A", None),
                ("self", LID_CHAT, "Other record", None, None, None),
                ("self", PHONE_CHAT, None, None, "Bert Example", None),
            ])

    def test_chat_names_and_group_sender(self):
        chats = {chat["jid"]: chat for chat in main.list_chats()}
        self.assertEqual(chats[LID_CHAT]["name"], "Ada Example")
        self.assertEqual(chats[LID_CHAT]["phone_number"], "15550101")
        self.assertEqual(chats[PHONE_CHAT]["name"], "Bert Example")
        self.assertEqual(chats[UNKNOWN_CHAT]["name"], "90003")
        self.assertIsNone(chats[UNKNOWN_CHAT]["phone_number"])
        self.assertEqual(chats[GROUP_CHAT]["name"], "Book club")
        self.assertEqual(chats[GROUP_CHAT]["last_sender_name"], "Ada Example")
        self.assertEqual(chats[GROUP_CHAT]["last_sender"], LID_CHAT)
        self.assertEqual(main.list_chats(query="15550101")[0]["jid"], LID_CHAT)
        self.assertEqual(main.list_chats(query="ada", sort_by="name", limit=1)[0]["jid"], LID_CHAT)
        self.assertEqual(main.get_chat(LID_CHAT, include_last_message=False)["name"], "Ada Example")
        self.assertIsNone(main.get_chat(LID_CHAT, include_last_message=False)["last_sender_name"])
        self.assertEqual(len(main.list_chats(include_last_message=False)), 4)

    def test_contact_search_and_lookup_follow_aliases(self):
        self.assertEqual(main.search_contacts("ada"), [
            {"phone_number": "15550101", "name": "Ada Example", "jid": LID_CHAT}
        ])
        self.assertEqual(main.get_direct_chat_by_contact("15550101")["jid"], LID_CHAT)
        self.assertEqual(main.get_direct_chat_by_contact(LID_CHAT)["name"], "Ada Example")
        chats = main.get_contact_chats("15550101@s.whatsapp.net")
        self.assertEqual([chat["jid"] for chat in chats], [LID_CHAT, GROUP_CHAT])
        self.assertEqual(chats[1]["last_sender_name"], "Ada Example")
        self.assertIn("From: Ada Example [15550101]", main.get_last_interaction(LID_CHAT))

    def test_message_text_and_context_keep_sender_ids(self):
        messages = main.list_messages(sender_phone_number="15550101", include_context=False)
        self.assertIn("Chat: Book club", messages)
        self.assertIn(f"From: Ada Example [{LID_CHAT}]", messages)
        self.assertIn("From: Ada Example [90001]", messages)
        self.assertNotIn("From: Bert Example", messages)
        context = main.get_message_context("1")
        self.assertEqual(context["message"]["sender"], "90001")
        self.assertEqual(context["message"]["sender_name"], "Ada Example")
        self.assertEqual(context["after"][0]["chat_name"], "Ada Example")
        self.assertEqual(main.get_message_context("2")["message"]["sender_name"], "90003")
        with patch.object(whatsapp, "ContactNames", wraps=whatsapp.ContactNames) as resolver:
            self.assertIn("From: Ada Example [90001]", main.list_messages(query="Last"))
            resolver.assert_called_once()

    def test_optional_store_and_push_name_fallback(self):
        self.contacts_path.unlink()
        self.assertEqual(main.get_chat(LID_CHAT)["name"], "Older name")
        self.assertEqual(main.get_chat(UNKNOWN_CHAT)["name"], "90003")
        self.assertFalse(self.contacts_path.exists())
        with closing(sqlite3.connect(self.messages_path)) as conn, conn:
            conn.execute("ALTER TABLE messages ADD COLUMN push_name TEXT")
            conn.execute("UPDATE messages SET push_name = 'Casey Example' WHERE id = '2'")
        self.assertEqual(main.list_chats(query="Casey")[0]["name"], "Casey Example")
        self.assertEqual(main.get_message_context("2")["message"]["sender_name"], "Casey Example")

    def test_sqlite_connections_reject_writes(self):
        for path, table in ((self.messages_path, "chats"), (self.contacts_path, "whatsmeow_contacts")):
            with self.subTest(table=table), closing(open_read_only(path)) as conn:
                with self.assertRaisesRegex(sqlite3.OperationalError, "readonly"):
                    conn.execute(f"DELETE FROM {table}")

    def test_mcp_serializes_read_tool_results(self):
        async def check_tools():
            calls = [
                ("list_chats", {}),
                ("list_messages", {}),
                ("get_chat", {"chat_jid": LID_CHAT}),
                ("get_last_interaction", {"jid": LID_CHAT}),
                ("search_contacts", {"query": "Ada"}),
                ("get_direct_chat_by_contact", {"sender_phone_number": "15550101"}),
                ("get_contact_chats", {"jid": LID_CHAT}),
                ("get_message_context", {"message_id": "1"}),
            ]
            for name, arguments in calls:
                with self.subTest(tool=name):
                    response = await main.mcp.call_tool(name, arguments)
                    self.assertIn("Ada Example", repr(response))

        asyncio.run(check_tools())


if __name__ == "__main__":
    unittest.main()
