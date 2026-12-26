"""PayLife credit card (not available via Enable Banking).

PayLife's customer portal (portal.paylife.at) is a web app on top of BAWAG's
API. This module does what the portal does:

1. Log in at the BAWAG login (Keycloak, realm "paylife-channels") in a
   headless Chromium with a persistent profile, so PayLife can recognise the
   device. If PayLife asks for approval in the PayLife app, wait for it.
   The access token is taken from the portal's own token response.
2. Call the API with that token: list the cards, download the transaction
   CSV export for a date range (the same file as "Export" in the portal).

ASSUMPTIONS – read from the portal's JavaScript (Dec 2026), not from
documentation. Check on the first real run (`finanzen paylife test`):
- API base https://api.bawagpsk.com, headers x-bawagpsk-* as below
- GET /channels/products/accounts/summary -> objects with "movementsAccountId"
- GET /movements/account/{movementsAccountId}/transactions/export
      ?startDate=YYYY-MM-DD&endDate=YYYY-MM-DD  -> CSV
- the portal logs out after 15 minutes idle: every run logs in again.

Nothing here logs credentials, tokens or transaction contents.
"""

from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Callable, Optional

from .enablebanking import HttpRequest, HttpResponse, Transport, requests_transport
from .provider import ApplicationError, AuthorizationFailed, BankError, BankUnavailable

PORTAL_URL = "https://portal.paylife.at/overview"
API_URL = "https://api.bawagpsk.com"
TOKEN_PATH = "/protocol/openid-connect/token"
APP_ID = "1bd9008f-639a-4bba-9eba-17c0e169df38"
BANK_ID = "0303"


class ApprovalTimeout(AuthorizationFailed):
    """PayLife asked for approval in the PayLife app and it did not come in time."""


class LoginFailed(AuthorizationFailed):
    """Wrong user name or password, or the login page changed."""


# --- API ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Card:
    account_id: str
    movements_account_id: str
    name: str
    currency: str
    balance: Optional[Decimal]            # as the portal shows it (major units)
    card_number: Optional[str]            # masked, as the portal shows it


def find_cards(data: Any) -> list[Card]:
    """Every object in the summary that has a movementsAccountId."""
    found: list[Card] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if node.get("movementsAccountId"):
                found.append(_card(node))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(data)
    seen, out = set(), []
    for c in found:
        if c.movements_account_id not in seen:
            seen.add(c.movements_account_id)
            out.append(c)
    return out


def _card(node: dict) -> Card:
    def first(*keys):
        for k in keys:
            v = node.get(k)
            if v not in (None, ""):
                return v
        return None

    balance = first("balance", "currentBalance", "availableBalance")
    if isinstance(balance, dict):
        balance = balance.get("amount", balance.get("value"))
    try:
        balance = Decimal(str(balance)) if balance is not None else None
    except InvalidOperation:
        balance = None
    currency = first("currency", "currencyCode") or "EUR"
    if isinstance(currency, dict):
        currency = currency.get("code") or "EUR"
    name = first("productName", "name", "description", "cardName", "cardTier") or "PayLife"
    number = first("maskedCardNumber", "cardNumber", "maskedPan")
    return Card(str(node.get("accountId") or node["movementsAccountId"]), str(node["movementsAccountId"]),
                str(name), str(currency), balance, str(number) if number else None)


class PayLifeApi:
    def __init__(self, access_token: str, transport: Optional[Transport] = None, base_url: str = API_URL):
        self._token = access_token
        self._send = transport or requests_transport(timeout=30)
        self._base = base_url.rstrip("/")

    def _headers(self) -> dict:
        return {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/json, text/csv, */*",
            "x-bawagpsk-correlation-id": str(uuid.uuid4()),
            "x-bawagpsk-business-channel": "DIGITAL",
            "x-bawagpsk-business-sub-channel": "INTERNETBANKING",
            "x-bawagpsk-language": "de",
            "x-bawagpsk-app-id": APP_ID,
            "x-bawagpsk-bank-identification": BANK_ID,
        }

    def _get(self, path: str, params: Optional[dict] = None) -> HttpResponse:
        resp = self._send(HttpRequest("GET", self._base + path, self._headers(), params))
        if resp.status in (401, 403):
            raise ApplicationError("PayLife hat die Anmeldung nicht akzeptiert.", str(resp.status))
        if resp.status >= 500:
            raise BankUnavailable("PayLife ist gerade nicht erreichbar.", str(resp.status))
        if resp.status >= 400:
            raise BankError(f"PayLife-Schnittstelle antwortet mit {resp.status}.", str(resp.status))
        return resp

    def cards(self) -> list[Card]:
        resp = self._get("/channels/products/accounts/summary")
        cards = find_cards(resp.json)
        if not cards:
            raise BankError("Keine Karte in der PayLife-Antwort gefunden (Format geändert?).", "NO_CARDS")
        return cards

    def export_csv(self, movements_account_id: str, start: date, end: date) -> bytes:
        resp = self._get(f"/movements/account/{movements_account_id}/transactions/export",
                         {"startDate": start.isoformat(), "endDate": end.isoformat()})
        return bytes(getattr(resp, "content", b"") or b"")


def raw_transport(timeout: float = 30.0) -> Transport:
    """Like requests_transport, but keeps the raw body (the export is CSV, not JSON)."""
    import requests

    http = requests.Session()

    def send(req: HttpRequest) -> HttpResponse:
        try:
            r = http.request(req.method, req.url, headers=req.headers, params=req.params, timeout=timeout)
        except requests.RequestException as exc:
            raise BankUnavailable(f"network error: {type(exc).__name__}") from exc
        resp = HttpResponse(r.status_code, None)
        if "json" in r.headers.get("Content-Type", ""):
            try:
                resp.json = r.json()
            except ValueError:
                pass
        resp.content = r.content          # type: ignore[attr-defined]
        return resp

    return send


# --- login --------------------------------------------------------------------------

def login(username: str, password: str, profile_dir: Path, timeout_s: int = 180,
          on_waiting: Callable[[], None] = lambda: None, portal_url: str = PORTAL_URL) -> str:
    """Log in like a person in the portal; return the access token.

    `on_waiting` is called once when the login form is done but no token came
    yet – that is when PayLife waits for approval in the PayLife app.
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise ApplicationError("Playwright fehlt (deploy/install-paylife.sh).", "NO_PLAYWRIGHT") from exc

    tokens: list[str] = []

    def on_response(resp) -> None:
        if TOKEN_PATH in resp.url and resp.request.method == "POST" and resp.ok:
            try:
                token = resp.json().get("access_token")
            except Exception:
                token = None
            if token:
                tokens.append(token)

    profile_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            str(profile_dir), headless=True, locale="de-AT", timezone_id="Europe/Vienna",
            chromium_sandbox=False, args=["--disable-dev-shm-usage"],
            executable_path=os.environ.get("FINANZEN_CHROMIUM") or None)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.on("response", on_response)
            page.goto(portal_url, wait_until="domcontentloaded", timeout=60_000)
            deadline = time.monotonic() + timeout_s
            submitted = waited = False
            while time.monotonic() < deadline:
                if tokens:
                    return tokens[-1]
                pwd = page.locator("input[type=password]")
                if not submitted and pwd.count() and pwd.first.is_visible():
                    user = page.locator("input[name=username], #username, input[type=email], "
                                        "input[autocomplete=username]")
                    if user.count():
                        user.first.fill(username)
                    pwd.first.fill(password)
                    button = page.locator("#kc-login, button[type=submit], input[type=submit]")
                    if button.count():
                        button.first.click()
                    else:
                        pwd.first.press("Enter")
                    submitted = True
                    page.wait_for_timeout(1500)
                    continue
                if submitted:
                    error = page.locator(".kc-feedback-text, .alert-error, #input-error, [role=alert]")
                    if error.count() and error.first.is_visible() and page.locator("input[type=password]").count():
                        raise LoginFailed("PayLife meldet einen Fehler beim Login (Benutzername/Passwort?).",
                                          "LOGIN_ERROR")
                    if not waited and not tokens:
                        waited = True
                        on_waiting()
                page.wait_for_timeout(1000)
            if tokens:
                return tokens[-1]
            raise (ApprovalTimeout("Keine Freigabe in der PayLife-App innerhalb der Wartezeit.", "APPROVAL_TIMEOUT")
                   if submitted else LoginFailed("Login-Seite nicht erkannt (Portal geändert?).", "NO_FORM"))
        finally:
            ctx.close()
