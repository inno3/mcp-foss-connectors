"""kanboard_get_board : périmètre de status=1 et portée de tasks_per_column.

Relevé du 30/11/2026 sur le projet 262 : status=1 rendait 82 cartes
is_active=1 dans les colonnes « ✅ Fait » des huit swimlanes. Vérifié sur la
carte 7925 (kanboard_get_task) : colonne « ✅ Fait », is_active=1,
date_completed vide. Kanboard ne ferme pas une carte qu'on range dans une
colonne de fin : elle reste ouverte tant qu'on ne la ferme pas. Le filtre du
connecteur est juste ; c'est sa documentation qui laissait lire « actif » comme
« en cours ».

Même relevé : tasks_per_column=1 rendait une carte par colonne ET par
swimlane, soit huit cartes pour la colonne « ✅ Fait ». La limite porte sur
chaque cellule swimlane × colonne, comme task_count et total.
"""

import json
import os
from unittest.mock import AsyncMock, patch

import pytest

# Mêmes valeurs que tests/test_kanboard.py : le serveur lit son environnement à
# l'import, et ce fichier peut être importé avant lui.
os.environ.setdefault("KANBOARD_URL", "https://kb.example.test/jsonrpc.php")
os.environ.setdefault("KANBOARD_USER", "alice")
os.environ.setdefault("KANBOARD_TOKEN", "tok-primary")
os.environ.setdefault("KANBOARD_USER_ALT", "bot")
os.environ.setdefault("KANBOARD_TOKEN_ALT", "tok-agent")

from kanboard_mcp.server import kanboard_get_board  # noqa: E402


def _carte(task_id: int, is_active: str = "1") -> dict:
    return {"id": task_id, "title": f"Carte {task_id}", "assignee_name": "",
            "date_due": "0", "priority": 0, "category_name": "", "is_active": is_active,
            "date_creation": "1609459200", "date_modification": "1612137600",
            "date_completed": "0"}


def _tableau() -> list[dict]:
    """Deux swimlanes, chacune avec une colonne « Fait » de trois cartes ouvertes."""
    return [
        {"name": swimlane, "columns": [
            {"id": 1432, "title": "✅ Fait", "tasks": [_carte(base + i) for i in range(3)]},
        ]}
        for swimlane, base in (("Direction", 100), ("Dev", 200))
    ]


@pytest.mark.asyncio
async def test_tasks_per_column_porte_sur_chaque_swimlane():
    with patch("kanboard_mcp.server.kb_call", new_callable=AsyncMock, return_value=_tableau()):
        data = json.loads(await kanboard_get_board(project_id=262, tasks_per_column=2))
    cellules = [(s["swimlane"], s["columns"][0]) for s in data]
    assert [len(c["tasks"]) for _, c in cellules] == [2, 2]
    assert [(c["task_count"], c["shown"], c["total"]) for _, c in cellules] == [(3, 2, 3)] * 2


@pytest.mark.asyncio
async def test_une_carte_ouverte_en_colonne_fait_reste_active():
    tableau = _tableau()
    tableau[0]["columns"][0]["tasks"].append(_carte(999, is_active="0"))
    with patch("kanboard_mcp.server.kb_call", new_callable=AsyncMock, return_value=tableau):
        data = json.loads(await kanboard_get_board(project_id=262, status=1))
    ids = [t["id"] for s in data for t in s["columns"][0]["tasks"]]
    assert 999 not in ids
    assert all(t["is_active"] == 1 for s in data for t in s["columns"][0]["tasks"])


def test_la_documentation_dit_ce_que_actif_veut_dire():
    doc = " ".join((kanboard_get_board.__doc__ or "").split())
    assert "ouverte" in doc and "fermee" in doc
    assert "colonne de fin" in doc
    assert "kanboard_close_task" in doc


def test_la_documentation_dit_la_portee_de_tasks_per_column():
    doc = " ".join((kanboard_get_board.__doc__ or "").split())
    assert "par swimlane" in doc
    assert "swimlane x colonne" in doc


def test_version():
    from kanboard_mcp.server import SERVER_VERSION
    assert SERVER_VERSION == "0.19.2"
