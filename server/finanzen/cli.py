"""Command line: python -m finanzen <command>.

serve                     run the HTTP server (waitress)
demo [--out PATH]         build the demo database
check                     check key, application and redirect URL
token create|list|revoke  manage API tokens
pair [--name NAME]        create an app token and print the pairing link + QR code
sync                      fetch all connections (used by the systemd timer)
paylife test|sync         PayLife card via its portal: test shows what would be imported
fx                        update ECB rates
quotes                    update security prices and depot values
backup [--dir D]          encrypted backup (age, public key only), keeps 14
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date
from pathlib import Path
from typing import Optional

from . import __version__
from .config import Config, load


def _provider(cfg: Config):
    if cfg.bank == "fake":
        from .demo import make_fake
        fake, provider, _clock = make_fake(date.today(), auth_base=cfg.public_url.rstrip("/") + "/fake-bank")
        return provider, fake
    from .bank.enablebanking import EnableBankingProvider
    key = Path(cfg.private_key_path).read_bytes()
    return EnableBankingProvider(cfg.application_id, key), None


def cmd_serve(cfg: Config, args) -> int:
    from waitress import serve
    from .api import create_app
    provider = fake = None
    if not cfg.demo:
        try:
            provider, fake = _provider(cfg)
        except FileNotFoundError as exc:
            # Serve the app anyway; bank routes answer 503 until the key exists.
            print(f"Warnung: kein Bankzugang ({exc.filename} fehlt) – siehe README, Enable Banking",
                  file=sys.stderr)
    app = create_app(cfg, provider=provider)
    if fake is not None:
        from flask import redirect, request

        @app.get("/fake-bank/authorize")
        def fake_authorize():  # the "bank" approves immediately (development only)
            return redirect(fake.approve(request.url.replace(request.host_url.rstrip("/") + "/fake-bank",
                                                             fake.auth_base)))
    logging.getLogger("waitress").setLevel(logging.WARNING)
    print(f"Finanzen {__version__} on http://{cfg.host}:{cfg.port}"
          f"{' (Demo, nur lesend)' if cfg.demo else ''}")
    serve(app, host=cfg.host, port=cfg.port, threads=4)
    return 0


def cmd_demo(cfg: Config, args) -> int:
    from .demo import build_demo_db
    path = build_demo_db(args.out, date.fromisoformat(args.today) if args.today else None)
    print(f"Demo-Datenbank: {path}")
    return 0


def _conn(cfg: Config):
    from .core.db import connect
    return connect(cfg.db_path)


def cmd_token(cfg: Config, args) -> int:
    from .auth import create_token, list_tokens, revoke_token
    conn = _conn(cfg)
    if args.action == "create":
        print(create_token(conn, args.name, args.scope))
    elif args.action == "list":
        for t in list_tokens(conn):
            state = "widerrufen" if t["revoked_at"] else "aktiv"
            print(f"{t['id']:>3}  {t['scope']:<5} {state:<11} {t['name']}  zuletzt: {t['last_used_at'] or '-'}")
    elif args.action == "revoke":
        print("widerrufen" if revoke_token(conn, args.id) else "nicht gefunden")
    return 0


def cmd_pair(cfg: Config, args) -> int:
    from .auth import create_token
    if not cfg.public_url:
        print("public_url fehlt in der Konfiguration.", file=sys.stderr)
        return 1
    token = create_token(_conn(cfg), args.name, "app")
    link = f"{cfg.public_url.rstrip('/')}/#/koppeln/{token}"
    print("Kopplungslink – in der App vom Home-Bildschirm einfügen (oder QR-Code scannen):\n")
    print(link + "\n")
    try:
        import qrcode  # optional
        qr = qrcode.QRCode(border=1)
        qr.add_data(link)
        qr.print_ascii(invert=True)
    except ImportError:
        print("(QR-Code: pip install qrcode)")
    return 0


def cmd_sync(cfg: Config, args) -> int:
    from . import sync
    from .core import fx
    conn = _conn(cfg)
    provider, _ = _provider(cfg)
    try:
        fx.update_rates(conn, _http_get)
    except Exception as exc:  # rates are optional for a sync
        logging.warning("ECB rates not updated: %s", type(exc).__name__)
    _update_quotes(cfg, conn)
    results = sync.sync_all(conn, provider, trigger="schedule")
    for r in results:
        print(f"connection {r.connection_id}: {r.status} ({r.new_count} neu) {r.message}")
    paylife_ok = _paylife(cfg, conn)
    _categorize(cfg, conn)
    return 0 if paylife_ok and all(r.status in ("ok", "skipped", "expired") for r in results) else 2


def _paylife(cfg: Config, conn) -> bool:
    from . import paylife_sync
    settings = paylife_sync.Settings.from_config(cfg.paylife)
    if not settings.enabled:
        return True
    r = paylife_sync.run(conn, settings)
    print(f"PayLife: {r.status} ({r.new_count} neu, {r.cards} Karten) {r.message}")
    return r.status in ("ok", "waiting")


def cmd_paylife(cfg: Config, args) -> int:
    """sync: fetch now. test: log in and show what would be imported, change nothing."""
    from datetime import timedelta
    from pathlib import Path

    from . import paylife_sync
    from .bank.paylife import PayLifeApi, login, raw_transport
    from .core import importer
    settings = paylife_sync.Settings.from_config(cfg.paylife)
    if args.action == "sync":
        settings.enabled = True
        return 0 if _paylife(cfg, _conn(cfg)) else 2
    print("Anmeldung bei PayLife … (falls nötig: in der PayLife-App freigeben)")
    token = login(settings.username, settings.password(), Path(settings.profile_dir),
                  timeout_s=settings.approval_timeout,
                  on_waiting=lambda: print("Warte auf Freigabe in der PayLife-App …"))
    api = PayLifeApi(token, raw_transport())
    today = date.today()
    for card in api.cards():
        balance = "-" if card.balance is None else f"{card.balance} {card.currency}"
        print(f"\nKarte: {card.name} {card.card_number or ''}  Saldo laut Portal: {balance}")
        data = api.export_csv(card.movements_account_id, today - timedelta(days=settings.days), today)
        rows = importer.read_rows(data)
        if len(rows) < 2:
            print("  (keine Umsätze im Zeitraum)")
            continue
        mapping, _ = importer.guess_mapping(rows)
        print("  Spalten:", " | ".join(rows[mapping.header_row]))
        mapping.invert = settings.invert
        parsed = importer.parse_rows(rows, mapping, card.currency)
        for t in parsed.txs[:5]:
            print(f"  {t.booking_date}  {t.amount_minor / 100:>10.2f} {t.currency}  {t.counterparty or ''} {t.description}")
        print(f"  … {len(parsed.txs)} Umsätze erkannt. Käufe müssen NEGATIV sein, sonst invert = true setzen.")
    return 0


def _http_get(url: str) -> bytes:
    import requests
    resp = requests.get(url, timeout=60, headers={"User-Agent": f"Mozilla/5.0 (finanzen {__version__})"})
    resp.raise_for_status()
    return resp.content


def _update_quotes(cfg: Config, conn) -> Optional[int]:
    from .core import depot
    try:
        return depot.update_quotes(conn, cfg.quotes, _http_get, date.today())
    except Exception as exc:  # quotes are optional; the last known price stays
        logging.warning("quotes not updated: %s", type(exc).__name__)
        return None


def cmd_quotes(cfg: Config, args) -> int:
    stored = _update_quotes(cfg, _conn(cfg))
    if stored is None:
        return 2
    print(f"{stored} Kurse gespeichert")
    return 0


def _categorize(cfg: Config, conn) -> Optional[int]:
    """KI stage B after new data; recomputes when the model categorised something."""
    from .core import ai
    from .core.recompute import recompute
    found = ai.run_safely(conn, cfg.anthropic_key_path, cfg.ai_model)
    if found:
        recompute(conn)
    return found


def cmd_categorize(cfg: Config, args) -> int:
    from .core import ai
    if ai.client_from_key_file(cfg.anthropic_key_path) is None:
        print(f"Kein API-Schlüssel: {cfg.anthropic_key_path}", file=sys.stderr)
        return 1
    found = _categorize(cfg, _conn(cfg))
    if found is None:
        print("Sprachmodell nicht erreichbar oder Fehler (siehe Log).", file=sys.stderr)
        return 2
    print(f"{found} Händler vom Sprachmodell eingeordnet")
    return 0


def cmd_fx(cfg: Config, args) -> int:
    from .core import fx
    from .core.recompute import recompute
    conn = _conn(cfg)
    print(f"{fx.update_rates(conn, _http_get)} Kurse gespeichert")
    recompute(conn)
    return 0


def cmd_check(cfg: Config, args) -> int:
    ok = True

    def report(good: bool, text: str) -> None:
        nonlocal ok
        ok = ok and good
        print(("OK    " if good else "FEHLT ") + text)

    report(bool(cfg.public_url.startswith("https://")), f"public_url (HTTPS): {cfg.public_url or '-'}")
    ai_key = Path(cfg.anthropic_key_path)
    if ai_key.is_file():
        mode = ai_key.stat().st_mode & 0o777
        report(mode & 0o077 == 0, f"KI-Schlüssel {ai_key}, Rechte 600 (ist {oct(mode)})")
    else:
        print(f"INFO  kein KI-Schlüssel ({ai_key}): Sprachmodell aus")
    if cfg.bank == "fake":
        report(True, "Bank: Fake (Entwicklung)")
        return 0
    key = Path(cfg.private_key_path)
    report(key.is_file(), f"privater Schlüssel: {key}")
    if key.is_file():
        mode = key.stat().st_mode & 0o777
        report(mode & 0o077 == 0, f"Schlüsselrechte 600 (ist {oct(mode)})")
    report(bool(cfg.application_id), "application_id gesetzt")
    if ok:
        from .bank import BankError
        provider, _ = _provider(cfg)
        try:
            app_info = provider.application()
            report(True, f"Application erreichbar: {app_info.get('name', '?')}")
            report(bool(app_info.get("active", True)), "Application aktiv (Production, Konten verknüpft)")
            urls = app_info.get("redirect_urls") or []
            report(cfg.redirect_url in urls, f"Redirect-URL registriert: {cfg.redirect_url}")
        except BankError as exc:
            report(False, f"Enable Banking: {type(exc).__name__} {exc.code or ''}")
    return 0 if ok else 1


def cmd_backup(cfg: Config, args) -> int:
    """Consistent SQLite copy -> gzip -> age (public key only) -> backup dir; keep N."""
    import gzip
    import shutil
    import sqlite3
    import subprocess
    import tempfile
    from datetime import datetime

    target = Path(args.dir or cfg.backup_dir)
    recipients = cfg.backup_recipient_file
    if not target.is_dir():
        print(f"Backup-Ziel fehlt oder ist nicht eingehängt: {target}", file=sys.stderr)
        return 1
    if not Path(recipients).is_file():
        print(f"Öffentlicher age-Schlüssel fehlt: {recipients}", file=sys.stderr)
        return 1
    if shutil.which("age") is None:
        print("age ist nicht installiert (apt install age).", file=sys.stderr)
        return 1
    stamp = datetime.now().strftime("%Y%m%d-%H%M")
    final = target / f"finanzen-{stamp}.db.gz.age"
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "finanzen.db"
        src = sqlite3.connect(cfg.db_path)
        dst = sqlite3.connect(copy)
        src.backup(dst)
        dst.close()
        src.close()
        packed = Path(tmp) / "finanzen.db.gz"
        with open(copy, "rb") as fi, gzip.open(packed, "wb") as fo:
            shutil.copyfileobj(fi, fo)
        partial = final.with_suffix(".partial")
        subprocess.run(["age", "--encrypt", "-R", recipients, "-o", str(partial), str(packed)], check=True)
        partial.rename(final)
    backups = sorted(target.glob("finanzen-*.db.gz.age"))
    for old in backups[:-args.keep]:
        old.unlink()
    print(f"Backup: {final} ({final.stat().st_size // 1024} KB), {min(len(backups), args.keep)} behalten")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="finanzen", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--config", type=Path, help="Pfad zur config.toml")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("serve")
    p = sub.add_parser("demo")
    p.add_argument("--out", default="demo.db")
    p.add_argument("--today", help="Stichtag JJJJ-MM-TT (Standard: heute)")
    sub.add_parser("check")
    p = sub.add_parser("token")
    p.add_argument("action", choices=["create", "list", "revoke"])
    p.add_argument("--name", default="iPhone")
    p.add_argument("--scope", default="app", choices=["app", "home", "wallet"])
    p.add_argument("--id", type=int)
    p = sub.add_parser("pair")
    p.add_argument("--name", default="iPhone")
    sub.add_parser("sync")
    sub.add_parser("fx")
    sub.add_parser("quotes")
    sub.add_parser("categorize")
    p = sub.add_parser("paylife")
    p.add_argument("action", choices=["test", "sync"])
    p = sub.add_parser("backup")
    p.add_argument("--dir", help="Zielverzeichnis (Standard: backup_dir aus der Konfiguration)")
    p.add_argument("--keep", type=int, default=14)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    cfg = load(args.config)
    handler = {"serve": cmd_serve, "demo": cmd_demo, "check": cmd_check, "token": cmd_token,
               "pair": cmd_pair, "sync": cmd_sync, "fx": cmd_fx, "quotes": cmd_quotes, "backup": cmd_backup,
               "categorize": cmd_categorize, "paylife": cmd_paylife}[args.command]
    return handler(cfg, args)
