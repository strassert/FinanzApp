"""The browser login against a local imitation of the portal + Keycloak login.

Checks the flow logic (fill the form, wait for app approval, catch the token,
remember the device) in a real headless Chromium. The real PayLife pages may
differ; `finanzen paylife test` checks those on the server.
"""

import threading
import time

import pytest

playwright = pytest.importorskip("playwright.sync_api")

from flask import Flask, make_response, redirect, request  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from finanzen.bank.paylife import ApprovalTimeout, LoginFailed, login  # noqa: E402

PORTAL = """<!doctype html><title>SecureWebPortal</title><p>Übersicht</p>
<script>fetch('/auth/realms/paylife-channels/protocol/openid-connect/token',
  {method:'POST', body:'grant_type=authorization_code'})</script>"""

LOGIN = """<!doctype html><title>Anmelden</title>{error}
<form method=post action=/login><input name=username id=username><input type=password name=password>
<button id=kc-login type=submit>Anmelden</button></form>"""

WAIT = """<!doctype html><title>Freigabe</title><p>Bitte in der PayLife App freigeben</p>
<script>setInterval(async () => {{ const r = await fetch('/approved'); if ((await r.text()) === 'yes')
  location.href = '/overview'; }}, 300)</script>"""


@pytest.fixture(scope="module", autouse=True)
def browser_available():
    """Skip (not fail) where no matching Chromium is installed; FINANZEN_CHROMIUM picks one."""
    import os
    from playwright.sync_api import Error, sync_playwright
    try:
        with sync_playwright() as pw:
            pw.chromium.launch(executable_path=os.environ.get("FINANZEN_CHROMIUM") or None).close()
    except Error as exc:
        pytest.skip(f"no Chromium for Playwright: {str(exc).splitlines()[0][:120]}")


@pytest.fixture
def portal():
    state = {"need_approval": False, "approved": False, "logins": 0}
    app = Flask("fake-portal")

    @app.get("/overview")
    def overview():
        if request.cookies.get("sso") == "ok":
            return PORTAL
        return redirect("/login")

    @app.get("/login")
    def login_page():
        return LOGIN.format(error="")

    @app.post("/login")
    def login_post():
        if request.form.get("username") != "max" or request.form.get("password") != "geheim":
            return LOGIN.format(error='<span class="kc-feedback-text">Ungültiger Benutzername oder Passwort.</span>')
        state["logins"] += 1
        if state["need_approval"]:
            return WAIT
        resp = make_response(redirect("/overview"))
        resp.set_cookie("sso", "ok", max_age=3600)
        return resp

    @app.get("/approved")
    def approved():
        resp = make_response("yes" if state["approved"] else "no")
        if state["approved"]:
            resp.set_cookie("sso", "ok", max_age=3600)
        return resp

    @app.post("/auth/realms/paylife-channels/protocol/openid-connect/token")
    def token():
        return {"access_token": "ACCESS-123", "refresh_token": "R", "expires_in": 300}

    server = make_server("127.0.0.1", 0, app, threaded=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    state["url"] = f"http://127.0.0.1:{server.server_port}/overview"
    yield state
    server.shutdown()


def do_login(portal, profile, password="geheim", timeout=20):
    waits = []
    token = login("max", password, profile, timeout_s=timeout, on_waiting=lambda: waits.append(1),
                  portal_url=portal["url"])
    return token, waits


def test_fills_the_form_and_catches_the_token(portal, tmp_path):
    token, waits = do_login(portal, tmp_path / "p")
    assert token == "ACCESS-123" and portal["logins"] == 1


def test_known_device_needs_no_form(portal, tmp_path):
    do_login(portal, tmp_path / "p")
    token, waits = do_login(portal, tmp_path / "p")           # same profile: cookie kept
    assert token == "ACCESS-123" and portal["logins"] == 1 and waits == []


def test_waits_for_app_approval(portal, tmp_path):
    portal["need_approval"] = True
    threading.Timer(3, lambda: portal.update(approved=True)).start()
    t0 = time.monotonic()
    token, waits = do_login(portal, tmp_path / "p")
    assert token == "ACCESS-123" and waits == [1] and time.monotonic() - t0 >= 3


def test_wrong_password(portal, tmp_path):
    with pytest.raises(LoginFailed):
        do_login(portal, tmp_path / "p", password="falsch")


def test_no_approval_times_out(portal, tmp_path):
    portal["need_approval"] = True
    with pytest.raises(ApprovalTimeout):
        do_login(portal, tmp_path / "p", timeout=6)
