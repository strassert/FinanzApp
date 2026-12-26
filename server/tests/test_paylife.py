"""PayLife portal fetch: API client against a fake transport, the run against a fake login."""

from datetime import date
from decimal import Decimal

import pytest

from finanzen import paylife_sync
from finanzen.bank import ApplicationError, BankError, BankUnavailable
from finanzen.bank.enablebanking import HttpResponse
from finanzen.bank.paylife import APP_ID, BANK_ID, ApprovalTimeout, Card, LoginFailed, PayLifeApi, find_cards
from finanzen.core.recompute import recompute
from finanzen.core.store import NewTx, create_manual_account, upsert_transactions

TODAY = date(2026, 12, 20)

SUMMARY = {"products": [
    {"type": "CREDIT_CARD", "accountId": "A1", "movementsAccountId": "M1", "productName": "PayLife Gold",
     "maskedCardNumber": "5412 75** **** 1234", "balance": 412.30, "currency": "EUR"},
    {"group": {"items": [{"accountId": "A1", "movementsAccountId": "M1"}]}},      # same card again
]}

CSV = ("Buchungsdatum;Transaktionsdatum;Beschreibung;Betrag;Währung\n"
       "18.12.2026;17.12.2026;BILLA DANKT 4711 SALZBURG;-23,40;EUR\n"
       "15.12.2026;14.12.2026;OEBB TICKET SHOP;-49,90;EUR\n"
       "10.12.2026;10.12.2026;ZAHLUNG ERHALTEN;380,00;EUR\n").encode("cp1252")


class FakeTransport:
    def __init__(self, routes):
        self.routes, self.calls = routes, []

    def __call__(self, req):
        self.calls.append(req)
        for suffix, resp in self.routes.items():
            if req.url.endswith(suffix):
                return resp
        return HttpResponse(404, None)


def csv_response(data=CSV):
    r = HttpResponse(200, None)
    r.content = data
    return r


def fake_api(summary=SUMMARY, csv=CSV):
    t = FakeTransport({"/channels/products/accounts/summary": HttpResponse(200, summary),
                       "/movements/account/M1/transactions/export": csv_response(csv)})
    return t, PayLifeApi("TOKEN", t)


# --- API client ------------------------------------------------------------------------

def test_find_cards_deduplicates_and_reads_fields():
    cards = find_cards(SUMMARY)
    assert cards == [Card("A1", "M1", "PayLife Gold", "EUR", Decimal("412.3"), "5412 75** **** 1234")]
    assert find_cards({"balance": {"amount": "1.5"}, "movementsAccountId": "X"})[0].balance == Decimal("1.5")


def test_headers_and_export_request():
    t, api = fake_api()
    assert [c.movements_account_id for c in api.cards()] == ["M1"]
    assert api.export_csv("M1", date(2026, 11, 15), TODAY) == CSV
    req = t.calls[-1]
    assert req.url == "https://api.bawagpsk.com/movements/account/M1/transactions/export"
    assert req.params == {"startDate": "2026-11-15", "endDate": "2026-12-20"}
    h = req.headers
    assert h["Authorization"] == "Bearer TOKEN"
    assert h["x-bawagpsk-app-id"] == APP_ID and h["x-bawagpsk-bank-identification"] == BANK_ID
    assert h["x-bawagpsk-business-channel"] == "DIGITAL"
    assert h["x-bawagpsk-correlation-id"] != t.calls[0].headers["x-bawagpsk-correlation-id"]


@pytest.mark.parametrize("status,error", [(401, ApplicationError), (403, ApplicationError),
                                          (503, BankUnavailable), (418, BankError)])
def test_api_errors(status, error):
    api = PayLifeApi("T", FakeTransport({"/summary": HttpResponse(status, None)}))
    with pytest.raises(error):
        api.cards()


def test_no_cards_is_an_error():
    with pytest.raises(BankError, match="Keine Karte"):
        PayLifeApi("T", FakeTransport({"/summary": HttpResponse(200, {"products": []})})).cards()


# --- a run ---------------------------------------------------------------------------------

@pytest.fixture
def settings(tmp_path):
    secret = tmp_path / "paylife.secret"
    secret.write_text("geheim\n")
    return paylife_sync.Settings(enabled=True, username="max", password_file=str(secret),
                                 profile_dir=str(tmp_path / "profile"))


def fake_login(calls, waiting=False, error=None):
    def login(username, password, profile_dir, timeout_s, on_waiting):
        calls.append((username, password))
        if waiting:
            on_waiting()
        if error:
            raise error
        return "TOKEN"
    return login


def run(conn, settings, **kw):
    calls = []
    login = kw.pop("login", None) or fake_login(calls)
    api = kw.pop("api", None) or fake_api()[1]
    return paylife_sync.run(conn, settings, TODAY, login_fn=login, api_factory=lambda token: api), calls


def card_rows(conn):
    return conn.execute("""SELECT t.description, t.amount_minor, d.role, c.name AS category
                           FROM transactions t JOIN tx_derived d ON d.tx_id=t.id
                           JOIN categories c ON c.id=d.category_id
                           JOIN accounts a ON a.id=t.account_id WHERE a.source='paylife'
                           ORDER BY t.booking_date""").fetchall()


def test_first_run_creates_card_and_imports(conn, settings):
    result, calls = run(conn, settings)
    assert (result.status, result.new_count, result.cards) == ("ok", 3, 1)
    assert calls == [("max", "geheim")]                          # password from the file, trimmed
    acc = conn.execute("SELECT * FROM accounts WHERE source='paylife'").fetchone()
    assert (acc["kind"], acc["patterns"], acc["institution"]) == ("card", "PAYLIFE", "PayLife")
    assert acc["name"] == "PayLife Gold 1234" and acc["identification_hash"] == "paylife:A1"
    rows = card_rows(conn)
    assert [(r["amount_minor"], r["category"]) for r in rows[1:]] == [(-4990, "Mobilität"), (-2340, "Lebensmittel")]
    bal = conn.execute("SELECT amount_minor, balance_type FROM balances WHERE account_id=?", (acc["id"],)).fetchone()
    assert tuple(bal) == (-41230, "PORTAL")                      # debt on the card is negative
    st = paylife_sync.get_status(conn)
    assert st["state"] == "ok" and st["new"] == 3 and st["last_success"]


def test_second_run_adds_nothing(conn, settings):
    run(conn, settings)
    result, _ = run(conn, settings)
    assert result.new_count == 0
    assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 3


def test_invert_setting(conn, settings):
    settings.invert = True
    run(conn, settings)
    assert sorted(r["amount_minor"] for r in card_rows(conn)) == [-38000, 2340, 4990]


def test_adopts_a_manual_paylife_account(conn, settings):
    manual = create_manual_account(conn, "PayLife", "card", patterns="PAYLIFE", source="import")
    run(conn, settings)
    acc = conn.execute("SELECT * FROM accounts WHERE source='paylife'").fetchone()
    assert acc["id"] == manual and acc["identification_hash"] == "paylife:A1"
    assert conn.execute("SELECT COUNT(*) FROM accounts WHERE kind='card'").fetchone()[0] == 1


def test_settlement_from_giro_becomes_a_transfer(conn, settings):
    giro = create_manual_account(conn, "Volksbank", "giro")
    upsert_transactions(conn, giro, "api", [NewTx(booking_date=date(2026, 12, 10), amount_minor=-38000,
                                                  currency="EUR", description="PAYLIFE ABRECHNUNG KARTE 1234")])
    recompute(conn)
    assert conn.execute("SELECT role FROM tx_derived").fetchone()[0] == "expense"   # before: one big expense
    run(conn, settings)
    roles = dict(conn.execute("""SELECT t.description, d.role FROM transactions t JOIN tx_derived d ON d.tx_id=t.id"""))
    assert roles["PAYLIFE ABRECHNUNG KARTE 1234"] == "transfer"
    assert roles["ZAHLUNG ERHALTEN"] == "transfer"


def test_waiting_for_approval_is_visible(conn, settings):
    seen = []

    def login(username, password, profile_dir, timeout_s, on_waiting):
        on_waiting()
        seen.append(paylife_sync.get_status(conn)["state"])
        raise ApprovalTimeout("Keine Freigabe", "APPROVAL_TIMEOUT")

    result, _ = run(conn, settings, login=login)
    assert seen == ["waiting"]
    assert result.status == "waiting" and paylife_sync.get_status(conn)["state"] == "waiting_timeout"


def test_errors_are_reported_and_keep_last_success(conn, settings):
    run(conn, settings)
    last = paylife_sync.get_status(conn)["last_success"]
    result, _ = run(conn, settings, login=fake_login([], error=LoginFailed("Passwort falsch", "LOGIN_ERROR")))
    st = paylife_sync.get_status(conn)
    assert result.status == "error" and st["state"] == "error" and "Passwort" in st["message"]
    assert st["last_success"] == last
    result, _ = run(conn, settings, login=fake_login([], error=RuntimeError("browser crashed")))
    assert result.status == "error" and paylife_sync.get_status(conn)["state"] == "error"


def test_missing_password_file(conn, settings, tmp_path):
    settings.password_file = str(tmp_path / "nope")
    result, _ = run(conn, settings)
    assert result.status == "error" and "Passwortdatei" in result.message


def test_disabled_does_nothing(conn, settings):
    settings.enabled = False
    assert paylife_sync.run(conn, settings, TODAY).status == "disabled"
    assert paylife_sync.get_status(conn) is None


def test_no_credentials_or_contents_in_logs(conn, settings, caplog):
    with caplog.at_level("DEBUG"):
        run(conn, settings)
        run(conn, settings, login=fake_login([], error=LoginFailed("x", "LOGIN_ERROR")))
    assert "geheim" not in caplog.text and "TOKEN" not in caplog.text and "BILLA" not in caplog.text
