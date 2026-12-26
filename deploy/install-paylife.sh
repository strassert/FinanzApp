#!/usr/bin/env bash
# One-time setup of the PayLife portal fetch inside the container (run as root,
# after deploy/install.sh). Idempotent: safe to run again, e.g. after an update.
#
# - installs Playwright into the app's venv and its Chromium (+ system libraries)
# - asks for the PayLife password (hidden) and stores it in /etc/finanzen/paylife.secret (600)
# - leaves enabling to you: set [paylife] enabled = true and username in config.toml
#
# Usage: sudo deploy/install-paylife.sh
set -euo pipefail

REPO="$(cd "$(dirname "$0")/.." && pwd)"
APP_USER=finanzen
OPT=/opt/finanzen
ETC=/etc/finanzen
BROWSERS=$OPT/browsers
SECRET=$ETC/paylife.secret

say() { printf '\033[1m==> %s\033[0m\n' "$*"; }
[[ $EUID -eq 0 ]] || { echo "Bitte als root ausführen (sudo)." >&2; exit 1; }
[[ -x "$OPT/venv/bin/pip" ]] || { echo "Zuerst deploy/deploy.sh --apply ausführen." >&2; exit 1; }

say "Playwright"
"$OPT/venv/bin/pip" install -q -r "$REPO/server/requirements-paylife.txt"

say "Chromium (einmalig ~150 MB Download, plus Systembibliotheken)"
install -d -m 755 "$BROWSERS"
PLAYWRIGHT_BROWSERS_PATH="$BROWSERS" "$OPT/venv/bin/python" -m playwright install --with-deps chromium
chmod -R a+rX "$BROWSERS"

say "Browser-Profil"
install -d -m 700 -o "$APP_USER" -g "$APP_USER" /var/lib/finanzen/paylife-profile

say "Passwort"
if [[ -s "$SECRET" ]]; then
  echo "vorhanden: $SECRET (zum Ändern die Datei löschen und dieses Skript erneut starten)"
else
  read -r -s -p "PayLife-Passwort (wird nicht angezeigt): " pw; echo
  [[ -n "$pw" ]] || { echo "Leer – abgebrochen." >&2; exit 1; }
  umask 077
  printf '%s\n' "$pw" > "$SECRET"
  unset pw
  chown "$APP_USER":"$APP_USER" "$SECRET"
  chmod 600 "$SECRET"
  echo "gespeichert: $SECRET"
fi

if ! grep -q '^\[paylife\]' "$ETC/config.toml"; then
  cat >> "$ETC/config.toml" <<'EOF'

[paylife]
enabled = false
username = ""
EOF
  echo "Abschnitt [paylife] in $ETC/config.toml angelegt."
fi

say "Fertig. Nächste Schritte:"
cat <<EOF
  1. In $ETC/config.toml unter [paylife] den Benutzernamen eintragen.
  2. Testen (ändert nichts, zeigt nur, was importiert würde):
       sudo -u $APP_USER finanzen paylife test
     Falls PayLife fragt: in der PayLife-App freigeben.
  3. Passen die Vorzeichen (Käufe negativ), enabled = true setzen und
       systemctl restart finanzen
EOF
