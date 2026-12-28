import json
import os.path
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterator, List, Optional, Tuple

import requests

import audio
from contact_names import ContactNames, open_read_only

MESSAGES_DB_PATH = Path(__file__).resolve().parent.parent / "whatsapp-bridge" / "store" / "messages.db"
WHATSAPP_API_BASE_URL = "http://localhost:8080/api"


@dataclass
class Message:
    timestamp: datetime
    sender: str
    content: str
    is_from_me: bool
    chat_jid: str
    id: str
    chat_name: Optional[str] = None
    media_type: Optional[str] = None
    sender_name: Optional[str] = None


@dataclass
class Chat:
    jid: str
    name: Optional[str]
    last_message_time: Optional[datetime]
    last_message: Optional[str] = None
    last_sender: Optional[str] = None
    last_is_from_me: Optional[bool] = None
    last_sender_name: Optional[str] = None
    phone_number: Optional[str] = None

    @property
    def is_group(self) -> bool:
        return self.jid.endswith("@g.us")


@dataclass
class Contact:
    phone_number: Optional[str]
    name: Optional[str]
    jid: str


@dataclass
class MessageContext:
    message: Message
    before: List[Message]
    after: List[Message]


@contextmanager
def _read_store() -> Iterator[tuple[sqlite3.Connection, ContactNames]]:
    path = Path(MESSAGES_DB_PATH)
    with closing(open_read_only(path)) as conn:
        conn.row_factory = sqlite3.Row
        yield conn, ContactNames(conn, path.with_name("whatsapp.db"))


MESSAGE_QUERY = """
    SELECT m.timestamp, m.sender, m.content, m.is_from_me, m.chat_jid, m.id, m.media_type
    FROM messages m JOIN chats c ON c.jid = m.chat_jid
"""
CHAT_QUERY = "SELECT c.jid, c.last_message_time FROM chats c"
CHAT_WITH_MESSAGE_QUERY = """
    SELECT c.jid, c.last_message_time, m.content, m.sender, m.is_from_me
    FROM chats c
    LEFT JOIN messages m ON c.jid = m.chat_jid AND c.last_message_time = m.timestamp
"""


def _placeholders(values: tuple[str, ...]) -> str:
    return ", ".join("?" for _ in values)


def _message(row: sqlite3.Row, names: ContactNames) -> Message:
    jid, sender = row["chat_jid"], row["sender"]
    return Message(
        timestamp=datetime.fromisoformat(row["timestamp"]),
        sender=sender,
        content=row["content"],
        is_from_me=bool(row["is_from_me"]),
        chat_jid=jid,
        id=row["id"],
        chat_name=names.chat_name(jid),
        media_type=row["media_type"],
        sender_name=names.sender_name(sender, jid, row["is_from_me"]),
    )


def _chat(row: sqlite3.Row, names: ContactNames, include_last_message: bool = True) -> Chat:
    jid, timestamp = row["jid"], row["last_message_time"]
    chat = Chat(
        jid=jid,
        name=names.chat_name(jid),
        last_message_time=datetime.fromisoformat(timestamp) if timestamp else None,
        phone_number=names.phone_number(jid),
    )
    if include_last_message:
        chat.last_message = row["content"]
        chat.last_sender = row["sender"]
        chat.last_is_from_me = row["is_from_me"]
        chat.last_sender_name = names.sender_name(
            chat.last_sender, jid, chat.last_is_from_me
        )
    return chat


def format_message(message: Message, show_chat_info: bool = True) -> str:
    """Format names first and retain the IDs as secondary context."""
    output = f"[{message.timestamp:%Y-%m-%d %H:%M:%S}] "
    if show_chat_info and message.chat_name:
        output += f"Chat: {message.chat_name} [{message.chat_jid}] "

    content_prefix = ""
    if message.media_type:
        content_prefix = (
            f"[{message.media_type} - Message ID: {message.id} - Chat JID: {message.chat_jid}] "
        )

    sender_name = message.sender_name or message.sender
    if sender_name != message.sender and message.sender:
        sender_name = f"{sender_name} [{message.sender}]"
    return f"{output}From: {sender_name}: {content_prefix}{message.content}\n"


def list_messages(
    after: Optional[str] = None,
    before: Optional[str] = None,
    sender_phone_number: Optional[str] = None,
    chat_jid: Optional[str] = None,
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_context: bool = True,
    context_before: int = 1,
    context_after: int = 1,
) -> str:
    """Get messages matching the specified criteria with optional context."""
    clauses: list[str] = []
    params: list[object] = []
    for value, label, operator in ((after, "after", ">"), (before, "before", "<")):
        if value:
            try:
                params.append(datetime.fromisoformat(value))
            except ValueError as error:
                raise ValueError(
                    f"Invalid date format for '{label}': {value}. Please use ISO-8601 format."
                ) from error
            clauses.append(f"m.timestamp {operator} ?")

    with _read_store() as (conn, names):
        if sender_phone_number:
            senders = names.sender_ids(sender_phone_number)
            clauses.append(f"m.sender IN ({_placeholders(senders)})")
            params.extend(senders)
        if chat_jid:
            clauses.append("m.chat_jid = ?")
            params.append(chat_jid)
        if query:
            clauses.append("LOWER(m.content) LIKE LOWER(?)")
            params.append(f"%{query}%")

        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        rows = conn.execute(
            MESSAGE_QUERY + where + " ORDER BY m.timestamp DESC LIMIT ? OFFSET ?",
            (*params, limit, page * limit),
        ).fetchall()
        messages = []
        for row in rows:
            if include_context:
                context = _message_context(conn, names, row, context_before, context_after)
                messages.extend([*context.before, context.message, *context.after])
            else:
                messages.append(_message(row, names))

    return "".join(map(format_message, messages)) if messages else "No messages to display."


def _message_context(
    conn: sqlite3.Connection, names: ContactNames, target: sqlite3.Row, before: int, after: int
) -> MessageContext:
    neighbors = []
    for count, operator, order in ((before, "<", "DESC"), (after, ">", "ASC")):
        rows = conn.execute(
            MESSAGE_QUERY + f"""
                WHERE m.chat_jid = ? AND m.timestamp {operator} ?
                ORDER BY m.timestamp {order}
                LIMIT ?
            """,
            (target["chat_jid"], target["timestamp"], count),
        )
        neighbors.append([_message(row, names) for row in rows])
    return MessageContext(message=_message(target, names), before=neighbors[0], after=neighbors[1])


def get_message_context(message_id: str, before: int = 5, after: int = 5) -> MessageContext:
    """Get context around a specific message."""
    with _read_store() as (conn, names):
        target = conn.execute(MESSAGE_QUERY + " WHERE m.id = ?", (message_id,)).fetchone()
        if target is None:
            raise ValueError(f"Message with ID {message_id} not found")
        return _message_context(conn, names, target, before, after)


def list_chats(
    query: Optional[str] = None,
    limit: int = 20,
    page: int = 0,
    include_last_message: bool = True,
    sort_by: str = "last_active",
) -> List[Chat]:
    """Get chats by display name, JID or mapped phone number."""
    with _read_store() as (conn, names):
        conn.create_function("display_name", 1, names.chat_name)
        conn.create_function("contact_phone", 1, names.phone_number)
        sql = CHAT_WITH_MESSAGE_QUERY if include_last_message else CHAT_QUERY
        params = []
        if query:
            sql += """
                WHERE LOWER(display_name(c.jid)) LIKE LOWER(?) OR c.jid LIKE ?
                OR contact_phone(c.jid) LIKE ?
            """
            params.extend([f"%{query}%"] * 3)
        order = "c.last_message_time DESC" if sort_by == "last_active" else "display_name(c.jid)"
        rows = conn.execute(
            sql + f" ORDER BY {order}, c.jid LIMIT ? OFFSET ?", (*params, limit, page * limit)
        ).fetchall()
        return [_chat(row, names, include_last_message) for row in rows]


def search_contacts(query: str) -> List[Contact]:
    """Search known direct chats by resolved name, phone number or JID."""
    with _read_store() as (conn, names):
        conn.create_function("display_name", 1, names.chat_name)
        conn.create_function("contact_phone", 1, names.phone_number)
        pattern = f"%{query}%"
        rows = conn.execute("""
            SELECT jid FROM chats
            WHERE jid NOT LIKE '%@g.us'
              AND (LOWER(display_name(jid)) LIKE LOWER(?) OR jid LIKE ? OR contact_phone(jid) LIKE ?)
            ORDER BY display_name(jid), jid
            LIMIT 50
        """, (pattern, pattern, pattern)).fetchall()
        return [
            Contact(phone_number=names.phone_number(jid), name=names.chat_name(jid), jid=jid)
            for (jid,) in rows
        ]


def get_contact_chats(jid: str, limit: int = 20, page: int = 0) -> List[Chat]:
    """Get all chats involving the contact."""
    with _read_store() as (conn, names):
        aliases = names.aliases(names.jid(jid))
        senders = names.sender_ids(jid)
        rows = conn.execute(
            CHAT_WITH_MESSAGE_QUERY + f"""
                WHERE c.jid IN ({_placeholders(aliases)}) OR c.jid IN (
                    SELECT chat_jid FROM messages WHERE sender IN ({_placeholders(senders)})
                )
                ORDER BY c.last_message_time DESC, c.jid
                LIMIT ? OFFSET ?
            """,
            (*aliases, *senders, limit, page * limit),
        ).fetchall()
        return [_chat(row, names) for row in rows]


def get_last_interaction(jid: str) -> Optional[str]:
    """Get the most recent message involving the contact."""
    with _read_store() as (conn, names):
        aliases = names.aliases(names.jid(jid))
        senders = names.sender_ids(jid)
        row = conn.execute(
            MESSAGE_QUERY + f"""
                WHERE m.sender IN ({_placeholders(senders)}) OR m.chat_jid IN ({_placeholders(aliases)})
                ORDER BY m.timestamp DESC
                LIMIT 1
            """,
            (*senders, *aliases),
        ).fetchone()
        return format_message(_message(row, names)) if row else None


def get_chat(chat_jid: str, include_last_message: bool = True) -> Optional[Chat]:
    """Get chat metadata by JID."""
    with _read_store() as (conn, names):
        sql = CHAT_WITH_MESSAGE_QUERY if include_last_message else CHAT_QUERY
        row = conn.execute(sql + " WHERE c.jid = ?", (chat_jid,)).fetchone()
        return _chat(row, names, include_last_message) if row else None


def get_direct_chat_by_contact(sender_phone_number: str) -> Optional[Chat]:
    """Get direct chat metadata using a phone number, JID or LID."""
    with _read_store() as (conn, names):
        jid = names.jid(sender_phone_number)
        aliases = names.aliases(jid)
        row = conn.execute(
            CHAT_WITH_MESSAGE_QUERY + f"""
                WHERE c.jid IN ({_placeholders(aliases)}) AND c.jid NOT LIKE '%@g.us'
                ORDER BY (c.jid = ?) DESC, c.last_message_time DESC
                LIMIT 1
            """,
            (*aliases, jid),
        ).fetchone()
        if row is None and "@" not in sender_phone_number:
            # Keep partial-number lookups working for callers of the original tool.
            row = conn.execute(
                CHAT_WITH_MESSAGE_QUERY + """
                    WHERE c.jid LIKE ? AND c.jid NOT LIKE '%@g.us'
                    ORDER BY c.jid
                    LIMIT 1
                """,
                (f"%{sender_phone_number}%",),
            ).fetchone()
        return _chat(row, names) if row else None


def send_message(recipient: str, message: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "message": message,
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_file(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        if not os.path.isfile(media_path):
            return False, f"Media file not found: {media_path}"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def send_audio_message(recipient: str, media_path: str) -> Tuple[bool, str]:
    try:
        # Validate input
        if not recipient:
            return False, "Recipient must be provided"
        
        if not media_path:
            return False, "Media path must be provided"
        
        if not os.path.isfile(media_path):
            return False, f"Media file not found: {media_path}"

        if not media_path.endswith(".ogg"):
            try:
                media_path = audio.convert_to_opus_ogg_temp(media_path)
            except Exception as e:
                return False, f"Error converting file to opus ogg. You likely need to install ffmpeg: {str(e)}"
        
        url = f"{WHATSAPP_API_BASE_URL}/send"
        payload = {
            "recipient": recipient,
            "media_path": media_path
        }
        
        response = requests.post(url, json=payload)
        
        # Check if the request was successful
        if response.status_code == 200:
            result = response.json()
            return result.get("success", False), result.get("message", "Unknown response")
        else:
            return False, f"Error: HTTP {response.status_code} - {response.text}"
            
    except requests.RequestException as e:
        return False, f"Request error: {str(e)}"
    except json.JSONDecodeError:
        return False, f"Error parsing response: {response.text}"
    except Exception as e:
        return False, f"Unexpected error: {str(e)}"

def download_media(message_id: str, chat_jid: str) -> Optional[str]:
    """Download media from a message and return the local file path.
    
    Args:
        message_id: The ID of the message containing the media
        chat_jid: The JID of the chat containing the message
    
    Returns:
        The local file path if download was successful, None otherwise
    """
    try:
        url = f"{WHATSAPP_API_BASE_URL}/download"
        payload = {
            "message_id": message_id,
            "chat_jid": chat_jid
        }
        
        response = requests.post(url, json=payload)
        
        if response.status_code == 200:
            result = response.json()
            if result.get("success", False):
                path = result.get("path")
                print(f"Media downloaded successfully: {path}")
                return path
            else:
                print(f"Download failed: {result.get('message', 'Unknown error')}")
                return None
        else:
            print(f"Error: HTTP {response.status_code} - {response.text}")
            return None
            
    except requests.RequestException as e:
        print(f"Request error: {str(e)}")
        return None
    except json.JSONDecodeError:
        print(f"Error parsing response: {response.text}")
        return None
    except Exception as e:
        print(f"Unexpected error: {str(e)}")
        return None
