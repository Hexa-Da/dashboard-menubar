#!/usr/bin/env python3
"""
Mail Trash — Actions écriture sur le mail vedette Gmail

Cible uniquement l'id fourni (celui de `latest_unread` dans dashboard.json) :
  - corbeille : Gmail via `gws` (messages.trash) ;
  - marquer lu : Gmail via `gws` (messages.modify, retire UNREAD).

Précondition d'appel : hors du main thread menubar (réseau / subprocess).
"""

import json
import os
import subprocess


def _gws_env() -> dict:
    env: dict = os.environ.copy()
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "")
    env["GOOGLE_WORKSPACE_CLI_KEYRING_BACKEND"] = "file"
    env["GOOGLE_WORKSPACE_CLI_CONFIG_DIR"] = os.path.expanduser("~/.config/gws")
    return env


def _gws_fail(proc: subprocess.CompletedProcess[str]) -> None:
    """Lève RuntimeError tronquée depuis une sortie gws en échec."""
    detail: str = (proc.stderr or proc.stdout or "").strip()
    if not detail:
        detail = f"gws exit {proc.returncode}"
    # Tronquer : pas de corps de mail dans les erreurs remontées à l'UI.
    raise RuntimeError(detail[:200])


def trash_gmail_message(message_id: str, *, timeout: int = 30) -> None:
    """Déplace le message Gmail `message_id` vers la corbeille (API trash).

    Précondition : `message_id` non vide.
    Lève RuntimeError si gws échoue (auth, scope, id inconnu, réseau).
    """
    if not message_id:
        raise ValueError("message_id requis")
    proc: subprocess.CompletedProcess[str] = subprocess.run(
        [
            "gws",
            "gmail",
            "users",
            "messages",
            "trash",
            "--params",
            json.dumps({"userId": "me", "id": message_id}),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_gws_env(),
    )
    if proc.returncode == 0:
        return
    _gws_fail(proc)


def mark_gmail_message_read(message_id: str, *, timeout: int = 30) -> None:
    """Retire le label UNREAD du message Gmail `message_id` (API modify).

    Précondition : `message_id` non vide.
    Lève RuntimeError si gws échoue (auth, scope, id inconnu, réseau).
    """
    if not message_id:
        raise ValueError("message_id requis")
    proc: subprocess.CompletedProcess[str] = subprocess.run(
        [
            "gws",
            "gmail",
            "users",
            "messages",
            "modify",
            "--params",
            json.dumps({"userId": "me", "id": message_id}),
            "--json",
            json.dumps({"removeLabelIds": ["UNREAD"]}),
        ],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_gws_env(),
    )
    if proc.returncode == 0:
        return
    _gws_fail(proc)
