"""Correctifs de lecture du 30/11/2026, hors ligne.

Constats en production, en lecture seule, le 30/11/2026 :

- dolibarr_get_proposal(ref="PR2610-0142") rendait "thirdparty_name": null pour le
  tiers 44 : l'API des propositions ne joint pas le nom du tiers ;
- dolibarr_cash_forecast rendait l'identifiant du tiers dans "thirdparty"
  ("87", "36", "168", "194", "54", "19") au lieu de son nom ;
- dolibarr_get_proposal ne disait rien des factures liées, que l'API rend
  pourtant dans linkedObjectsIds (proposition 163 : {"facture": {"169": "445"}}) ;
- dolibarr_list_time_entries en mode agrégé ne donnait aucune date de saisie ;
- dolibarr_get_thirdparty rendait "name" tel quel, vide si Dolibarr ne renseigne
  que l'ancien champ "nom".
"""

import json
import os

import httpx
import pytest

os.environ.setdefault("DOLIBARR_URL", "https://erp.example.test")
os.environ.setdefault("DOLIBARR_API_KEY", "test-key")

from dolibarr_mcp import server  # noqa: E402

FEVRIER = 1770854400  # 2026-02-12 00:00:00 GMT
MARS = 1772323200  # 2026-03-01 00:00:00 GMT
AVRIL = 1775001600  # 2026-04-01 00:00:00 GMT


def erreur_http(code: int) -> httpx.HTTPStatusError:
    requete = httpx.Request("GET", "https://erp.example.test/api/index.php/x")
    return httpx.HTTPStatusError("refus", request=requete,
                                 response=httpx.Response(code, request=requete))


class FauxDolibarr:
    """Routeur GET : une route connue rend sa valeur, une exception est levée."""

    def __init__(self, routes: dict):
        self.routes = routes
        self.appels: list[str] = []

    async def get(self, endpoint, params=None):
        self.appels.append(endpoint)
        if endpoint not in self.routes:
            raise erreur_http(404)
        valeur = self.routes[endpoint]
        if isinstance(valeur, Exception):
            raise valeur
        return valeur

    async def get_list(self, endpoint, params=None):
        return await self.get(endpoint, params)


@pytest.fixture
def dolibarr(monkeypatch):
    def installer(routes: dict) -> FauxDolibarr:
        faux = FauxDolibarr(routes)
        monkeypatch.setattr(server, "api_get", faux.get)
        monkeypatch.setattr(server, "_api_get_list", faux.get_list)
        return faux
    return installer


def propale(**over) -> dict:
    """Proposition telle que proposals/{id} la rend : socid, jamais le nom du tiers."""
    p = {"id": "173", "ref": "PR2610-0142", "socid": "44", "fk_statut": "1",
         "total_ht": "60000", "total_ttc": "72000", "lines": [],
         "linkedObjectsIds": []}
    p.update(over)
    return p


# ---------------------------------------------------------------------------
# 3. Nom du tiers : dolibarr_get_proposal
# ---------------------------------------------------------------------------


async def test_propale_rend_le_nom_du_tiers_lu_sur_sa_fiche(dolibarr):
    faux = dolibarr({"proposals/173": propale(),
                     "thirdparties/44": {"id": "44", "name": "Institut Exemple"}})
    data = json.loads(await server.dolibarr_get_proposal(173))
    assert data["thirdparty_name"] == "Institut Exemple"
    # Schéma inchangé : l'identifiant reste celui que l'API rend.
    assert data["thirdparty_id"] == "44"
    assert "thirdparty_name" not in data["unavailable_fields"]
    assert faux.appels.count("thirdparties/44") == 1


async def test_propale_name_alias_de_la_propale_nest_plus_un_nom(dolibarr):
    dolibarr({"proposals/173": propale(name_alias="alias trompeur"),
              "thirdparties/44": {"id": "44", "name": "Institut Exemple"}})
    data = json.loads(await server.dolibarr_get_proposal(173))
    assert data["thirdparty_name"] == "Institut Exemple"


async def test_propale_tiers_illisible_reste_lisible_et_le_dit(dolibarr):
    dolibarr({"proposals/173": propale(), "thirdparties/44": erreur_http(403)})
    data = json.loads(await server.dolibarr_get_proposal(173))
    assert data["ref"] == "PR2610-0142"
    assert data["thirdparty_name"] is None
    assert "thirdparty_name" in data["unavailable_fields"]
    assert data["thirdparty_name_error"]


# ---------------------------------------------------------------------------
# 5. Factures liées : dolibarr_get_proposal
# ---------------------------------------------------------------------------


def facture(ident: str, ref: str, **over) -> dict:
    f = {"id": ident, "ref": ref, "socid": "12", "fk_statut": "2", "paye": "1",
         "type": "0", "total_ht": "8000", "total_ttc": "9600", "date": FEVRIER,
         "remaintopay": "0"}
    f.update(over)
    return f


async def test_propale_rend_ses_factures_liees(dolibarr):
    dolibarr({
        "proposals/163": propale(id="163", ref="PR2607-0135", socid="12",
                                 linkedObjectsIds={"facture": {"169": "445"},
                                                   "commande": {"170": "31"}}),
        "thirdparties/12": {"id": "12", "name": "OVH SAS"},
        "invoices/445": facture("445", "FA2608-0939"),
    })
    data = json.loads(await server.dolibarr_get_proposal(163))
    assert data["linked_invoices"] == [{
        "id": 445, "ref": "FA2608-0939", "status": "2", "status_label": "payée",
        "type": "0", "date": "2026-02-12", "total_ht": 8000.0, "total_ttc": 9600.0,
        "remain_to_pay": 0.0,
    }]
    assert data["linked_invoices_count"] == 1
    # Les autres liens sont nommés, pas lus.
    assert data["linked_objects"] == {"commande": [31], "facture": [445]}


async def test_propale_sans_facture_liee_rend_une_liste_vide(dolibarr):
    dolibarr({"proposals/173": propale(),
              "thirdparties/44": {"id": "44", "name": "Institut Exemple"}})
    data = json.loads(await server.dolibarr_get_proposal(173))
    assert data["linked_invoices"] == []
    assert data["linked_invoices_count"] == 0
    assert data["linked_objects"] == {}


async def test_facture_liee_illisible_signalee_sans_masquer_les_autres(dolibarr):
    dolibarr({
        "proposals/163": propale(id="163", socid="12",
                                 linkedObjectsIds={"facture": {"1": "445", "2": "446"}}),
        "thirdparties/12": {"id": "12", "name": "OVH SAS"},
        "invoices/445": facture("445", "FA2608-0939"),
        "invoices/446": erreur_http(403),
    })
    data = json.loads(await server.dolibarr_get_proposal(163))
    assert [f["id"] for f in data["linked_invoices"]] == [445, 446]
    assert data["linked_invoices"][0]["ref"] == "FA2608-0939"
    assert data["linked_invoices"][1]["ref"] is None
    assert data["linked_invoices"][1]["error"]
    assert data["linked_invoices_complete"] is False


async def test_liens_absents_de_la_reponse_ne_valent_pas_aucun_lien(dolibarr):
    p = propale()
    del p["linkedObjectsIds"]
    dolibarr({"proposals/173": p, "thirdparties/44": {"id": "44", "name": "Institut Exemple"}})
    data = json.loads(await server.dolibarr_get_proposal(173))
    assert data["linked_invoices"] is None
    assert "linked_invoices" in data["unavailable_fields"]
    assert data["linked_invoices_error"]


# ---------------------------------------------------------------------------
# 3. Nom du tiers : dolibarr_cash_forecast
# ---------------------------------------------------------------------------


def a_regler(ident: str, ref: str, socid: str) -> dict:
    return {"id": ident, "ref": ref, "socid": socid, "total_ttc": "936",
            "remaintopay": "936", "date_lim_reglement": FEVRIER}


async def test_previsionnel_rend_le_nom_et_lidentifiant_du_tiers(dolibarr, monkeypatch):
    monkeypatch.setattr(server, "_today_iso", lambda: "2026-11-30")
    faux = dolibarr({
        "bankaccounts": [],
        "invoices": [a_regler("191", "FA2403-0764", "36"), a_regler("230", "FA2406-0790", "36"),
                     a_regler("83", "FA2306-0681", "87")],
        "supplierinvoices": [a_regler("87", "SI2603-0085", "19")],
        "thirdparties/36": {"id": "36", "name": "Open Law"},
        "thirdparties/87": {"id": "87", "name": "Cabrilog"},
        "thirdparties/19": {"id": "19", "name": "PREMIER MONDE SAS"},
    })
    data = json.loads(await server.dolibarr_cash_forecast())
    noms = {i["ref"]: (i["thirdparty"], i["thirdparty_id"], i["thirdparty_name"])
            for i in data["receivable"] + data["payable"]}
    assert noms == {
        "FA2403-0764": ("Open Law", 36, "Open Law"),
        "FA2406-0790": ("Open Law", 36, "Open Law"),
        "FA2306-0681": ("Cabrilog", 87, "Cabrilog"),
        "SI2603-0085": ("PREMIER MONDE SAS", 19, "PREMIER MONDE SAS"),
    }
    # Un tiers distinct n'est lu qu'une fois par appel.
    assert faux.appels.count("thirdparties/36") == 1


async def test_previsionnel_tiers_illisible_garde_la_facture(dolibarr, monkeypatch):
    monkeypatch.setattr(server, "_today_iso", lambda: "2026-11-30")
    dolibarr({
        "bankaccounts": [],
        "invoices": [a_regler("83", "FA2306-0681", "87")],
        "supplierinvoices": [],
        "thirdparties/87": erreur_http(403),
    })
    data = json.loads(await server.dolibarr_cash_forecast())
    ligne = data["receivable"][0]
    assert ligne["amount"] == 936.0
    assert ligne["thirdparty_id"] == 87
    assert ligne["thirdparty_name"] is None
    assert ligne["thirdparty_name_error"]
    assert "thirdparty_name" in ligne["unavailable_fields"]


# ---------------------------------------------------------------------------
# 3. dolibarr_get_thirdparty ne rend jamais un nom vide sans le dire
# ---------------------------------------------------------------------------


async def test_tiers_nom_lu_sur_lancien_champ_nom(dolibarr):
    dolibarr({"thirdparties/19": {"id": "19", "name": "", "nom": "PREMIER MONDE SAS"}})
    data = json.loads(await server.dolibarr_get_thirdparty(19))
    assert data["name"] == "PREMIER MONDE SAS"
    assert "name" not in data["unavailable_fields"]


async def test_tiers_sans_nom_le_signale(dolibarr):
    dolibarr({"thirdparties/19": {"id": "19", "name": "  "}})
    data = json.loads(await server.dolibarr_get_thirdparty(19))
    assert data["name"] is None
    assert "name" in data["unavailable_fields"]
    assert data["name_error"]


# ---------------------------------------------------------------------------
# 4. Dernière date de saisie en mode agrégé
# ---------------------------------------------------------------------------


def temps(ident, task, user, ts, seconds=3600):
    return {"fk_project": "9", "project_ref": "PJ2602-0009", "fk_task": str(task),
            "task_ref": None, "task_label": "Audit", "timespent_line_id": str(ident),
            "timespent_line_date": ts, "timespent_line_datehour": ts,
            "timespent_line_duration": str(seconds), "timespent_line_fk_user": str(user),
            "timespent_line_fk_product": None, "timespent_line_note": None}


def projet_temps(dolibarr):
    return dolibarr({
        "projects/42/tasks": [{"id": 1}, {"id": 2}],
        "tasks/1/timespent": [temps(10, 1, 5, FEVRIER), temps(11, 1, 7, AVRIL)],
        "tasks/2/timespent": [temps(20, 2, 5, MARS), temps(21, 2, 7, FEVRIER)],
    })


async def test_agregat_par_utilisateur_rend_la_derniere_date(dolibarr):
    projet_temps(dolibarr)
    data = json.loads(await server.dolibarr_list_time_entries(project_id=42, aggregate="user"))
    assert data["by_user"]["5"]["last_date"] == "2026-03-01"
    assert data["by_user"]["7"]["last_date"] == "2026-04-01"
    assert data["by_user"]["5"]["seconds"] == 7200


async def test_derniere_date_suit_le_curseur(dolibarr):
    projet_temps(dolibarr)
    page = json.loads(await server.dolibarr_list_time_entries(
        project_id=42, aggregate="user", task_limit=1))
    assert page["truncated"] is True
    assert page["by_user"]["7"]["last_date"] == "2026-04-01"
    fin = json.loads(await server.dolibarr_list_time_entries(
        project_id=42, aggregate="user", task_limit=1, cursor=page["next_cursor"]))
    assert fin["aggregates_complete"] is True
    # La date lue en page 1 survit à la page 2, qui ne la revoit pas.
    assert fin["by_user"]["7"]["last_date"] == "2026-04-01"
    assert fin["by_user"]["5"]["last_date"] == "2026-03-01"


async def test_derniere_date_par_mois_et_hors_agregat(dolibarr):
    projet_temps(dolibarr)
    mois = json.loads(await server.dolibarr_list_time_entries(project_id=42, aggregate="month"))
    assert mois["by_month"]["2026-02"]["last_date"] == "2026-02-12"
    detail = json.loads(await server.dolibarr_list_time_entries(project_id=42))
    assert detail["by_user"]["7"]["last_date"] == "2026-04-01"


async def test_fournisseur_sans_date_le_signale(monkeypatch):
    async def fournisseur(group_by, user_id, date_start, date_end):
        return {"rows": [{"user_id": 5, "login": "u5", "seconds": 7200, "entries": 2}],
                "scope": {"projects": "all"}, "source": "faux"}

    monkeypatch.setattr(server, "TIME_SUMMARY_PROVIDER", fournisseur)
    data = json.loads(await server.dolibarr_list_time_entries(aggregate="user"))
    assert data["by_user"]["5"]["last_date"] is None
    assert "last_date" in data["unavailable_fields"]
    assert data["last_date_unavailable"]


async def test_fournisseur_avec_date_la_rend(monkeypatch):
    async def fournisseur(group_by, user_id, date_start, date_end):
        return {"rows": [{"user_id": 5, "login": "u5", "seconds": 7200, "entries": 2,
                          "last_date": "2026-11-27 17:30:00"}],
                "scope": {"projects": "all"}, "source": "faux"}

    monkeypatch.setattr(server, "TIME_SUMMARY_PROVIDER", fournisseur)
    data = json.loads(await server.dolibarr_list_time_entries(aggregate="user"))
    assert data["by_user"]["5"]["last_date"] == "2026-11-27"
    assert "unavailable_fields" not in data


def test_version():
    # Minimum : le lot 1.8.21 (agenda, pages) se construit sur celui-ci.
    assert tuple(map(int, server.__version__.split("."))) >= (1, 8, 20)


def test_aucun_marqueur_de_conflit_dans_le_serveur():
    """Un marqueur de fusion laissé dans une docstring passe tous les autres tests : le
    30/11/2026, une ligne « >>>>>>> » restée dans la description de list_time_entries a
    été installée, puis retirée le jour même."""
    from pathlib import Path

    for ligne in Path(server.__file__).read_text(encoding="utf-8").splitlines():
        assert not ligne.lstrip().startswith(("<<<<<<< ", ">>>>>>> ", "||||||| ")), ligne
        assert ligne.strip() != "=======", ligne
