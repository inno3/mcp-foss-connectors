"""Totaux de temps entre projets par un fournisseur d'extension, 1.8.19, hors ligne.

Mesuré le 05/11/2026 sur une production de 222 projets : ventiler les heures en
lisant les tâches une à une coûtait 777 à 1 061 requêtes et 8 à 11 appels de
l'outil, et projects/{id}/tasks masquait des tâches. Le cœur public ne connaît
aucune route d'agrégat : une extension inscrit un fournisseur, et sans lui
l'outil le dit au lieu de balayer en silence.
"""

import asyncio
import inspect
import json
import os

import pytest

os.environ.setdefault("DOLIBARR_URL", "https://erp.example.test")
os.environ.setdefault("DOLIBARR_API_KEY", "test-key")

from dolibarr_mcp import server  # noqa: E402

ROWS = [
    {"project_id": 46, "project_ref": "PJ2601-0046", "project_title": "Audit",
     "seconds": 228600, "hours": 63.5, "entries": 53},
    {"project_id": 175, "project_ref": "PJ2609-0175", "project_title": "Atelier",
     "seconds": 3600, "hours": 1.0, "entries": 1},
]


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    """Aucun fournisseur hérité d'un autre test, et aucune lecture Dolibarr permise."""
    monkeypatch.setattr(server, "TIME_SUMMARY_PROVIDER", None)

    async def forbidden(endpoint, params=None):
        raise AssertionError(f"lecture Dolibarr inattendue : {endpoint}")

    monkeypatch.setattr(server, "api_get", forbidden)


def provider_returning(payload, calls=None):
    async def time_summary_stub(group_by, user_id, date_start, date_end):
        if calls is not None:
            calls.append((group_by, user_id, date_start, date_end))
        return payload

    return time_summary_stub


def summary(rows=ROWS, projects="all", **extra):
    data = {"rows": rows, "scope": {"projects": projects}, "source": "route de test"}
    data.update(extra)
    return data


async def listed(**kwargs):
    raw = await server.dolibarr_list_time_entries(**kwargs)
    return json.loads(raw)


# ---------------------------------------------------------------------------
# Sans fournisseur : le dire, ne jamais balayer
# ---------------------------------------------------------------------------


async def test_sans_fournisseur_le_message_est_explicite_et_rien_n_est_lu():
    raw = await server.dolibarr_list_time_entries(aggregate="project", user_id=5)
    assert "aucun fournisseur d'agrégat" in raw
    assert "Aucun balayage" in raw


async def test_sans_aggregate_ni_perimetre_le_message_indique_les_deux_voies():
    raw = await server.dolibarr_list_time_entries(user_id=5)
    assert raw.startswith("Fournir un task_id ou un project_id.")
    assert "aggregate" in raw


# ---------------------------------------------------------------------------
# Avec fournisseur
# ---------------------------------------------------------------------------


async def test_ventilation_par_projet_en_un_appel_du_fournisseur():
    calls = []
    server.register_time_summary_provider(provider_returning(summary(total_seconds=232200), calls))
    data = await listed(aggregate="project", user_id=5, date_start="2026-01-01", date_end="2026-12-31")

    assert calls == [("project", 5, "2026-01-01", "2026-12-31")]
    assert data["by_project"] == {
        "PJ2601-0046": {"hours": 63.5, "seconds": 228600, "entries": 53, "project_id": 46,
                        "project_ref": "PJ2601-0046", "title": "Audit", "last_date": None},
        "PJ2609-0175": {"hours": 1.0, "seconds": 3600, "entries": 1, "project_id": 175,
                        "project_ref": "PJ2609-0175", "title": "Atelier", "last_date": None},
    }
    assert data["total_seconds"] == 232200
    assert data["total_hours"] == 64.5
    assert data["matched"] == 54
    assert data["aggregates_complete"] is True
    assert data["aggregates_scope"] == "all_projects"
    assert data["scope"] == {"projects": "all"}
    assert data["reason"] == "complete"
    assert data["truncated"] is False and data["next_cursor"] is None
    assert data["source"] == "route de test"
    assert data["provider"] == "time_summary_stub"
    assert data["user_id"] == 5 and data["project_id"] is None and data["task_id"] is None
    assert "scan_note" not in data
    assert "entries" not in data or not isinstance(data.get("entries"), list)


async def test_les_filtres_absents_sont_transmis_vides():
    calls = []
    server.register_time_summary_provider(provider_returning(summary(), calls))
    await listed(aggregate="year")
    assert calls == [("year", 0, "", "")]


async def test_ventilation_par_personne_porte_le_login():
    rows = [{"user_id": 5, "login": "bjean", "seconds": 7200, "entries": 2},
            {"user_id": None, "login": None, "seconds": 60, "entries": 1}]
    server.register_time_summary_provider(provider_returning(summary(rows)))
    data = await listed(aggregate="user")
    assert data["by_user"]["5"] == {"hours": 2.0, "seconds": 7200, "entries": 2,
                                    "user_id": 5, "login": "bjean", "last_date": None}
    # Une personne inconnue est nommée, jamais écartée : la somme boucle.
    assert data["by_user"]["sans_utilisateur"]["seconds"] == 60
    assert data["total_seconds"] == 7260


async def test_ventilation_par_mois_et_periode_manquante():
    rows = [{"period": "2026-01", "seconds": 3600, "entries": 1},
            {"period": "", "seconds": 1800, "entries": 1}]
    server.register_time_summary_provider(provider_returning(summary(rows)))
    data = await listed(aggregate="month")
    assert data["by_month"] == {
        "2026-01": {"hours": 1.0, "seconds": 3600, "entries": 1, "last_date": None},
        "sans_date": {"hours": 0.5, "seconds": 1800, "entries": 1, "last_date": None},
    }


async def test_projet_sans_reference_compte_sous_son_id_et_doublons_additionnes():
    rows = [{"project_id": 9, "project_ref": "", "project_title": "T", "seconds": 60, "entries": 1},
            {"project_id": 9, "project_ref": "", "project_title": "T", "seconds": 120, "entries": 2}]
    server.register_time_summary_provider(provider_returning(summary(rows)))
    data = await listed(aggregate="project")
    assert data["by_project"]["9"]["seconds"] == 180
    assert data["by_project"]["9"]["entries"] == 3
    assert data["total_seconds"] == 180


async def test_portee_restreinte_ne_certifie_pas_les_totaux():
    payload = summary(projects="authorized")
    payload["scope"]["authorized_count"] = 16
    server.register_time_summary_provider(provider_returning(payload))
    data = await listed(aggregate="project")
    assert data["aggregates_complete"] is False
    assert data["reason"] == "scope_restricted"
    assert data["aggregates_scope"] == "authorized_projects"
    assert data["scope"] == {"projects": "authorized", "authorized_count": 16}
    assert "16 projets" in data["scan_note"]


async def test_total_annonce_different_de_la_somme_ne_certifie_pas():
    server.register_time_summary_provider(provider_returning(summary(total_seconds=999)))
    data = await listed(aggregate="project")
    assert data["aggregates_complete"] is False
    assert "999 s" in data["scan_note"] and "232200 s" in data["scan_note"]


async def test_avec_project_id_le_parcours_par_tache_reste_inchange(monkeypatch):
    calls = []
    server.register_time_summary_provider(provider_returning(summary(), calls))

    async def get(endpoint, params=None):
        assert endpoint == "tasks/42/timespent"
        return []

    monkeypatch.setattr(server, "api_get", get)
    data = await listed(task_id=42, aggregate="project")
    assert calls == []
    assert data["aggregates_complete"] is True
    assert "provider" not in data


# ---------------------------------------------------------------------------
# Refus et erreurs : aucun total partiel
# ---------------------------------------------------------------------------


async def test_curseur_refuse_entre_projets():
    calls = []
    server.register_time_summary_provider(provider_returning(summary(), calls))
    raw = await server.dolibarr_list_time_entries(aggregate="project", cursor="abc")
    assert raw.startswith("cursor est sans objet")
    assert calls == []


async def test_axe_inconnu_et_fields_refuses_avant_le_fournisseur():
    calls = []
    server.register_time_summary_provider(provider_returning(summary(), calls))
    assert "aggregate invalide" in await server.dolibarr_list_time_entries(aggregate="task")
    assert "fields est refuse" in await server.dolibarr_list_time_entries(
        aggregate="project", fields="hours")
    assert "date_start" in await server.dolibarr_list_time_entries(
        aggregate="project", date_start="2026-13-01")
    assert calls == []


async def test_erreur_du_fournisseur_rendue_sans_total():
    async def time_summary_ko(group_by, user_id, date_start, date_end):
        raise RuntimeError("route absente : module requis")

    server.register_time_summary_provider(time_summary_ko)
    raw = await server.dolibarr_list_time_entries(aggregate="project")
    assert "time_summary_ko en erreur" in raw
    assert "route absente : module requis" in raw
    assert "aucun total rendu" in raw
    assert "total_seconds" not in raw and "by_project" not in raw


async def test_delai_du_fournisseur_borne_par_time_budget():
    async def time_summary_lent(group_by, user_id, date_start, date_end):
        await asyncio.sleep(5)

    server.register_time_summary_provider(time_summary_lent)
    raw = await server.dolibarr_list_time_entries(aggregate="project", time_budget=0.05)
    assert "sans réponse en 0.05 s" in raw


@pytest.mark.parametrize("payload, attendu", [
    ([], "rows attendu"),
    ({"scope": {"projects": "all"}}, "rows attendu"),
    ({"rows": [], "scope": {"projects": "tous"}}, "scope.projects"),
    ({"rows": [{"project_id": 1, "entries": 1}], "scope": {"projects": "all"}}, "seconds"),
    ({"rows": [{"project_id": 1, "seconds": -5, "entries": 1}], "scope": {"projects": "all"}},
     "entier positif"),
    ({"rows": [{"project_id": 1, "seconds": "abc", "entries": 1}], "scope": {"projects": "all"}},
     "seconds illisible"),
    ({"rows": ["x"], "scope": {"projects": "all"}}, "ligne non objet"),
])
async def test_reponse_illisible_refusee_sans_total(payload, attendu):
    server.register_time_summary_provider(provider_returning(payload))
    raw = await server.dolibarr_list_time_entries(aggregate="project")
    assert "illisible, aucun total rendu" in raw
    assert attendu in raw


# ---------------------------------------------------------------------------
# Inscription et contrat
# ---------------------------------------------------------------------------


def test_inscription_idempotente_et_remplacement_journalise(caplog):
    first, second = provider_returning(summary()), provider_returning(summary())
    server.register_time_summary_provider(first)
    with caplog.at_level("WARNING", logger="dolibarr-mcp"):
        server.register_time_summary_provider(first)
    assert server.TIME_SUMMARY_PROVIDER is first
    assert not caplog.records
    with caplog.at_level("WARNING", logger="dolibarr-mcp"):
        server.register_time_summary_provider(second)
    assert server.TIME_SUMMARY_PROVIDER is second
    assert "remplacé" in caplog.text


def test_schema_d_entree_inchange():
    params = list(inspect.signature(server.dolibarr_list_time_entries).parameters)
    assert params == ["task_id", "project_id", "user_id", "date_start", "date_end", "limit",
                      "cursor", "task_limit", "time_budget", "aggregate", "fields"]


def test_docstring_decrit_le_mode_et_son_refus_de_balayer():
    doc = server.dolibarr_list_time_entries.__doc__
    assert "Totaux entre projets (1.8.19)" in doc
    assert "ne parcourt" in doc and "jamais les taches" in doc
    assert "scope.projects" in doc and "scope_restricted" in doc


def test_docstring_le_curseur_reste_au_mode_par_tache_ou_projet():
    """Relevé dans la description chargée par le client le 30/11/2026 : les phrases sur
    truncated et next_cursor suivaient le paragraphe des totaux entre projets, où
    cursor est refusé, et semblaient s'y appliquer."""
    doc = server.dolibarr_list_time_entries.__doc__
    entre = doc.index("Totaux entre projets (1.8.19)")
    assert doc.index("Tant que truncated est vrai") < entre
    paragraphe = doc[entre:].split("\n\n")[0]
    assert "next_cursor" not in paragraphe
    assert "tasks_warning" not in paragraphe


def test_aucun_nom_de_route_privee_dans_le_coeur_public():
    source = inspect.getsource(server)
    assert "inno3dashboard" not in source
    assert "timesummary" not in source


def test_version():
    # Version minimale : le crochet existe depuis la 1.8.19 (même règle que
    # tests/test_dolibarr_tasks_assigned_to.py).
    assert tuple(map(int, server.__version__.split("."))) >= (1, 8, 19)
