#!/usr/bin/env python3
"""
Dashboard Update — Collecte Calendar / Gmail / Zimbra

Collecte :
  - Google Calendar et Gmail via gws CLI ;
  - Zimbra (messagerie UL) via IMAP si COLLECT_ZIMBRA (sinon status disabled).

Écrit le résultat dans dashboard.json, puis appelle summarize_mail.main()
in-process si un dernier mail (Gmail ou Zimbra) n'a pas encore de résumé
Azure OpenAI.

Appelé in-process par menubar.py toutes les 1 min (ou manuellement :
`python dashboard_update.py`).
"""

import base64
import contextlib
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

import summarize_mail

from gws_errors import (
    auth_status_indicates_error,
    derive_gws_auth_status,
    parse_gws_auth_status_output,
)
from load_env import load_project_env
from zimbra_unread import fetch_zimbra_mailbox

load_project_env()

DATA_FILE: str = os.path.join(os.path.dirname(os.path.abspath(__file__)), "dashboard.json")
MAX_EVENTS: int = 2
MAX_UNREAD: int = 100
# shortcut: IMAP UL injoignable / Sésame→Gmail ; True pour réactiver la collecte
COLLECT_ZIMBRA: bool = False

def _gws_env() -> dict:
    env: dict = os.environ.copy()
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "")
    env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = os.path.expanduser("~/.config/gws")
    return env

def _extract_text_body(payload: dict) -> str:
    mime = payload.get("mimeType", "")
    if mime == "text/plain":
        data = payload.get("body", {}).get("data", "")
        if data:
            return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
    for part in payload.get("parts", []):
        if part.get("mimeType") == "text/plain":
            data = part.get("body", {}).get("data", "")
            if data:
                return base64.urlsafe_b64decode(data).decode("utf-8", errors="replace")
        nested = _extract_text_body(part)
        if nested:
            return nested
    return ""


def _write_json_atomic(path: str, data: dict) -> None:
    """Écrit le JSON de façon atomique (tmp + os.replace) : un lecteur
    concurrent (le menubar, toutes les 10 s) ne voit jamais un fichier tronqué."""
    tmp: str = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)


def _derive_connectivity(
    *,
    auth_precheck_error: bool,
    gmail_status: str,
    zimbra_status: str,
    gws_auth_status: str,
) -> str:
    """Dérive connectivity online/offline pour dashboard.json.

    offline = chaque source active a échoué, sauf preuve OAuth *dure*.
    Sources actives : Gmail toujours ; Zimbra si configuré (pas disabled).

    Preuve dure = pré-check `auth status` (credentials absents / pas de
    refresh). Les marqueurs API / un `auth_error` collant du JSON précédent
    ne bloquent pas offline quand Zimbra (hors Google) est aussi en échec :
    une coupure réseau produit souvent des sorties gws « auth-like » ou
    conserve un faux auth_error après timeouts.
    Sans Zimbra actif : auth_error (marqueurs ou sticky) → online.
    """
    gmail_failed: bool = gmail_status == "error"
    zimbra_active: bool = zimbra_status != "disabled"
    zimbra_failed: bool = zimbra_status == "error"
    all_failed: bool = gmail_failed and (not zimbra_active or zimbra_failed)
    if not all_failed:
        return "online"
    # Échec croisé Gmail + Zimbra : le réseau prime sur un soft auth_error.
    if zimbra_active and zimbra_failed and not auth_precheck_error:
        return "offline"
    if auth_precheck_error or gws_auth_status == "auth_error":
        return "online"
    return "offline"


def main() -> None:
    env: dict = _gws_env()
    now: datetime = datetime.now(timezone.utc)
    now_local: str = now.astimezone().isoformat(timespec="seconds")
    now_utc: str = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    time_max: str = (now + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Données précédentes : on s'y replie si un appel échoue, pour éviter
    # d'écraser de bonnes données par du vide en cas de timeout réseau.
    previous: dict = {}
    if os.path.exists(DATA_FILE):
        try:
            with open(DATA_FILE, "r", encoding="utf-8") as f:
                previous = json.load(f)
        except (OSError, json.JSONDecodeError):
            previous = {}

    # ── Pré-check auth gws (avant Calendar/Gmail) ──
    # Échec commande / parse ambigu → on laisse le flux API décider via
    # derive_gws_auth_status (pas de faux positif auth_error).
    auth_precheck_error: bool = False
    try:
        status_proc: subprocess.CompletedProcess[str] = subprocess.run(
            ["gws", "auth", "status"],
            capture_output=True, text=True, timeout=15, env=env,
        )
        status_payload = parse_gws_auth_status_output(status_proc.stdout or "")
        if status_payload is not None and auth_status_indicates_error(status_payload):
            auth_precheck_error = True
            print("gws auth status: token/credentials invalides — skip Calendar/Gmail",
                  file=sys.stderr)
    except Exception as e:
        print(f"gws auth status error: {e}", file=sys.stderr)

    next_events: list = []
    unread_gmail: int = 0
    unread_gmail_ids: list[str] = []
    latest_unread = None
    gmail_status: str = "error"
    gws_auth_status: str = "ok"

    if auth_precheck_error:
        # Court-circuit Google : conserver l'état précédent, Zimbra continue.
        gws_auth_status = "auth_error"
        gmail_status = "error"
        next_events = list(previous.get("next_events") or [])
        unread_gmail = int(previous.get("unread_gmail", 0))
        unread_gmail_ids = list(previous.get("unread_gmail_ids", []))
        latest_unread = previous.get("latest_unread")
    else:
        # ── Calendar ──
        next_events_fetched: Optional[list] = None
        cal_ok: bool = False
        cal: Optional[subprocess.CompletedProcess[str]] = None
        try:
            cal = subprocess.run(
                ["gws", "calendar", "events", "list",
                 "--params", json.dumps({
                     "calendarId": "primary",
                     "timeMin": now_utc,
                     "timeMax": time_max,
                     "singleEvents": True,
                     "orderBy": "startTime",
                     "maxResults": MAX_EVENTS,
                 })],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if cal.returncode == 0:
                cal_ok = True
                next_events_fetched = []
                for ev in json.loads(cal.stdout).get("items", []):
                    next_events_fetched.append({
                        "id": ev.get("id", ""),
                        "title": ev.get("summary", ""),
                        "start": (ev.get("start") or {}).get("dateTime", ""),
                        "end": (ev.get("end") or {}).get("dateTime", ""),
                        "location": ev.get("location", ""),
                    })
        except Exception as e:
            print(f"Calendar error: {e}", file=sys.stderr)
        # appel échoué → on garde les événements précédents
        next_events = (
            next_events_fetched
            if next_events_fetched is not None
            else list(previous.get("next_events") or [])
        )

        # ── Gmail : count ──
        count_ok: bool = False
        first_msg_id: Optional[str] = None
        gmail: Optional[subprocess.CompletedProcess[str]] = None
        try:
            gmail = subprocess.run(
                ["gws", "gmail", "users", "messages", "list",
                 "--params", json.dumps({
                     "userId": "me",
                     "labelIds": ["INBOX"],
                     "q": "is:unread",
                     "maxResults": MAX_UNREAD,
                 })],
                capture_output=True, text=True, timeout=30, env=env,
            )
            if gmail.returncode == 0:
                count_ok = True
                messages: list = json.loads(gmail.stdout).get("messages", [])
                unread_gmail = len(messages)
                unread_gmail_ids = [m.get("id") for m in messages if m.get("id")]
                if messages:
                    first_msg_id = messages[0].get("id")
        except Exception as e:
            print(f"Gmail list error: {e}", file=sys.stderr)

        # Invariant : gmail_status reflète la réussite du list, pas du get détail.
        gmail_status = "ok" if count_ok else "error"

        gws_auth_status = derive_gws_auth_status(
            cal_ok=cal_ok,
            gmail_count_ok=count_ok,
            cal_proc=cal,
            gmail_proc=gmail,
            previous_status=str(previous.get("gws_auth_status", "ok")),
        )

        # ── Gmail : latest ──
        if not count_ok:
            # Compte indisponible (timeout/auth) : on préserve l'état précédent
            # en entier plutôt que d'afficher 0 mail non lu à tort.
            # Invariant : préserver aussi unread_gmail_ids, sinon le menubar croirait
            # que tous les mails ont disparu et retirerait toutes les notifications.
            unread_gmail = int(previous.get("unread_gmail", 0))
            latest_unread = previous.get("latest_unread")
            unread_gmail_ids = list(previous.get("unread_gmail_ids", []))
        elif first_msg_id:
            prev_latest: dict = previous.get("latest_unread") or {}
            try:
                msg: subprocess.CompletedProcess = subprocess.run(
                    ["gws", "gmail", "users", "messages", "get",
                     "--params", json.dumps({
                         "userId": "me",
                         "id": first_msg_id,
                         "format": "full",
                     })],
                    capture_output=True, text=True, timeout=30, env=env,
                )
                if msg.returncode == 0:
                    msg_data: dict = json.loads(msg.stdout)
                    headers: list = msg_data.get("payload", {}).get("headers", [])
                    from_val: str = ""
                    subject_val: str = ""
                    for h in headers:
                        name: str = h.get("name", "").lower()
                        if name == "from":
                            from_val = h.get("value", "")
                        elif name == "subject":
                            subject_val = h.get("value", "")[:80]
                    snippet: str = msg_data.get("snippet", "")
                    body: str = _extract_text_body(msg_data.get("payload", {}))
                    latest_unread = {
                        "id": first_msg_id,
                        "from": from_val,
                        "subject": subject_val,
                        "snippet": snippet,
                        "body": body,
                    }
                    # Même mail qu'avant : on garde le résumé déjà calculé.
                    if prev_latest.get("id") == first_msg_id and prev_latest.get("summary"):
                        latest_unread["summary"] = prev_latest["summary"]
                elif prev_latest.get("id") == first_msg_id:
                    # get échoué mais c'est le même mail : on garde l'ancien.
                    latest_unread = prev_latest
            except Exception as e:
                print(f"Gmail get error: {e}", file=sys.stderr)
                if prev_latest.get("id") == first_msg_id:
                    latest_unread = prev_latest

    # ── Zimbra (IMAP) ──
    # Même philosophie que Gmail : en cas d'échec (login, réseau, IMAP off),
    # on préserve l'état précédent plutôt que d'afficher 0 à tort.
    # COLLECT_ZIMBRA False : pas d'IMAP, status disabled, champs vidés (pas de
    # ghost summarize / badge). Code + credentials .env conservés.
    z_user: Optional[str] = os.environ.get("ZIMBRA_USER")
    z_pass: Optional[str] = os.environ.get("ZIMBRA_PASS")
    unread_zimbra: int = int(previous.get("unread_zimbra", 0))
    latest_unread_zimbra = previous.get("latest_unread_zimbra")
    # Invariant : par défaut on conserve les UID précédents ; ils ne sont écrasés
    # qu'en cas de fetch IMAP réussi (sinon le menubar retirerait à tort les notifs).
    unread_zimbra_ids: list[str] = list(previous.get("unread_zimbra_ids", []))
    # disabled = off / pas de compte ; ok/error = tentative IMAP réelle.
    zimbra_status: str = "disabled"
    if not COLLECT_ZIMBRA:
        unread_zimbra = 0
        unread_zimbra_ids = []
        latest_unread_zimbra = None
    elif z_user and z_pass:
        prev_z: dict = previous.get("latest_unread_zimbra") or {}
        try:
            z_count, z_latest, z_uids = fetch_zimbra_mailbox(z_user, z_pass)
            unread_zimbra = z_count
            unread_zimbra_ids = z_uids
            zimbra_status = "ok"
            if z_latest is None:
                latest_unread_zimbra = None
            else:
                z_dict: dict = {
                    "id": z_latest["id"],
                    "from": z_latest["from_"],
                    "subject": z_latest["subject"],
                    "snippet": z_latest["snippet"],
                    "body": z_latest["body"],
                }
                # Même mail qu'avant : on garde le résumé déjà calculé.
                if prev_z.get("id") == z_latest["id"] and prev_z.get("summary"):
                    z_dict["summary"] = prev_z["summary"]
                latest_unread_zimbra = z_dict
        except Exception as e:
            print(f"Zimbra error: {e}", file=sys.stderr)
            zimbra_status = "error"
            # fallback : valeurs précédentes déjà en place.

    # ── Connectivity (online / offline) ──
    # Hors ligne = toutes les sources actives en échec sans preuve OAuth.
    # Dans ce cas on ne laisse pas gws_auth_status passer (ou rester promu)
    # à auth_error à cause du réseau — on conserve ok / précédent non-auth.
    connectivity: str = _derive_connectivity(
        auth_precheck_error=auth_precheck_error,
        gmail_status=gmail_status,
        zimbra_status=zimbra_status,
        gws_auth_status=gws_auth_status,
    )
    if connectivity == "offline":
        # Coupure réseau ≠ OAuth : ne jamais écrire auth_error.
        gws_auth_status = "ok"

    # ── Write JSON ──
    dashboard: dict = {
        "next_events": next_events,
        "unread_gmail": unread_gmail,
        "unread_gmail_ids": unread_gmail_ids,
        "gmail_status": gmail_status,
        "gws_auth_status": gws_auth_status,
        "connectivity": connectivity,
        "latest_unread": latest_unread,
        "unread_zimbra": unread_zimbra,
        "unread_zimbra_ids": unread_zimbra_ids,
        "zimbra_status": zimbra_status,
        "latest_unread_zimbra": latest_unread_zimbra,
        "last_updated": now_local,
    }
    _write_json_atomic(DATA_FILE, dashboard)

    print(f"OK — {len(next_events)} events, {unread_gmail} gmail, "
          f"{unread_zimbra} zimbra, {connectivity}, {now_local}")

    # ── Summarize latest mail via Azure OpenAI (Gmail + Zimbra) ──
    # Appel in-process si l'un des deux derniers mails a un corps mais pas
    # encore de résumé. stdout masqué (résumés hors journal de collecte).
    def _needs_summary(m) -> bool:
        return (isinstance(m, dict)
                and not m.get("summary")
                and bool(m.get("body") or m.get("snippet")))

    if _needs_summary(latest_unread) or _needs_summary(latest_unread_zimbra):
        try:
            with open(os.devnull, "w", encoding="utf-8") as devnull:
                with contextlib.redirect_stdout(devnull):
                    summarize_mail.main()
        except Exception as e:
            print(f"Summarize error: {e}", file=sys.stderr)

if __name__ == "__main__":
    main()
