"""Collectifs : lister, créer, adresse d'une page (1.6.0).

Limite constatée le 11/11/2026 en créant le wiki Hermine : aucun outil ne
parlait à l'application Collectifs. Un MKCOL sous /.Collectifs/<nom> ne crée
qu'un dossier ordinaire ; l'identifiant d'URL (Hermine-25) et les membres
n'étaient pas lisibles, et la création passait par le navigateur.

Les réponses simulées reprennent la forme de l'API OCS de l'application
Collectives 4.x et de l'API des équipes (circles).
"""

from __future__ import annotations

import asyncio
import json
from urllib.parse import unquote, urlparse

import pytest

# `srv` vient de test_nextcloud, qui fixe l'environnement NEXTCLOUD_* avant d'importer le serveur.
from tests.test_nextcloud import mock_http, srv

_API = "/ocs/v2.php/apps/collectives/api/v1.0"
_CIRCLES = "/ocs/v2.php/apps/circles/circles"


def _ocs(data, status: int = 200, message: str = "OK"):
    body = {"ocs": {"meta": {"status": "ok" if status < 400 else "failure",
                             "statuscode": status, "message": message},
                    "data": data}}
    return status, json.dumps(body).encode("utf-8"), {"content-type": "application/json"}


HERMINE = {
    "id": 25, "slug": "Hermine", "circleId": "circ-hermine", "emoji": "📚",
    "name": "Hermine", "level": 9, "canEdit": True, "canShare": True,
    "pageMode": 0, "trashTimestamp": None,
}
ANCIEN = {
    "id": 3, "slug": None, "circleId": "circ-ancien", "emoji": None,
    "name": "Vieux wiki", "level": 1, "canEdit": False, "canShare": False,
}

MEMBERS = [
    {"userId": "bjean", "userType": 1, "displayName": "Benjamin Jean", "level": 9,
     "status": "Member", "circleId": "circ-hermine", "singleId": "s1"},
    {"userId": "equipe", "userType": 2, "displayName": "Équipe", "level": 1,
     "status": "Member", "circleId": "circ-hermine", "singleId": "s2"},
]

PAGES = [
    {"id": 100, "slug": None, "title": "Landing page", "fileName": "Readme.md",
     "filePath": "", "collectivePath": ".Collectifs/Hermine", "parentId": 0},
    {"id": 101, "slug": "Installation", "title": "Installation", "fileName": "Installation.md",
     "filePath": "", "collectivePath": ".Collectifs/Hermine", "parentId": 100},
    {"id": 102, "slug": "Guide-dusage", "title": "Guide d'usage", "fileName": "Readme.md",
     "filePath": "Guide d'usage", "collectivePath": ".Collectifs/Hermine", "parentId": 100},
    {"id": 103, "slug": "Etape-1", "title": "Étape 1", "fileName": "Étape 1.md",
     "filePath": "Guide d'usage", "collectivePath": ".Collectifs/Hermine", "parentId": 102},
]


class FakeCollectives:
    """Application Collectifs et équipes en mémoire."""

    def __init__(self, collectives=None, folder: str | None = "/.Collectifs",
                 members=None, pages=None) -> None:
        self.collectives = list(collectives if collectives is not None else [HERMINE, ANCIEN])
        self.folder = folder
        self.members = {"circ-hermine": list(MEMBERS if members is None else members),
                        "circ-ancien": []}
        self.pages = {25: list(PAGES if pages is None else pages), 3: []}
        self.fail: dict[str, tuple[int, str]] = {}

    def __call__(self, method, url, kwargs):
        # Le préfixe d'installation (NEXTCLOUD_URL avec sous-chemin) n'a pas d'importance ici.
        path = unquote(urlparse(url).path)
        path = path[path.index("/ocs/"):] if "/ocs/" in path else path
        for key, (status, message) in self.fail.items():
            if key in path:
                return _ocs([], status, message)
        if path == f"{_API}/collectives" and method == "GET":
            return _ocs({"collectives": self.collectives})
        if path == f"{_API}/collectives" and method == "POST":
            payload = kwargs["json"]
            if any(c["name"] == payload["name"] for c in self.collectives):
                return _ocs([], 400, "A collective with this name already exists")
            new = {"id": 26, "slug": payload["name"].replace(" ", "-"), "circleId": "circ-new",
                   "emoji": payload.get("emoji"), "name": payload["name"], "level": 9,
                   "canEdit": True, "canShare": True}
            self.collectives.append(new)
            self.members["circ-new"] = [
                {"userId": "alice", "userType": 1, "displayName": "Alice", "level": 9,
                 "status": "Member"}]
            return _ocs({"collective": new, "info": ""})
        if path == f"{_API}/settings/user/user_folder":
            return _ocs({"user_folder": self.folder or ""})
        if path.startswith(f"{_API}/collectives/") and path.endswith("/pages"):
            cid = int(path.split("/")[-2])
            return _ocs({"pages": self.pages.get(cid, [])})
        if path.startswith(_CIRCLES) and path.endswith("/members/multi") and method == "POST":
            circle = path.split("/")[-3]
            for m in kwargs["json"]["members"]:
                self.members[circle].append({"userId": m["id"], "userType": m["type"],
                                             "displayName": m["id"], "level": 1,
                                             "status": "Member"})
            return _ocs(self.members[circle])
        if path.startswith(_CIRCLES) and path.endswith("/members") and method == "GET":
            return _ocs(self.members.get(path.split("/")[-2], []))
        return 404, b"", {}


APP = "https://cloud.example.test/apps/collectives/"


@pytest.fixture(autouse=True)
def _url(monkeypatch):
    # D'autres modules de la suite fixent NEXTCLOUD_URL autrement : la figer ici.
    monkeypatch.setattr(srv, "_NC_URL", "https://cloud.example.test")


def call(tool, **kwargs) -> dict:
    return json.loads(asyncio.run(getattr(srv, tool)(**kwargs)))


# ── nextcloud_list_collectives ───────────────────────────────────────────


class TestListCollectives:
    def test_reproduction_hermine_identifiant_url_et_membres_lisibles(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_list_collectives")
        assert out["count"] == 2
        assert out["collectives_folder"] == "/.Collectifs"
        hermine = out["collectives"][0]
        assert hermine["url_path"] == "Hermine-25"
        assert hermine["url"] == APP + "Hermine-25"
        assert hermine["folder"] == "/.Collectifs/Hermine"
        assert hermine["level"] == "owner"
        assert hermine["members"] == [
            {"id": "bjean", "display_name": "Benjamin Jean", "type": "user",
             "level": "owner", "status": "Member"},
            {"id": "equipe", "display_name": "Équipe", "type": "group",
             "level": "member", "status": "Member"},
        ]

    def test_collectif_sans_slug_garde_son_nom_dans_l_url(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_list_collectives", include_members=False)
        ancien = out["collectives"][1]
        assert ancien["url_path"] == "Vieux wiki"
        assert ancien["url"].endswith("/apps/collectives/Vieux%20wiki")
        assert "members" not in ancien

    def test_sans_membres_un_seul_appel_d_equipe_n_est_fait(self) -> None:
        with mock_http(FakeCollectives()) as calls:
            call("nextcloud_list_collectives", include_members=False)
        assert not any("/apps/circles/" in c["url"] for c in calls)

    def test_en_tete_ocs_envoye(self) -> None:
        with mock_http(FakeCollectives()) as calls:
            call("nextcloud_list_collectives", include_members=False)
        assert all(c["headers"].get("OCS-APIRequest") == "true" for c in calls)

    def test_equipe_illisible_n_empeche_pas_la_liste(self) -> None:
        fake = FakeCollectives()
        fake.fail["/circ-hermine/members"] = (403, "Insufficient rights")
        with mock_http(fake):
            out = call("nextcloud_list_collectives")
        hermine = out["collectives"][0]
        assert hermine["members"] is None
        assert "403" in hermine["members_error"]
        assert "Insufficient rights" in hermine["members_error"]
        assert out["collectives"][1]["members"] == []

    def test_dossier_non_defini_annonce_sans_deviner(self) -> None:
        with mock_http(FakeCollectives(folder=None)):
            out = call("nextcloud_list_collectives", include_members=False)
        assert out["collectives_folder"] is None
        assert out["collectives"][0]["folder"] is None
        assert "non défini" in out["warning"]

    def test_application_absente_nommee(self) -> None:
        with mock_http(lambda m, u, k: (404, b"", {})):
            out = call("nextcloud_list_collectives")
        assert "404" in out["error"]
        assert "Collectifs est peut-être absente" in out["error"]

    def test_message_ocs_extrait_de_l_enveloppe(self) -> None:
        fake = FakeCollectives()
        fake.fail[f"{_API}/collectives"] = (403, "Guests are not allowed")
        with mock_http(fake):
            out = call("nextcloud_list_collectives")
        assert "Erreur HTTP 403 : Guests are not allowed" in out["error"]


# ── nextcloud_create_collective ──────────────────────────────────────────


class TestCreateCollective:
    def test_creation_par_l_api_et_non_par_mkcol(self) -> None:
        fake = FakeCollectives()
        with mock_http(fake) as calls:
            out = call("nextcloud_create_collective", name="Wiki test", emoji="🧪")
        assert out["ok"] is True
        post = next(c for c in calls if c["method"] == "POST")
        assert post["url"].endswith(f"{_API}/collectives")
        assert post["json"] == {"name": "Wiki test", "emoji": "🧪"}
        assert not any(c["method"] == "MKCOL" for c in calls)
        col = out["collective"]
        assert col["id"] == 26
        assert col["url"] == APP + "Wiki-test-26"
        assert col["folder"] == "/.Collectifs/Wiki test"
        assert "members_added" not in out

    def test_emoji_absent_non_envoye(self) -> None:
        with mock_http(FakeCollectives()) as calls:
            call("nextcloud_create_collective", name="Sobre")
        post = next(c for c in calls if c["method"] == "POST")
        assert post["json"] == {"name": "Sobre"}

    def test_membres_ajoutes_a_l_equipe_et_relus(self) -> None:
        fake = FakeCollectives()
        with mock_http(fake) as calls:
            out = call("nextcloud_create_collective", name="Wiki test",
                       members=["bob", "user:carol", "group:inno3", "team:circ-x"])
        multi = next(c for c in calls if c["url"].endswith("/members/multi"))
        assert "/apps/circles/circles/circ-new/members/multi" in multi["url"]
        assert multi["json"] == {"members": [
            {"id": "bob", "type": 1}, {"id": "carol", "type": 1},
            {"id": "inno3", "type": 2}, {"id": "circ-x", "type": 16}]}
        assert out["members_added"] is True
        assert [m["id"] for m in out["members"]] == ["alice", "bob", "carol", "inno3", "circ-x"]

    def test_membre_mal_forme_refuse_avant_toute_ecriture(self) -> None:
        with mock_http(FakeCollectives()) as calls:
            out = call("nextcloud_create_collective", name="Wiki", members=["group:"])
        assert "mal formé" in out["error"]
        assert calls == []

    def test_nom_vide_refuse_sans_appel(self) -> None:
        with mock_http(FakeCollectives()) as calls:
            out = call("nextcloud_create_collective", name="  ")
        assert "obligatoire" in out["error"]
        assert calls == []

    def test_nom_deja_pris_message_de_l_application(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_create_collective", name="Hermine")
        assert "400" in out["error"]
        assert "already exists" in out["error"]

    def test_echec_des_membres_apres_creation_ne_masque_pas_le_collectif(self) -> None:
        fake = FakeCollectives()
        fake.fail["/members/multi"] = (403, "Member cannot be added")
        with mock_http(fake):
            out = call("nextcloud_create_collective", name="Wiki test", members=["bob"])
        assert out["ok"] is True
        assert out["collective"]["id"] == 26
        assert out["members_added"] is False
        assert "Member cannot be added" in out["members_error"]
        # Le journal rappelle que la création a bien été appliquée.
        assert "POST" in out["members_error"]
        assert "ne pas rejouer la création" in out["warning"]
        assert out["members_requested"] == [{"id": "bob", "type": 1}]

    def test_creation_jamais_rejouee_apres_reponse_perdue(self) -> None:
        import httpx
        attempts = []

        def handler(method, url, kwargs):
            attempts.append(method)
            raise httpx.ReadError("")

        with mock_http(handler):
            out = call("nextcloud_create_collective", name="Wiki")
        assert attempts == ["POST"]
        assert "inconnu" in out["error"]
        assert "nextcloud_list_collectives" in out["error"]


# ── nextcloud_get_collective_page_url ────────────────────────────────────


class TestPageUrl:
    @pytest.mark.parametrize("ref", ["Hermine", "hermine", "25", "Hermine-25"])
    def test_collectif_par_nom_id_ou_segment(self, ref) -> None:
        with mock_http(FakeCollectives()) as calls:
            out = call("nextcloud_get_collective_page_url", collective=ref)
        assert out["url"] == APP + "Hermine-25"
        assert out["page"] is None
        assert out["collective"]["folder"] == "/.Collectifs/Hermine"
        assert not any(c["url"].endswith("/pages") for c in calls)

    def test_page_par_chemin_webdav_complet(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path="/.Collectifs/Hermine/Installation.md")
        assert out["url"] == (APP +
                              "Hermine-25/Installation-101")
        assert out["page"]["id"] == 101
        assert out["page"]["path"] == "/.Collectifs/Hermine/Installation.md"

    @pytest.mark.parametrize("path", ["Installation.md", "Installation", "./Installation.md"])
    def test_page_par_chemin_relatif_extension_facultative(self, path) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path=path)
        assert out["page"]["id"] == 101

    def test_page_avec_sous_pages_trouvee_par_son_dossier(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path="Guide d'usage")
        assert out["page"]["id"] == 102
        assert out["url"].endswith("/Hermine-25/Guide-dusage-102")

    def test_sous_page_accentuee_par_id(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_id=103)
        assert out["page"]["path"] == "/.Collectifs/Hermine/Guide d'usage/Étape 1.md"
        assert out["url"].endswith("/Hermine-25/Etape-1-103")

    def test_chemin_en_forme_nfd_reconnu(self) -> None:
        import unicodedata
        nfd = unicodedata.normalize("NFD", "Guide d'usage/Étape 1.md")
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path=nfd)
        assert out["page"]["id"] == 103

    def test_id_et_chemin_incoherents_refuses(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path="Installation.md", page_id=103)
        assert "introuvable" in out["error"]

    def test_page_absente_le_dit_et_compte_les_pages(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path="Inexistante.md")
        assert "Page introuvable" in out["error"]
        assert out["pages_scanned"] == 4

    def test_collectif_inconnu_liste_les_collectifs(self) -> None:
        with mock_http(FakeCollectives()):
            out = call("nextcloud_get_collective_page_url", collective="Dolibarr")
        assert "Collectif introuvable" in out["error"]
        assert {"id": 25, "name": "Hermine", "url_path": "Hermine-25"} in out["available"]

    def test_collectif_sans_slug_adresse_par_titre_et_fileid(self) -> None:
        pages = [
            {"id": 7, "slug": None, "title": "Landing page", "fileName": "Readme.md",
             "filePath": "", "collectivePath": ".Collectifs/Vieux wiki", "parentId": 0},
            {"id": 8, "slug": None, "title": "Notes", "fileName": "Notes.md",
             "filePath": "Dossier", "collectivePath": ".Collectifs/Vieux wiki", "parentId": 9},
        ]
        fake = FakeCollectives()
        fake.pages[3] = pages
        with mock_http(fake):
            accueil = call("nextcloud_get_collective_page_url", collective="Vieux wiki",
                           page_path="Readme.md")
            notes = call("nextcloud_get_collective_page_url", collective="3",
                         page_path="Dossier/Notes")
        assert accueil["url"] == APP + "Vieux%20wiki"
        assert notes["url"] == (APP +
                                "Vieux%20wiki/Dossier/Notes?fileId=8")

    def test_dossier_inconnu_chemin_relatif_repli_sur_collective_path(self) -> None:
        with mock_http(FakeCollectives(folder=None)):
            out = call("nextcloud_get_collective_page_url", collective="Hermine",
                       page_path="Installation.md")
        assert out["page"]["id"] == 101
        assert "non défini" in out["warning"]


class TestDocstrings:
    @pytest.mark.parametrize("tool", [
        "nextcloud_list_collectives", "nextcloud_create_collective",
        "nextcloud_get_collective_page_url"])
    def test_pages_documentees_comme_fichiers_markdown(self, tool) -> None:
        doc = getattr(srv, tool).__doc__
        assert "Markdown" in doc
        assert "nextcloud_upload_file" in doc or "outils de fichiers" in doc

    def test_create_folder_n_est_pas_l_outil(self) -> None:
        assert "nextcloud_create_folder" in srv.nextcloud_create_collective.__doc__
