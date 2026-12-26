import io
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlparse

import pytest

from finanzen.api import create_app
from finanzen.auth import create_token, revoke_token
from finanzen.bank.fake_scenario import VOLKSBANK
from finanzen.config import Config

from .helpers import one


@pytest.fixture
def cfg(tmp_path):
    return Config(db_path=":memory:", public_url="https://finanzen.example.ts.net",
                  static_dir=str(tmp_path))


@pytest.fixture
def client(cfg, conn, linked, provider, clock):
    app = create_app(cfg, conn=conn, provider=provider, now=clock)
    token = create_token(conn, "test")
    c = app.test_client()
    c.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {token}"
    c.token = token
    return c


def test_requires_token(cfg, conn, linked, provider, clock):
    c = create_app(cfg, conn=conn, provider=provider, now=clock).test_client()
    assert c.get("/api/overview").status_code == 401
    assert c.get("/api/overview", headers={"Authorization": "Bearer nope"}).status_code == 401


def test_revoked_token_is_rejected(client, conn):
    token_id = conn.execute("SELECT id FROM api_tokens").fetchone()[0]
    revoke_token(conn, token_id)
    assert client.get("/api/status").status_code == 401


def test_home_token_sees_only_home(cfg, conn, linked, provider, clock):
    c = create_app(cfg, conn=conn, provider=provider, now=clock).test_client()
    token = create_token(conn, "ha", "home")
    assert c.get("/api/transactions", headers={"Authorization": f"Bearer {token}"}).status_code == 403


def test_overview(client):
    r = client.get("/api/overview")
    assert r.status_code == 200
    data = r.get_json()
    assert data["period"]["label"] == "September 2026"
    assert data["spent"] > 0 and len(data["trend"]) == 12
    assert all("•••• " in a["iban"] for a in data["accounts"] if a["iban"])   # never a full IBAN


def test_no_full_iban_anywhere(client, conn):
    ibans = [r[0] for r in conn.execute("SELECT iban FROM accounts WHERE iban IS NOT NULL")]
    ibans += [r[0] for r in conn.execute("SELECT counterparty_iban FROM transactions WHERE counterparty_iban IS NOT NULL")]
    for url in ("/api/overview", "/api/accounts", "/api/transactions?limit=500&from=2000-01-01",
                "/api/suggestions"):
        text = client.get(url).get_data(as_text=True)
        assert not any(iban in text for iban in ibans), url


def test_transactions_filter_and_budget(client):
    data = client.get("/api/transactions").get_json()
    assert data["budget"]["period"]["label"] == "September 2026"
    assert data["total"] == len(data["items"]) or data["total"] > 100
    found = client.get("/api/transactions?q=MIETE&from=2000-01-01").get_json()
    assert found["total"] >= 6 and all("MIETE" in t["description"] for t in found["items"])


def test_set_category_note_and_rule(client, conn):
    tx_id = conn.execute("SELECT id FROM transactions WHERE description LIKE 'BILLA%' LIMIT 1").fetchone()[0]
    cat_id = conn.execute("SELECT id FROM categories WHERE name='Freizeit'").fetchone()[0]
    r = client.patch(f"/api/transactions/{tx_id}", json={"category_id": cat_id, "note": " Party ",
                                                        "rule_pattern": "BILLA"})
    assert r.status_code == 200
    data = r.get_json()
    assert data["category"]["name"] == "Freizeit" and data["category"]["source"] == "user"
    assert data["note"] == "Party"
    other = conn.execute("""SELECT c.name FROM transactions t JOIN tx_derived d ON d.tx_id=t.id
                            JOIN categories c ON c.id=d.category_id
                            WHERE t.description LIKE 'BILLA%' AND t.id != ? LIMIT 1""", (tx_id,)).fetchone()[0]
    assert other == "Freizeit"   # via the new rule


def test_suggestion_confirm(client, conn):
    items = client.get("/api/suggestions").get_json()["items"]
    s = items[0]
    r = client.post("/api/suggestions", json={"kind": s["kind"], "a_id": s["a"]["id"],
                                              "b_id": s["b"]["id"], "decision": "confirmed"})
    assert r.status_code == 200
    assert client.get(f"/api/transactions/{s['a']['id']}").get_json()["role"] == "transfer"
    assert client.post("/api/suggestions", json={"kind": "x"}).status_code == 400


def test_manual_depot_account_and_balance(client):
    r = client.post("/api/accounts", json={"name": "flatex Depot", "kind": "depot", "patterns": "WP-KAUF"})
    aid = r.get_json()["id"]
    assert client.post(f"/api/accounts/{aid}/balance", json={"amount": 1500000}).status_code == 200
    assert client.post(f"/api/accounts/{aid}/balance", json={"amount": "15000"}).status_code == 400
    acc = next(a for a in client.get("/api/accounts").get_json()["items"] if a["id"] == aid)
    assert acc["balance_eur"] == 1500000


def test_consent_via_callback(cfg, conn, scenario, provider, fake, clock):
    app = create_app(cfg, conn=conn, provider=provider, now=clock)
    c = app.test_client()
    token = create_token(conn, "t")
    r = c.post("/api/connections", json={"institution": VOLKSBANK},
               headers={"Authorization": f"Bearer {token}"})
    url = r.get_json()["url"]
    redirect = urlparse(fake.approve(url))
    assert redirect.path == "/connect/callback"
    page = c.get(f"/connect/callback?{redirect.query}")
    assert page.status_code == 200 and "Bank verbunden" in page.get_data(as_text=True)
    again = c.get(f"/connect/callback?{redirect.query}")
    assert again.status_code == 400
    denied = c.get("/connect/callback?error=access_denied&state=x")
    assert denied.status_code == 400


def test_status_warns_before_expiry(client, clock):
    clock.advance(days=170)
    warnings = client.get("/api/status").get_json()["warnings"]
    assert any(w["kind"] == "expiring" and w["days_left"] <= 14 for w in warnings)


def test_user_sync(client):
    r = client.post("/api/sync", headers={"X-Forwarded-For": "100.101.1.2", "User-Agent": "iPhone"})
    assert r.status_code == 200
    assert {x["status"] for x in r.get_json()["results"]} == {"ok"}


def test_demo_is_read_only(cfg, conn, linked, clock):
    cfg.demo = True
    c = create_app(cfg, conn=conn, provider=None, now=clock).test_client()
    assert c.get("/api/overview").status_code == 200         # no token needed
    r = c.patch("/api/transactions/1", json={"note": "x"})
    assert r.status_code == 403 and "Demo" in r.get_json()["error"]


def test_explore_and_networth(client):
    data = client.get("/api/explore").get_json()
    assert data["sankey"]["nodes"] and len(data["timeline"]) >= 6
    points = client.get("/api/networth?range=3M").get_json()["points"]
    assert len(points) > 30


def test_static_fallback_without_build(client):
    r = client.get("/")
    assert r.status_code == 503


def test_wallet_token_can_only_post_wallet(cfg, conn, linked, provider, clock):
    c = create_app(cfg, conn=conn, provider=provider, now=clock).test_client()
    token = create_token(conn, "shortcut", "wallet")
    h = {"Authorization": f"Bearer {token}"}
    r = c.post("/api/wallet", json={"amount": "3,20 €", "merchant": "Bäckerei", "card": "PayLife Classic"}, headers=h)
    assert r.status_code == 201 and r.get_json()["status"] == "recorded"
    assert c.get("/api/overview", headers=h).status_code == 403
    assert c.get("/api/wallet", headers=h).status_code == 403


def test_unassigned_wallet_event_can_be_assigned(client, conn):
    r = client.post("/api/wallet", json={"amount": "4,00", "merchant": "Kiosk", "card": "Meine Karte"}).get_json()
    assert r["status"] == "unassigned"
    card = conn.execute("SELECT id FROM accounts WHERE institution='PayLife'").fetchone()[0]
    assert client.post(f"/api/wallet/{r['id']}/assign", json={"account_id": card, "remember": True}).status_code == 200
    assert "Meine Karte" in conn.execute("SELECT patterns FROM accounts WHERE id=?", (card,)).fetchone()[0]
    r2 = client.post("/api/wallet", json={"amount": "2,00", "merchant": "Kiosk", "card": "Meine Karte"}).get_json()
    assert r2["status"] == "recorded"


def test_import_endpoints(client, conn):
    aid = client.post("/api/accounts", json={"name": "Alte Karte", "kind": "card"}).get_json()["id"]
    data = b"Datum;Text;Betrag\n01.09.2026;BILLA;-10,00\n"
    prev = client.post("/api/import/preview", data={"account_id": str(aid), "file": (io.BytesIO(data), "x.csv")},
                       content_type="multipart/form-data")
    assert prev.status_code == 200 and prev.get_json()["count"] == 1
    import json as _json
    r = client.post("/api/import", data={"account_id": str(aid), "mapping": _json.dumps(prev.get_json()["mapping"]),
                                         "file": (io.BytesIO(data), "x.csv")}, content_type="multipart/form-data")
    assert r.status_code == 200 and r.get_json()["new"] == 1
    pdf = client.post("/api/import/preview", data={"account_id": str(aid), "file": (io.BytesIO(b"%PDF-1.4"), "a.pdf")},
                      content_type="multipart/form-data")
    assert pdf.status_code == 422 and "CSV" in pdf.get_json()["error"]


def test_recurring_list_and_reject(client):
    data = client.get("/api/recurring").get_json()
    rent = next(i for i in data["items"] if i["name"] == "Hausverwaltung Sonnenhof")
    r = client.post("/api/recurring/decision", json={"key": rent["key"], "decision": "rejected"})
    assert r.status_code == 200
    assert rent["key"] in {i["key"] for i in r.get_json()["rejected"]}
    assert client.post("/api/recurring/decision", json={"key": rent["key"], "decision": "x"}).status_code == 400


def test_forecast(client):
    data = client.get("/api/forecast").get_json()
    assert data["until"] >= data["today"]
    assert data["forecast"] == sum(a["forecast"] for a in data["accounts"])


def test_periods_include_month_opened_by_salary(client, conn):
    conn.execute("""UPDATE tx_derived SET budget_date='2026-10-01'
                    WHERE tx_id=(SELECT MAX(id) FROM transactions)""")
    data = client.get("/api/periods").get_json()
    assert data["current"]["key"] == "2026-09"
    assert data["items"][0]["key"] == "2026-10"


def test_review_flow(client, conn):
    from finanzen.core.categories import ids_by_name
    kino = [r for r in conn.execute("SELECT id FROM transactions WHERE description LIKE 'KINO CITYPLEXX%'")]
    client.patch(f"/api/transactions/{kino[0][0]}", json={"category_id": ids_by_name(conn)["Shopping"]})
    assert client.get("/api/status").get_json()["review"] >= 1
    [item] = [i for i in client.get("/api/review").get_json()["items"] if "CITYPLEXX" in i["name"]]
    r = client.post("/api/review", json={"key": item["key"], "category_id": item["category"]["id"]})
    assert r.status_code == 200 and item["key"] not in {i["key"] for i in r.get_json()["items"]}
    assert client.post("/api/review", json={"key": item["key"], "category_id": "x"}).status_code == 400


def test_amazon_import_items_and_decisions(client, conn):
    from datetime import date as _date

    from finanzen.core.store import NewTx, upsert_transactions
    from .test_orders import CSV
    giro = conn.execute("SELECT id FROM accounts WHERE institution='Volksbank Salzburg'").fetchone()[0]
    for ref, day in (("AMZ-1", "2026-09-11"), ("AMZ-2", "2026-09-12")):
        upsert_transactions(conn, giro, "api", [NewTx(booking_date=_date.fromisoformat(day), amount_minor=-2149,
                                                      currency="EUR", description="AMZN Mktp DE*1A2B3C", ext_ref=ref)])
    r = client.post("/api/import/amazon", data={"file": (io.BytesIO(CSV.encode()), "orders.csv")},
                    content_type="multipart/form-data")
    body = r.get_json()
    assert r.status_code == 200 and body["new"] == 5 and body["suggested"] == 1
    sugg = client.get("/api/suggestions").get_json()["orders"][0]
    assert len(sugg["items"]) == 2
    assert client.post("/api/suggestions/order", json={"shipment_key": sugg["shipment_key"], "tx_id": sugg["tx"]["id"],
                                                       "decision": "confirmed"}).status_code == 200
    detail = client.get(f"/api/transactions/{sugg['tx']['id']}").get_json()
    assert [i["name"] for i in detail["items"]] == ["USB-C Kabel 2m", "Bio Kaffee 500g"]
    cat = conn.execute("SELECT id FROM categories WHERE name='Lebensmittel'").fetchone()[0]
    coffee = detail["items"][1]["id"]
    assert client.patch(f"/api/order-items/{coffee}", json={"category_id": cat, "rule_pattern": "KAFFEE"}).status_code == 200
    detail = client.get(f"/api/transactions/{sugg['tx']['id']}").get_json()
    assert detail["items"][1]["category_name"] == "Lebensmittel"
    bad = client.post("/api/import/amazon", data={"file": (io.BytesIO(b"x;y\n1;2\n"), "a.csv")},
                      content_type="multipart/form-data")
    assert bad.status_code == 422


def test_summary(client):
    data = client.get("/api/summary").get_json()
    assert {"balance", "lines", "available", "net_worth", "salary"} <= set(data)
    assert data["available"] == data["balance"] + sum(l["amount"] for l in data["lines"])


def test_paylife_endpoints(cfg, conn, linked, provider, clock):
    calls = []
    cfg.paylife = {"enabled": True}
    app = create_app(cfg, conn=conn, provider=provider, now=clock)
    lock = app.config["PAYLIFE_LOCK"]
    app.config["PAYLIFE_RUNNER"] = lambda: calls.append("run")      # stays "running": lock not released
    c = app.test_client()
    c.environ_base["HTTP_AUTHORIZATION"] = f"Bearer {create_token(conn, 't')}"
    assert c.get("/api/status").get_json()["paylife"]["state"] == "never"
    r = c.post("/api/paylife/sync")
    assert r.status_code == 202 and r.get_json()["paylife"] == "started" and calls == ["run"]
    assert c.post("/api/paylife/sync").get_json()["paylife"] == "running"   # no second login in parallel
    lock.release()
    from finanzen import paylife_sync
    paylife_sync.set_status(conn, "waiting", "Bitte in der PayLife-App freigeben.")
    assert c.get("/api/status").get_json()["paylife"]["state"] == "waiting"
    sync = c.post("/api/sync", headers={"X-Forwarded-For": "192.0.2.1"}).get_json()
    assert sync["paylife"] == "started"                                # "Jetzt aktualisieren" also fetches PayLife


def test_paylife_not_configured(client):
    assert client.post("/api/paylife/sync").status_code == 404
    assert client.get("/api/status").get_json()["paylife"] is None
    assert client.post("/api/sync").get_json()["paylife"] is None
