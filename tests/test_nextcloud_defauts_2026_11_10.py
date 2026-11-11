"""Défauts constatés le 10/11/2026 en classant une attestation reçue par mail.

1. nextcloud_upload_file(local_path=...) ne cherchait que sous NEXTCLOUD_UPLOAD_DIR.
   Configurée sur le dossier synchronisé, cette racine excluait la racine de
   téléchargement où les connecteurs mail déposent leurs pièces jointes : un PDF
   de 260 Ko ne pouvait être déposé qu'en base64, ce qui est impraticable.
2. nextcloud_search(path=...) filtrait la seule première page serveur : 25 entrées
   hors du chemin donnaient count=0, lisible comme « rien sous ce chemin ».
"""

from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import pytest

# `srv` vient de test_nextcloud, qui fixe l'environnement NEXTCLOUD_* avant d'importer le serveur.
from tests.test_nextcloud import _FakeNextcloud, _pdf_bytes, mock_http, search, srv, upload

# ── 1. Racine d'envoi et racine de téléchargement ────────────────────────


@pytest.fixture
def roots(tmp_path, monkeypatch):
    sync = tmp_path / "Sync"
    downloads = tmp_path / "Downloads"
    sync.mkdir()
    downloads.mkdir()
    monkeypatch.setattr(srv, "_NC_UPLOAD_DIR", str(sync))
    monkeypatch.setattr(srv, "_NC_DOWNLOAD_DIR", str(downloads))
    return sync, downloads


class TestUploadDepuisLaRacineDeTelechargement:
    def test_piece_jointe_imap_televersee_sans_passer_par_le_dossier_synchronise(
        self, roots
    ) -> None:
        """Reproduction exacte du 10/11 : fichier écrit sous la racine de téléchargement."""
        _sync, downloads = roots
        pdf = _pdf_bytes(260 * 1024)
        (downloads / "arte-attestation-2026-11-10").mkdir()
        (downloads / "arte-attestation-2026-11-10" / "attestation.pdf").write_bytes(pdf)
        nc = _FakeNextcloud()
        with mock_http(nc):
            out = upload(
                path="/01_Administration_Generale/attestation.pdf",
                local_path="arte-attestation-2026-11-10/attestation.pdf",
                overwrite=False,
            )
        assert out["ok"] is True, out
        assert nc.files["/01_Administration_Generale/attestation.pdf"] == pdf
        assert out["local_root"] == str(downloads)

    def test_la_racine_d_envoi_reste_prioritaire(self, roots) -> None:
        sync, downloads = roots
        (sync / "a.txt").write_bytes(b"sync")
        (downloads / "a.txt").write_bytes(b"downloads")
        nc = _FakeNextcloud()
        with mock_http(nc):
            out = upload(path="/Depot/a.txt", local_path="a.txt")
        assert nc.files["/Depot/a.txt"] == b"sync"
        assert out["local_root"] == str(sync)

    def test_fichier_absent_partout_annonce_les_deux_racines(self, roots) -> None:
        sync, downloads = roots
        with mock_http(_FakeNextcloud()) as calls:
            out = upload(path="/Depot/x.pdf", local_path="absent.pdf")
        assert "introuvable" in out["error"]
        # Clés historiques conservées, liste complète ajoutée.
        assert out["upload_root"] == str(sync)
        assert out["upload_roots"] == [str(sync), str(downloads)]
        assert str(downloads) in out["error"]
        assert calls == []

    def test_racines_confondues_ne_sont_pas_dupliquees(self, tmp_path, monkeypatch) -> None:
        monkeypatch.setattr(srv, "_NC_UPLOAD_DIR", str(tmp_path))
        monkeypatch.setattr(srv, "_NC_DOWNLOAD_DIR", str(tmp_path))
        assert srv._upload_roots() == [str(tmp_path)]

    def test_symlink_sortant_de_la_racine_de_telechargement_refuse(
        self, roots, tmp_path
    ) -> None:
        _sync, downloads = roots
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.txt").write_bytes(b"secret")
        (downloads / "escape").symlink_to(outside, target_is_directory=True)
        with mock_http(_FakeNextcloud()) as calls:
            out = upload(path="/Depot/x", local_path="escape/secret.txt")
        assert "sort de la racine" in out["error"]
        assert calls == []

    def test_save_dirs_restent_hors_lecture(self, roots, tmp_path, monkeypatch) -> None:
        """Élargir l'écriture (NEXTCLOUD_SAVE_DIRS) n'élargit toujours pas la lecture."""
        mission = tmp_path / "mission"
        mission.mkdir()
        (mission / "secret.txt").write_bytes(b"secret")
        monkeypatch.setattr(srv, "_NC_SAVE_DIRS", [str(mission)])
        assert str(mission) not in srv._upload_roots()

    def test_docstring_annonce_les_deux_racines(self) -> None:
        doc = srv.nextcloud_upload_file.__doc__ or ""
        assert "NEXTCLOUD_UPLOAD_DIR" in doc and "NEXTCLOUD_DOWNLOAD_DIR" in doc
        assert "NEXTCLOUD_SAVE_DIRS" in doc


# ── 2. Filtre path appliqué après pagination ─────────────────────────────


def _entry(i: int, folder: str) -> dict:
    return {"title": f"attestation-{i}.pdf", "attributes": {"path": f"{folder}/attestation-{i}.pdf"}}


def paged_handler(pages: dict[str, tuple[list[dict], str | None]]):
    """Réponse Unified Search selon le curseur reçu ("" pour la première page)."""
    def _handler(method, url, kwargs):
        params = kwargs.get("params") or parse_qs(urlparse(str(url)).query)
        cursor = params.get("cursor", "")
        if isinstance(cursor, list):
            cursor = cursor[0]
        entries, next_cursor = pages[str(cursor)]
        data: dict = {"entries": entries}
        if next_cursor is not None:
            data["cursor"] = next_cursor
        body = {"ocs": {"meta": {"status": "ok"}, "data": data}}
        return 200, json.dumps(body).encode("utf-8"), {"content-type": "application/json"}
    return _handler


FULL = srv._SEARCH_LIMIT


class TestSearchPathFilterPagination:
    def test_page_entierement_filtree_poursuit_la_pagination(self) -> None:
        """Reproduction du 10/11 : 25 entrées hors chemin, la cible en page 2."""
        pages = {
            "": ([_entry(i, "/Autre") for i in range(FULL)], "25"),
            "25": ([_entry(100, "/01_Administration_Generale")], None),
        }
        with mock_http(paged_handler(pages)) as calls:
            out = search(query="attestation", path="/01_Administration_Generale")
        assert out["count"] == 1
        assert out["results"][0]["path"] == "/01_Administration_Generale/attestation-100.pdf"
        assert out["server_entries"] == FULL + 1
        assert out["pages_scanned"] == 2
        assert out["truncated"] is False
        assert out["conclusive"] is True
        assert len(calls) == 2

    def test_zero_non_concluant_est_signale(self, monkeypatch) -> None:
        monkeypatch.setattr(srv, "_SEARCH_MAX_PAGES", 2)
        pages = {
            "": ([_entry(i, "/Autre") for i in range(FULL)], "25"),
            "25": ([_entry(i, "/Autre") for i in range(FULL, 2 * FULL)], "50"),
        }
        with mock_http(paged_handler(pages)) as calls:
            out = search(query="attestation", path="/01_Administration_Generale")
        assert out["count"] == 0
        assert out["truncated"] is True
        assert out["conclusive"] is False
        assert out["cursor"] == "50"
        assert "warning" in out and "cursor" in out["warning"]
        assert len(calls) == 2

    def test_page_filtree_complete_s_arrete_et_rend_le_curseur(self) -> None:
        pages = {
            "": ([_entry(i, "/Cible") for i in range(FULL)], "25"),
            "25": ([_entry(99, "/Cible")], None),
        }
        with mock_http(paged_handler(pages)) as calls:
            out = search(query="attestation", path="/Cible")
        assert out["count"] == FULL
        assert out["cursor"] == "25"
        assert len(calls) == 1

    def test_curseur_qui_ne_progresse_pas_arrete_la_boucle(self) -> None:
        pages = {
            "": ([_entry(i, "/Autre") for i in range(FULL)], "25"),
            "25": ([_entry(i, "/Autre") for i in range(FULL)], "25"),
        }
        with mock_http(paged_handler(pages)) as calls:
            out = search(query="attestation", path="/Cible")
        assert len(calls) == 2
        assert out["conclusive"] is False

    def test_sans_filtre_une_seule_page(self) -> None:
        """Sans path, le comportement historique est inchangé : une page, un curseur."""
        pages = {"": ([_entry(i, "/Autre") for i in range(FULL)], "25")}
        with mock_http(paged_handler(pages)) as calls:
            out = search(query="attestation")
        assert len(calls) == 1
        assert out["truncated"] is True and out["cursor"] == "25"

    def test_docstring_documente_la_portee_du_filtre(self) -> None:
        doc = srv.nextcloud_search.__doc__ or ""
        assert "conclusive" in doc
        assert "pages_scanned" in doc
