"""Fetch the PayLife credit card through its customer portal (see bank/paylife.py).

Runs with every scheduled sync and on demand from the app. Each card becomes
an account (source 'paylife', kind 'card', pattern PAYLIFE, so the monthly
settlement from the giro account is a transfer). Transactions come from the
portal's CSV export and go through the normal file import: identity by
fingerprint, so overlapping exports and earlier manual imports of the same
file format add nothing twice. The state of the last run is kept in the
setting "paylife_status" for the app (waiting for approval, error, ok).
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from .bank import BankError
from .bank.paylife import ApprovalTimeout, Card, LoginFailed, PayLifeApi, login, raw_transport
from .core import importer
from .core.db import get_setting, set_setting, transaction, utcnow
from .core.recompute import recompute
from .core.store import store_balance, upsert_transactions
from .money import to_minor

log = logging.getLogger(__name__)
INSTITUTION = "PayLife"
STATUS_KEY = "paylife_status"


@dataclass
class Settings:
    enabled: bool = False
    username: str = ""
    password_file: str = "/etc/finanzen/paylife.secret"
    profile_dir: str = "/var/lib/finanzen/paylife-profile"
    days: int = 35
    approval_timeout: int = 180
    invert: bool = False           # amounts in the export have the opposite sign
    balance_sign: int = -1         # the portal shows what is used on the card as a positive amount

    @classmethod
    def from_config(cls, raw: dict) -> "Settings":
        s = cls()
        for k, v in (raw or {}).items():
            if hasattr(s, k):
                setattr(s, k, v)
        return s

    def password(self) -> str:
        path = Path(self.password_file)
        if not path.is_file():
            raise LoginFailed(f"Passwortdatei fehlt: {path}", "NO_PASSWORD")
        return path.read_text(encoding="utf-8").strip()


# --- status for the app ----------------------------------------------------------------

def set_status(conn: sqlite3.Connection, state: str, message: str = "", **extra) -> None:
    previous = get_status(conn) or {}
    keep = {"last_success": previous["last_success"]} if previous.get("last_success") else {}
    set_setting(conn, STATUS_KEY, json.dumps({**keep, "state": state, "message": message, "at": utcnow(), **extra}))


def get_status(conn: sqlite3.Connection) -> Optional[dict]:
    raw = get_setting(conn, STATUS_KEY)
    return json.loads(raw) if raw else None


# --- accounts --------------------------------------------------------------------------

def _account_for(conn: sqlite3.Connection, card: Card) -> int:
    key = f"paylife:{card.account_id}"
    row = conn.execute("SELECT id FROM accounts WHERE identification_hash=?", (key,)).fetchone()
    if row:
        conn.execute("UPDATE accounts SET uid=? WHERE id=?", (card.movements_account_id, row["id"]))
        return row["id"]
    # adopt a PayLife card the user created by hand (manual or file import), keep its history
    adopt = conn.execute(
        """SELECT id FROM accounts WHERE kind='card' AND source IN ('manual','import')
           AND identification_hash IS NULL AND (UPPER(name) LIKE '%PAYLIFE%' OR UPPER(patterns) LIKE '%PAYLIFE%')
           ORDER BY id LIMIT 1""").fetchone()
    if adopt:
        conn.execute("UPDATE accounts SET identification_hash=?, uid=?, source='paylife', institution=? WHERE id=?",
                     (key, card.movements_account_id, INSTITUTION, adopt["id"]))
        return adopt["id"]
    suffix = f" {card.card_number[-4:]}" if card.card_number and card.card_number[-4:].isdigit() else ""
    name = card.name if "paylife" in card.name.lower() else f"PayLife {card.name}"
    sort = conn.execute("SELECT COALESCE(MAX(sort), 0) + 1 FROM accounts").fetchone()[0]
    return conn.execute(
        """INSERT INTO accounts (identification_hash, uid, source, kind, name, institution, currency,
           patterns, sort, color_slot, created_at) VALUES (?,?,'paylife','card',?,?,?,'PAYLIFE',?,?,?)""",
        (key, card.movements_account_id, (name + suffix).strip(), INSTITUTION, card.currency, sort, sort - 1,
         utcnow())).lastrowid


# --- one run ---------------------------------------------------------------------------

@dataclass
class Result:
    status: str                     # ok | waiting | error | disabled
    new_count: int = 0
    cards: int = 0
    message: str = ""


def import_export(conn: sqlite3.Connection, account_id: int, data: bytes, invert: bool) -> int:
    """Import one CSV export into the account; returns the number of new transactions."""
    rows = importer.read_rows(data)
    if len(rows) < 2:
        return 0
    saved = conn.execute("SELECT mapping FROM import_mappings WHERE account_id=?", (account_id,)).fetchone()
    mapping = importer.Mapping.from_json(json.loads(saved[0])) if saved else importer.guess_mapping(rows)[0]
    mapping.invert = invert
    currency = conn.execute("SELECT currency FROM accounts WHERE id=?", (account_id,)).fetchone()[0]
    parsed = importer.parse_rows(rows, mapping, currency)
    result = upsert_transactions(conn, account_id, "import", parsed.txs)
    conn.execute("INSERT OR REPLACE INTO import_mappings (account_id, mapping) VALUES (?,?)",
                 (account_id, json.dumps(mapping.to_json())))
    return len(result.new_ids)


def run(conn: sqlite3.Connection, settings: Settings, today: Optional[date] = None,
        login_fn: Callable[..., str] = login,
        api_factory: Callable[[str], PayLifeApi] = lambda token: PayLifeApi(token, raw_transport())) -> Result:
    if not settings.enabled:
        return Result("disabled")
    today = today or date.today()
    set_status(conn, "running", "PayLife-Abruf läuft …")
    try:
        token = login_fn(settings.username, settings.password(), Path(settings.profile_dir),
                         timeout_s=settings.approval_timeout,
                         on_waiting=lambda: set_status(conn, "waiting", "Bitte in der PayLife-App freigeben."))
        api = api_factory(token)
        cards = api.cards()
        new = 0
        start = today - timedelta(days=settings.days)
        exports = [(card, api.export_csv(card.movements_account_id, start, today)) for card in cards]
        with transaction(conn):
            for card, data in exports:
                acc = _account_for(conn, card)
                new += import_export(conn, acc, data, settings.invert)
                if card.balance is not None:
                    store_balance(conn, acc, settings.balance_sign * to_minor(card.balance, card.currency),
                                  card.currency, "PORTAL", today)
        recompute(conn)
        set_status(conn, "ok", f"{new} neue Umsätze", new=new, cards=len(cards),
                   last_success=datetime.now(timezone.utc).replace(microsecond=0).isoformat())
        return Result("ok", new, len(cards))
    except ApprovalTimeout as exc:
        set_status(conn, "waiting_timeout", str(exc))
        return Result("waiting", message=str(exc))
    except (BankError, importer.ImportError_) as exc:
        log.warning("PayLife fetch failed: %s (%s)", type(exc).__name__, getattr(exc, "code", ""))
        set_status(conn, "error", str(exc))
        return Result("error", message=str(exc))
    except Exception as exc:  # browser crashed, page timeout, …: never leave the state on "running"
        log.warning("PayLife fetch failed unexpectedly: %s", type(exc).__name__)
        set_status(conn, "error", f"Unerwarteter Fehler ({type(exc).__name__}).")
        return Result("error", message=type(exc).__name__)
