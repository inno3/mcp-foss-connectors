# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 inno³ and contributors
"""
Serveur MCP générique pour Nextcloud (WebDAV + OCS).

Auth  : HTTP Basic Auth avec Application Password Nextcloud.
APIs  : WebDAV (/remote.php/dav/files/{user}/) pour les fichiers,
        OCS (/ocs/v2.php/...) pour le partage et les informations utilisateur.
"""

import asyncio
import base64
import binascii
import fnmatch
import hashlib
import html
import json
import logging
import mimetypes
import os
import posixpath
import re
import unicodedata
import urllib.parse
import xml.etree.ElementTree as ET
from collections.abc import Callable
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("nextcloud-mcp")

mcp = FastMCP("nextcloud")

_NC_URL: str = os.environ.get("NEXTCLOUD_URL", "").rstrip("/")
_NC_USER: str = os.environ.get("NEXTCLOUD_USER", "")
_NC_PASSWORD: str = os.environ.get("NEXTCLOUD_APP_PASSWORD", "")

_MAX_RETRIES = 2
_RETRY_DELAY = 1.0
_MAX_FILE_SIZE = 100 * 1024  # 100 KB pour le téléchargement de fichiers texte

# Pagination de nextcloud_list_files. Un PROPFIND sur un dossier de travail réel
# produisait ~123 000 caractères de JSON, au-delà de ce qu'une réponse d'outil
# peut porter : la réponse partait entière ou pas du tout, sans recours.
_DEFAULT_LIST_LIMIT = 100
_MAX_LIST_LIMIT = 1000

def _is_absolute_setting(value: str) -> bool:
    """Un dossier de réglage doit être absolu ou en `~`.

    Relatif, il se jugerait depuis le répertoire courant du processus, que personne
    ne choisit. Claude Desktop transmet aussi `${user_config.x}` tel quel quand un
    réglage optionnel sans valeur par défaut n'est pas renseigné : constaté le
    06/11/2026, ce texte devenait la racine de téléchargement.
    """
    return os.path.isabs(value) or value.startswith("~")


def _configured_dir(name: str) -> str:
    """Dossier lu dans l'environnement, vide s'il n'est pas utilisable."""
    value = os.environ.get(name, "").strip()
    if value and not _is_absolute_setting(value):
        logger.warning("%s : dossier relatif ou gabarit non résolu ignoré : %s", name, value)
        return ""
    return value


def _configured_int(name: str, default: int) -> int:
    """Entier lu dans l'environnement : une valeur illisible ne fait pas échouer l'import."""
    value = os.environ.get(name, "").strip()
    if value.isdigit():
        return int(value)
    if value:
        logger.warning("%s : valeur non numérique ignorée : %s", name, value)
    return default


# Racine des chemins relatifs de nextcloud_download_file save_path, et première
# racine autorisée pour une écriture locale. Sans ce garde-fou, le serveur écrase
# n'importe quel fichier accessible à son utilisateur (~/.ssh/authorized_keys, un
# .env…) sur simple instruction d'un modèle.
_NC_DOWNLOAD_DIR = _configured_dir("NEXTCLOUD_DOWNLOAD_DIR") or os.path.join(
    os.path.expanduser("~"), "Downloads"
)


def _parse_dir_list(raw: str) -> list[str]:
    """Découpe une liste de dossiers à la manière de PATH, absolus ou en `~` seulement."""
    items = [item.strip() for item in (raw or "").split(os.pathsep) if item.strip()]
    kept = [item for item in items if _is_absolute_setting(item)]
    for ignored in set(items) - set(kept):
        logger.warning("NEXTCLOUD_SAVE_DIRS : dossier relatif ou gabarit non résolu ignoré : %s",
                       ignored)
    return kept


# Autres dossiers où save_path peut écrire, à la manière de PATH. L'autorisation
# reste explicite et distincte de NEXTCLOUD_UPLOAD_DIR : pouvoir lire un dossier
# pour l'envoyer ne donne pas le droit d'y écrire.
_NC_SAVE_DIRS = _parse_dir_list(os.environ.get("NEXTCLOUD_SAVE_DIRS", ""))
# Plafond par fichier écrit sur disque, distinct de _MAX_FILE_SIZE qui ne borne
# que ce qui remonte dans le contexte.
_MAX_SAVE_BYTES = _configured_int("NEXTCLOUD_MAX_SAVE_BYTES", 25 * 1024 * 1024)
# Une requête qui apporte des octets n'est pas un échec. Cette borne n'arrête donc
# qu'un serveur qui en rendrait quelques-uns à chaque fois, au-delà de ce qu'un
# appel d'outil peut attendre.
_MAX_DOWNLOAD_RESUMES = 64

# Racine autorisée pour toute LECTURE locale (nextcloud_upload_file local_path).
# Même garde-fou que pour l'écriture, dans l'autre sens : sans lui, un chemin
# dicté par un modèle exfiltre n'importe quel fichier lisible par le processus
# (~/.ssh/id_rsa, un .env) vers un dossier Nextcloud éventuellement partagé.
# Par défaut la même racine que les téléchargements, pour n'avoir qu'un dossier
# à surveiller.
_NC_UPLOAD_DIR = _configured_dir("NEXTCLOUD_UPLOAD_DIR") or _NC_DOWNLOAD_DIR
# Plafond par fichier téléversé, toutes sources confondues. Le corps du PUT
# étant construit en mémoire, ce plafond borne aussi la RAM.
_MAX_UPLOAD_BYTES = _configured_int("NEXTCLOUD_MAX_UPLOAD_BYTES", 25 * 1024 * 1024)

# mimetypes lit les tables du système : sur un hôte minimal (conteneur), les
# formats bureautiques peuvent manquer et tout finirait en octet-stream. Cette
# table de repli rend la déduction indépendante de la machine.
_EXTRA_MIME_TYPES = {
    ".odt": "application/vnd.oasis.opendocument.text",
    ".ods": "application/vnd.oasis.opendocument.spreadsheet",
    ".odp": "application/vnd.oasis.opendocument.presentation",
    ".odg": "application/vnd.oasis.opendocument.graphics",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    ".pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    ".pdf": "application/pdf",
    ".md": "text/markdown",
}

# Plafond serveur de l'Unified Search : Nextcloud ramène tout `limit` supérieur
# à cette valeur. Le demander explicitement permet de détecter la troncature
# (nombre d'entrées == plafond) au lieu de la subir en silence.
_SEARCH_LIMIT = 25
# Pages serveur lues au plus par appel quand un filtre `path` est donné : le
# filtre étant appliqué côté client, une page peut sortir vide alors que la
# suite contient des résultats. La borne garde l'appel court ; au-delà, la
# réponse rend un curseur et `conclusive=false`.
_SEARCH_MAX_PAGES = 8

# ---------------------------------------------------------------------------
# Helpers URL
# ---------------------------------------------------------------------------


def _webdav_url(path: str) -> str:
    """Construit l'URL WebDAV pour un chemin donné."""
    if not _NC_URL or not _NC_USER:
        raise ValueError("NEXTCLOUD_URL et NEXTCLOUD_USER doivent être configurés.")
    clean = path.lstrip("/")
    encoded = "/".join(urllib.parse.quote(seg, safe="") for seg in clean.split("/")) if clean else ""
    base = f"{_NC_URL}/remote.php/dav/files/{urllib.parse.quote(_NC_USER, safe='')}"
    return f"{base}/{encoded}" if encoded else base + "/"


def _ocs_url(endpoint: str) -> str:
    """Construit l'URL OCS pour un endpoint donné."""
    if not _NC_URL:
        raise ValueError("NEXTCLOUD_URL doit être configuré.")
    return f"{_NC_URL}/ocs/v2.php/{endpoint.lstrip('/')}"


def _destination_header(path: str) -> str:
    """Retourne le header Destination complet pour MOVE/COPY."""
    return _webdav_url(path)


# ---------------------------------------------------------------------------
# Helpers HTTP
# ---------------------------------------------------------------------------


def _auth() -> tuple[str, str]:
    """Retourne le tuple (user, password) pour httpx Basic Auth."""
    if not _NC_USER or not _NC_PASSWORD:
        raise ValueError("NEXTCLOUD_USER et NEXTCLOUD_APP_PASSWORD doivent être configurés.")
    return (_NC_USER, _NC_PASSWORD)


# Méthodes rejouables une fois la requête émise. PROPFIND en fait partie : il
# porte un corps de requête, mais c'est la lecture de WebDAV. Les autres verbes
# WebDAV ne se rejouent pas — un MOVE, un DELETE ou un MKCOL rejoué après une
# réponse perdue répond 404 ou 405 sur une opération qui avait pourtant abouti,
# et un POST de partage crée un SECOND lien public, avec son propre jeton.
_IDEMPOTENT_METHODS = {"GET", "HEAD", "OPTIONS", "PROPFIND"}

#: Ce que signifie chaque famille d'exception httpx quand elle arrive sans
#: message : c'est le cas courant (ReadError depuis une fin de flux, ReadTimeout
#: depuis un TimeoutError nu), et « Erreur : » suivi de rien était tout ce que
#: l'appelant recevait.
_TRANSPORT_DEFAULT_DETAIL = {
    "ReadError": "connexion coupée par le serveur avant la réponse",
    "ReadTimeout": "délai de lecture dépassé",
    "WriteTimeout": "délai d'écriture dépassé",
    "ConnectTimeout": "délai de connexion dépassé",
    "ConnectError": "connexion impossible",
    "PoolTimeout": "délai d'attente d'une connexion dépassé",
    "RemoteProtocolError": "réponse HTTP mal formée ou interrompue",
    "WriteError": "connexion coupée pendant l'envoi de la requête",
    "CloseError": "échec de fermeture de la connexion",
    "LocalProtocolError": "requête HTTP mal formée",
    "ProxyError": "échec de connexion au proxy",
    "UnsupportedProtocol": "protocole HTTP non pris en charge",
}

# MCP lance chaque appel d'outil dans une tâche distincte. Une tâche enfant
# hérite du contexte : l'identité de la tâche évite qu'elle hérite aussi des
# écritures du parent et les attribue à tort à son propre appel.
_applied_writes: ContextVar["tuple[asyncio.Task[Any], list[str]] | None"] = ContextVar(
    "nextcloud_applied_writes", default=None,
)


def _write_journal() -> list[str]:
    """Journal propre à l'appel d'outil, vide hors d'une tâche asyncio."""
    try:
        task = asyncio.current_task()
    except RuntimeError:
        return []
    if task is None:
        return []
    journal = _applied_writes.get()
    if journal is None or journal[0] is not task:
        journal = (task, [])
        _applied_writes.set(journal)
    return journal[1]


#: Racine WebDAV d'un compte. Le nom d'utilisateur est reconnu par sa position
#: et non comparé à `_NC_USER` : les deux sont les mêmes en pratique, mais le
#: module lit la configuration une seule fois, à l'import, et faire dépendre
#: un libellé de cette lecture le rend faux dès qu'elle change.
_DAV_ROOT_RE = re.compile(r"^/remote\.php/dav/files/[^/]+")


def _request_label(method: str, url: str) -> str:
    """Nomme la requête par son chemin Nextcloud, sans l'hôte ni le préfixe DAV.

    Un message d'erreur n'a pas à citer l'instance, et le chemin seul reste
    lisible quand plusieurs écritures sont listées côte à côte.
    """
    path = urllib.parse.unquote(urllib.parse.urlparse(url).path)
    if _DAV_ROOT_RE.match(path):
        path = _DAV_ROOT_RE.sub("", path, count=1) or "/"
    elif path.startswith("/ocs/"):
        path = path[len("/ocs/"):]
    return f"{method.upper()} {path or '/'}"


def _append_sentence(base: str, extra: str) -> str:
    """Enchaîne deux phrases sans les souder : un message sabre/DAV finit
    rarement par un point, et « could not be located Etat » se lit mal."""
    if not extra:
        return base
    base = base.rstrip()
    if base and base[-1] not in ".!?;:":
        base += "."
    return base + extra


def _write_state_message(write_state: str, label: str) -> str:
    """Précise le risque de rejouer la requête qui vient d'échouer."""
    if write_state == "non_appliquee":
        return (f" Écriture {label} non appliquée : rejouer cette requête est sans "
                "risque de doublon.")
    if write_state == "inconnu":
        return (f" État de l'écriture {label} inconnu : écriture non rejouée "
                "automatiquement, Nextcloud a pu la traiter avant de perdre la "
                "réponse ; relire la ressource avant de rejouer.")
    return ""


class NextcloudTransportError(RuntimeError):
    """Échec réseau définitif, nommé même quand l'exception httpx est vide.

    Sans elle, un `httpx.ReadError` vide ou un `ReadTimeout` sans message se
    rendaient à l'appelant en « Erreur : » nu, et rien ne distinguait un mot de
    passe d'application révoqué d'une connexion coupée.
    """

    def __init__(self, kind: str, label: str, attempts: int,
                 replayable: bool, detail: str = ""):
        self.kind = kind
        self.label = label
        self.attempts = attempts
        self.replayable = replayable
        self.detail = detail.strip() or _TRANSPORT_DEFAULT_DETAIL.get(
            kind, "échec du transport HTTP")
        idempotent = label.split(" ", 1)[0] in _IDEMPOTENT_METHODS
        self.write_state = (
            "sans_objet" if idempotent
            else "non_appliquee" if replayable else "inconnu"
        )
        tail = _write_state_message(self.write_state, label)
        if self.write_state == "sans_objet":
            tail = (" Rejouer l'appel plus tard, et vérifier la disponibilité de "
                    "Nextcloud si l'erreur persiste.")
        count = "tentative" if attempts == 1 else "tentatives"
        super().__init__(
            f"{kind} sur {label} ({self.detail}) après {attempts} {count}.{tail}")


async def _request(
    method: str,
    url: str,
    extra_headers: dict | None = None,
    raw_response: bool = False,
    **kwargs: Any,
) -> Any:
    """Appel HTTP avec rejeu et backoff exponentiel.

    Les lectures — GET, HEAD, OPTIONS et PROPFIND, qui est la lecture de WebDAV
    malgré son corps de requête — sont rejouées après toute erreur de transport
    et sur un HTTP 5xx. Une écriture n'est rejouée que si la connexion n'a
    jamais abouti (ConnectError, ConnectTimeout) : une fois la requête partie,
    Nextcloud a pu la traiter avant de perdre la réponse, et un POST de partage
    rejoué crée un second lien public, avec son propre jeton, que personne ne
    sait actif.

    Limite : une écriture partie dont la réponse est perdue laisse un état que
    le client ne peut pas trancher. Ni WebDAV ni OCS n'exposent de clef
    d'idempotence ou d'identifiant de requête à vérifier ; il faut relire la
    ressource — `nextcloud_get_file_info` pour un dépôt, `nextcloud_list_shares`
    pour un partage — avant de rejouer, et c'est exactement ce que veut dire
    « inconnu ». Le journal rappelle en outre les écritures déjà réussies dans
    le même appel d'outil.
    """
    headers = {
        "Accept": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)

    label = _request_label(method, url)
    idempotent = method.upper() in _IDEMPOTENT_METHODS
    journal = _write_journal()
    last_exc: Exception | None = None
    for attempt in range(_MAX_RETRIES + 1):
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                logger.info("%s %s (tentative %d)", method, url, attempt + 1)
                resp = await client.request(
                    method, url, headers=headers, auth=_auth(), **kwargs
                )
                resp.raise_for_status()
                if raw_response:
                    data: Any = resp
                elif resp.content:
                    ct = resp.headers.get("content-type", "")
                    if "json" in ct:
                        data = resp.json()
                    elif "xml" in ct or ct.startswith("application/xml") or ct.startswith("text/xml"):
                        data = resp.text
                    else:
                        # Réponse binaire ou texte brut
                        data = resp.content
                else:
                    data = {}
            if not idempotent:
                journal.append(label)
            return data
        except httpx.TransportError as exc:
            # Seul un échec de connexion prouve que Nextcloud n'a rien reçu.
            # Toute la famille est traitée : un ReadError, un WriteTimeout ou
            # un RemoteProtocolError traversaient sans rejeu ni habillage.
            never_sent = isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout))
            replayable = never_sent or idempotent
            last_exc = exc
            if replayable and attempt < _MAX_RETRIES:
                delay = _RETRY_DELAY * (2**attempt)
                logger.warning("Retry %s dans %.1fs (%s : %s)", url, delay,
                               type(exc).__name__, exc)
                await asyncio.sleep(delay)
            else:
                raise NextcloudTransportError(
                    type(exc).__name__, label, attempt + 1, replayable, str(exc),
                ) from exc
        except httpx.HTTPStatusError as exc:
            # Les outils inspectent le statut HTTP — nextcloud_upload_file
            # distingue 412, 404 et 409 — : garder l'exception httpx d'origine
            # tout en donnant au formateur le contexte de l'écriture.
            exc.nc_label = label
            exc.nc_mutating = not idempotent
            if idempotent and exc.response.status_code >= 500 and attempt < _MAX_RETRIES:
                last_exc = exc
                delay = _RETRY_DELAY * (2**attempt)
                logger.warning("Retry %s (HTTP %d) dans %.1fs", url, exc.response.status_code, delay)
                await asyncio.sleep(delay)
            else:
                raise
    raise last_exc  # type: ignore[misc]


async def _webdav(
    method: str,
    path: str,
    extra_headers: dict | None = None,
    raw_response: bool = False,
    **kwargs: Any,
) -> Any:
    """Appel WebDAV."""
    url = _webdav_url(path)
    return await _request(method, url, extra_headers=extra_headers, raw_response=raw_response, **kwargs)


async def _ocs_get(endpoint: str, params: dict | None = None) -> Any:
    """GET sur l'API OCS."""
    return await _request(
        "GET",
        _ocs_url(endpoint),
        extra_headers={"OCS-APIRequest": "true"},
        params=params or {},
    )


async def _ocs_post(endpoint: str, data: dict | None = None) -> Any:
    """POST sur l'API OCS."""
    return await _request(
        "POST",
        _ocs_url(endpoint),
        extra_headers={"OCS-APIRequest": "true"},
        data=data or {},
    )


async def _ocs_post_json(endpoint: str, payload: dict) -> Any:
    """POST JSON sur l'API OCS (tableaux imbriqués : membres d'une équipe)."""
    return await _request(
        "POST",
        _ocs_url(endpoint),
        extra_headers={"OCS-APIRequest": "true"},
        json=payload,
    )


async def _ocs_delete(endpoint: str) -> Any:
    """DELETE sur l'API OCS."""
    return await _request(
        "DELETE",
        _ocs_url(endpoint),
        extra_headers={"OCS-APIRequest": "true"},
    )


# ---------------------------------------------------------------------------
# Parseurs WebDAV XML
# ---------------------------------------------------------------------------

_DAV_NS = "DAV:"
_D = f"{{{_DAV_NS}}}"  # Préfixe namespace DAV

# Préfixe WebDAV porté par chaque href d'une réponse PROPFIND.
_HREF_ROOT_RE = re.compile(r"^.*?/remote\.php/dav/files/[^/]+")


def _href_to_path(decoded_href: str) -> str:
    """Convertit un href WebDAV en chemin utilisateur (« /Documents/x.pdf »).

    L'href brut répète `/remote.php/dav/files/<user>` sur *chaque* entrée : une
    constante d'une trentaine d'octets, inutile au modèle, et qui pèse autant de
    fois qu'il y a de fichiers dans le listing. Si le préfixe est absent (autre
    montage WebDAV), on renvoie l'href tel quel plutôt que de perdre l'info.
    """
    stripped = _HREF_ROOT_RE.sub("", decoded_href, count=1)
    if not stripped.startswith("/"):
        stripped = "/" + stripped
    return stripped.rstrip("/") or "/"


def _normalize_path(path: str) -> str:
    """Ramène un chemin utilisateur à la forme produite par _href_to_path."""
    return "/" + path.strip("/") if path.strip("/") else "/"


def _parse_rfc1123(value: str) -> datetime | None:
    """Parse une date HTTP (`Tue, 29 Jul 2026 08:12:33 GMT`), None si illisible.

    Indispensable pour trier ou comparer : ces chaînes ne sont PAS ordonnables
    lexicographiquement (« Fri » < « Tue », « 10 Jan » < « 2 Feb »).
    """
    if not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if parsed is None:
        return None
    # Un getlastmodified sans fuseau reste possible sur des serveurs exotiques ;
    # WebDAV impose GMT, on l'assume pour rester comparable.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_iso_datetime(value: str) -> datetime:
    """Parse un filtre ISO (`2026-07-01` ou `2026-07-01T08:00:00Z`)."""
    raw = value.strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    # Naïf → UTC, pour rester comparable aux dates WebDAV qui sont en GMT.
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _parse_propfind(xml_text: str) -> list[dict]:
    """Parse une réponse PROPFIND et retourne une liste de ressources."""
    results = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        logger.error("Erreur parsing XML WebDAV : %s", exc)
        return results

    for response in root.findall(f"{_D}response"):
        href_el = response.find(f"{_D}href")
        if href_el is None:
            continue
        href = href_el.text or ""

        # On cherche le propstat avec status 200
        props: dict[str, Any] = {}
        for propstat in response.findall(f"{_D}propstat"):
            status_el = propstat.find(f"{_D}status")
            if status_el is not None and "200 OK" not in (status_el.text or ""):
                continue
            prop_el = propstat.find(f"{_D}prop")
            if prop_el is None:
                continue
            # Nom du fichier / dossier
            display_el = prop_el.find(f"{_D}displayname")
            if display_el is not None:
                props["displayname"] = display_el.text or ""
            # Type de contenu
            ct_el = prop_el.find(f"{_D}getcontenttype")
            if ct_el is not None:
                props["content_type"] = ct_el.text or ""
            # Taille
            size_el = prop_el.find(f"{_D}getcontentlength")
            if size_el is not None:
                try:
                    props["size"] = int(size_el.text or 0)
                except ValueError:
                    props["size"] = 0
            # Date de modification
            mod_el = prop_el.find(f"{_D}getlastmodified")
            if mod_el is not None:
                props["last_modified"] = mod_el.text or ""
            # Type de ressource (dossier ?)
            restype_el = prop_el.find(f"{_D}resourcetype")
            if restype_el is not None:
                props["is_directory"] = restype_el.find(f"{_D}collection") is not None
            else:
                props["is_directory"] = False

        # Décode le path depuis href
        decoded_href = urllib.parse.unquote(href)
        # Nom du fichier = dernier segment du href (hors slash final)
        segments = decoded_href.rstrip("/").split("/")
        filename = segments[-1] if segments else decoded_href

        is_dir = props.get("is_directory", False)
        entry = {
            "path": _href_to_path(decoded_href),
            "filename": filename,
            "is_directory": is_dir,
            "size": props.get("size", 0),
            "last_modified": props.get("last_modified", ""),
            "content_type": props.get("content_type", "httpd/unix-directory" if is_dir else ""),
        }
        # displayname est égal à filename dans la quasi-totalité des cas : on ne
        # le porte que lorsqu'il apporte réellement une information.
        displayname = props.get("displayname", "")
        if displayname and displayname != filename:
            entry["displayname"] = displayname
        results.append(entry)

    return results


def _dav_error_message(body: str) -> str | None:
    """Extrait le `<s:message>` d'une erreur sabre/DAV, ou None.

    Sans cela, le corps d'erreur WebDAV remonte en XML brut tronqué à 200
    caractères : l'exception et le message utile sont coupés en plein milieu,
    et le modèle comme le lecteur y perdent la seule information exploitable.
    """
    match = re.search(r"<s:message>(.*?)</s:message>", body or "", re.DOTALL)
    if not match:
        return None
    msg = " ".join(html.unescape(match.group(1)).split())
    return msg or None


def _format_error(exc: Exception) -> str:
    """Nomme le défaut, l'état de l'écriture et les écritures déjà appliquées.

    Jamais un « Erreur : » nu : une exception sans message (httpx.ReadError,
    ReadTimeout, RemoteProtocolError) garde son type et le sens de sa famille,
    et l'appelant doit pouvoir distinguer une défaillance réseau d'un refus,
    puis décider quoi relire.
    """
    if isinstance(exc, NextcloudTransportError):
        message = f"Erreur réseau {exc}"
    elif isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code
        try:
            body = exc.response.json()
            # Enveloppe OCS v2 : le motif lisible est dans ocs.meta.message
            # (Collectifs, Équipes). Sans cette lecture, l'appelant recevait
            # le dictionnaire brut tronqué.
            ocs_meta = body.get("ocs", {}).get("meta", {}) if isinstance(body, dict) else {}
            msg = (body.get("message") or body.get("error")
                   or (ocs_meta.get("message") if isinstance(ocs_meta, dict) else None)
                   or str(body)[:200])
        except Exception:
            text = exc.response.text
            msg = _dav_error_message(text) or text[:200]
        message = f"Erreur HTTP {status} : {str(msg).strip() or 'sans message.'}"
        if getattr(exc, "nc_mutating", False):
            label = getattr(exc, "nc_label", "inconnue")
            if status >= 500:
                message = _append_sentence(
                    message, _write_state_message("inconnu", label))
            elif status >= 400 and status not in (401, 403, 404, 412):
                # 401, 403 et 404 gardent leur message exact : une auth refusée
                # n'écrit rien. Le 412 aussi, mais pour la raison inverse : il
                # dit « la cible existe », ce qui peut vouloir dire qu'un essai
                # précédent A écrit — nextcloud_upload_file le qualifie lui-même
                # et le message générique ne doit pas le contredire.
                message = _append_sentence(
                    message,
                    f" Écriture {label} non appliquée : la requête a été refusée "
                    "avant exécution, corriger l'appel avant de rejouer.")
    elif isinstance(exc, httpx.TransportError):
        kind = type(exc).__name__
        detail = str(exc).strip() or _TRANSPORT_DEFAULT_DETAIL.get(
            kind, "échec du transport HTTP")
        message = f"Erreur réseau {kind} : {detail}."
    elif isinstance(exc, json.JSONDecodeError):
        message = f"Erreur JSON Nextcloud : {exc}"
    else:
        text = str(exc)
        message = (f"Erreur : {text}" if text.strip()
                   else f"Erreur {type(exc).__name__} : sans message.")
    journal = _write_journal()
    if journal:
        message = _append_sentence(
            message,
            f" Écritures déjà appliquées dans cet appel d'outil : {', '.join(journal)}. "
            "Relire les objets concernés avant de rejouer l'appel d'outil complet.")
    return message


def _compact(obj: Any) -> str:
    """Sérialise en JSON compact."""
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def _extract_ocs_data(response: Any) -> Any:
    """Extrait les données utiles d'une réponse OCS (élimine l'enveloppe ocs/data)."""
    if isinstance(response, dict):
        return response.get("ocs", {}).get("data", response)
    return response


# ---------------------------------------------------------------------------
# Helpers écriture locale
# ---------------------------------------------------------------------------


def _resolve_local_path(raw_path: str, root_dir: str, param: str, env_var: str) -> str:
    """Résout un chemin local DANS la racine autorisée, ou lève ValueError.

    Le chemin fourni est toujours traité comme relatif à `root_dir` : un chemin
    absolu ou remontant (`..`, symlink sortant) est refusé. Sans ce garde-fou,
    un simple chemin dicté par un modèle exfiltre (local_path) n'importe quel
    fichier accessible au processus, à partir d'un nom qui n'est pas forcément
    de confiance.
    """
    raw = (raw_path or "").strip()
    if not raw:
        raise ValueError(f"{param} vide")
    if os.path.isabs(raw) or raw.startswith("~"):
        raise ValueError(
            f"{param} doit être relatif à {root_dir} "
            f"(chemin absolu refusé ; configurable via {env_var})"
        )
    if any(part == ".." for part in re.split(r"[\\/]+", raw)):
        raise ValueError(f"{param} ne peut pas contenir '..'")

    root = os.path.realpath(root_dir)
    target = os.path.realpath(os.path.join(root, raw))
    # realpath des deux côtés : couvre aussi un symlink déjà en place qui
    # pointerait hors de la racine.
    if target != root and not target.startswith(root + os.sep):
        raise ValueError(f"{param} sort de la racine autorisée")
    return target


def _save_roots() -> list[str]:
    """Racines où save_path peut écrire, résolues, celle des chemins relatifs d'abord."""
    roots: list[str] = []
    for raw in (_NC_DOWNLOAD_DIR, *_NC_SAVE_DIRS):
        root = os.path.realpath(os.path.expanduser(raw))
        if root not in roots:
            roots.append(root)
    return roots


def _is_within(target: str, root: str) -> bool:
    """Compare par segments : /srv/dl-voisin n'est pas sous /srv/dl."""
    return target == root or target.startswith(root.rstrip(os.sep) + os.sep)


def _resolve_save_path(save_path: str, remote_path: str = "") -> str:
    """Résout un chemin d'écriture locale sous une racine autorisée, ou lève ValueError.

    Relatif, il part de la racine de téléchargement. Absolu ou en `~`, il doit
    tomber sous l'une des racines. `realpath` des deux côtés couvre un symlink
    déjà en place : c'est le chemin réel qui est jugé, et non celui écrit. Un
    dossier, existant ou désigné par un `/` final, reprend le nom du fichier
    distant.
    """
    raw = (save_path or "").strip()
    if not raw:
        raise ValueError("save_path vide")
    if any(part == ".." for part in re.split(r"[\\/]+", raw)):
        raise ValueError("save_path ne peut pas contenir '..'")

    roots = _save_roots()
    relative = not raw.startswith("~") and not os.path.isabs(raw)
    expanded = os.path.expanduser(raw)
    target = os.path.realpath(os.path.join(roots[0], raw) if relative else expanded)
    outside_message = (
        "save_path sort de la racine autorisée" if relative
        else f"save_path doit être relatif à {roots[0]} ou absolu sous une racine autorisée "
             f"({', '.join(roots)}) ; autres dossiers à déclarer dans NEXTCLOUD_SAVE_DIRS"
    )
    # `~inconnu/x` reste relatif après expansion : il serait jugé depuis le répertoire courant.
    if (not relative and not os.path.isabs(expanded)) or not any(
        _is_within(target, root) for root in roots
    ):
        raise ValueError(outside_message)

    if raw.endswith(("/", os.sep)) or target in roots or os.path.isdir(target):
        name = posixpath.basename(remote_path.rstrip("/"))
        if name in ("", ".", ".."):
            raise ValueError("save_path désigne un dossier et le chemin distant ne donne aucun nom")
        target = os.path.realpath(os.path.join(target, name))
        if not any(_is_within(target, root) for root in roots):
            raise ValueError(outside_message)
    return target


def _upload_roots() -> list[str]:
    """Racines où local_path est cherché, résolues, dans l'ordre de recherche.

    La racine d'envoi d'abord, puis la racine de téléchargement : c'est là que
    nextcloud_download_file et les connecteurs mail déposent leurs fichiers.
    Défaut du 10/11/2026 : avec NEXTCLOUD_UPLOAD_DIR réglée sur le dossier
    synchronisé, une pièce jointe enregistrée sous ~/Downloads ne pouvait
    partir qu'en base64. NEXTCLOUD_SAVE_DIRS n'en fait pas partie : pouvoir
    écrire dans un dossier ne donne pas le droit d'en envoyer le contenu.
    """
    roots: list[str] = []
    for raw in (_NC_UPLOAD_DIR, _NC_DOWNLOAD_DIR):
        if not raw:
            continue
        root = os.path.realpath(os.path.expanduser(raw))
        if root not in roots:
            roots.append(root)
    return roots


def _locate_upload_path(local_path: str) -> tuple[str, str]:
    """Rend (fichier, racine) pour local_path, ou lève ValueError.

    Chaque racine applique le même confinement (relatif, sans `..`, symlink
    sortant refusé). La première racine où le chemin existe l'emporte ; s'il
    n'existe nulle part, l'erreur nomme le chemin sous la racine d'envoi et
    les autres racines consultées.
    """
    roots = _upload_roots()
    first = ""
    for root in roots:
        target = _resolve_local_path(local_path, root, "local_path", "NEXTCLOUD_UPLOAD_DIR")
        first = first or target
        if os.path.exists(target):
            return target, root
    others = roots[1:]
    suffix = f" (cherché aussi sous {', '.join(others)})" if others else ""
    raise ValueError(f"{first} introuvable{suffix}")


def _resolve_upload_path(local_path: str) -> str:
    """Résout un chemin de lecture locale (téléversement)."""
    return _locate_upload_path(local_path)[0]


def _check_save_target(target: str, overwrite: bool) -> None:
    """Refuse une cible inutilisable, avant le téléchargement puis avant le renommage."""
    if os.path.isdir(target):
        raise ValueError(f"{target} est un dossier")
    if os.path.exists(target) and not overwrite:
        raise ValueError(f"{target} existe déjà (passer overwrite=True pour remplacer)")


class _PartFile:
    """Temporaire voisin de la cible, renommé une fois le contenu vérifié.

    Une interruption ne laisse jamais un fichier tronqué qui passerait pour un
    téléchargement réussi, et un fichier existant reste intact tant que son
    remplaçant n'est pas complet. Le nom est court, pour tenir à côté d'un nom
    de fichier déjà long, et O_EXCL refuse un lien déjà en place : la cible est
    confinée aux racines, son voisin ne le serait pas sans cela.
    """

    def __init__(self, target: str) -> None:
        self.target = target
        parent = os.path.dirname(target)
        os.makedirs(parent, exist_ok=True)
        self.tmp = os.path.join(parent, f".nextcloud-{os.urandom(6).hex()}.part")
        descriptor = os.open(self.tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
        self._fh = os.fdopen(descriptor, "wb")

    def write(self, data: bytes) -> None:
        self._fh.write(data)

    def commit(self, overwrite: bool) -> None:
        self._fh.close()
        _check_save_target(self.target, overwrite)
        os.replace(self.tmp, self.target)

    def discard(self) -> None:
        self._fh.close()
        try:
            os.unlink(self.tmp)
        except FileNotFoundError:
            pass


def _read_local_file(target: str) -> bytes:
    """Lit un fichier local destiné à Nextcloud, sous plafond de taille.

    La taille est contrôlée avant la lecture (on ne charge pas 2 Go en RAM pour
    ensuite les refuser) PUIS après : un fichier qui grossit entre le stat et
    le read franchirait sinon le plafond sans être vu.
    """
    if not os.path.exists(target):
        raise ValueError(f"{target} introuvable")
    if not os.path.isfile(target):
        raise ValueError(f"{target} n'est pas un fichier")
    declared = os.path.getsize(target)
    if declared > _MAX_UPLOAD_BYTES:
        raise ValueError(
            f"fichier de {declared} octets — au-delà du plafond "
            f"{_MAX_UPLOAD_BYTES} (NEXTCLOUD_MAX_UPLOAD_BYTES)"
        )
    with open(target, "rb") as fh:
        payload = fh.read(_MAX_UPLOAD_BYTES + 1)
    if len(payload) > _MAX_UPLOAD_BYTES:
        raise ValueError(
            f"fichier au-delà du plafond {_MAX_UPLOAD_BYTES} octets "
            "(NEXTCLOUD_MAX_UPLOAD_BYTES)"
        )
    return payload


def _decode_base64(raw: str) -> bytes:
    """Décode un contenu base64, espaces et retours à la ligne tolérés.

    Le plafond est appliqué sur la taille décodée ESTIMÉE avant le décodage :
    4 caractères base64 valent 3 octets, donc un refus n'a pas besoin de
    matérialiser le binaire en mémoire.
    """
    compact = "".join((raw or "").split())
    if not compact:
        raise ValueError("content_base64 vide")
    if len(compact) // 4 * 3 > _MAX_UPLOAD_BYTES:
        raise ValueError(
            f"contenu base64 au-delà du plafond {_MAX_UPLOAD_BYTES} octets "
            "(NEXTCLOUD_MAX_UPLOAD_BYTES)"
        )
    try:
        return base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        # Un base64 tronqué ou mal recopié doit se voir tout de suite : décodé
        # en mode permissif, il produirait un fichier silencieusement amputé.
        raise ValueError(f"content_base64 invalide : {exc}") from None


def _check_declared_digest(payload: bytes, declared: str) -> str:
    """Rend le sha256 du contenu, après contrôle du condensat déclaré.

    Un base64 recopié dans la réponse d'un modèle peut perdre un quantum entier
    (4 caractères = 3 octets) et rester parfaitement décodable : `validate=True`
    l'accepte, le plafond ne bronche pas, et la relecture par taille confirme
    l'octet près ce qui a été envoyé — pas ce qu'on voulait envoyer. Constaté le
    25/09/2026 : 12 octets perdus au milieu d'un PDF, `size`, `verified_size` et
    le serveur tous d'accord sur un fichier tronqué. Un condensat calculé à la
    source est le seul contrôle qui traverse la transcription.
    """
    digest = hashlib.sha256(payload).hexdigest()
    wanted = (declared or "").strip().lower()
    if not wanted:
        return digest
    if not re.fullmatch(r"[0-9a-f]{64}", wanted):
        raise ValueError(
            "sha256 doit être un condensat hexadécimal de 64 caractères "
            f"(reçu {len(wanted)} caractères)"
        )
    if wanted != digest:
        raise ValueError(
            f"condensat différent : {len(payload)} octets valent {digest}, "
            f"le sha256 déclaré est {wanted}. Le contenu a été altéré en route, "
            "rien n'a été déposé"
        )
    return digest


def _guess_content_type(path: str) -> str:
    """Déduit le type MIME du nom de fichier cible, octet-stream par défaut."""
    guessed = mimetypes.guess_type(path)[0]
    if not guessed:
        ext = os.path.splitext(path)[1].lower()
        guessed = _EXTRA_MIME_TYPES.get(ext)
    return guessed or "application/octet-stream"


_PROPFIND_BODY = b"""<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:displayname/>
    <d:getcontenttype/>
    <d:getcontentlength/>
    <d:getlastmodified/>
    <d:resourcetype/>
  </d:prop>
</d:propfind>"""


async def _propfind_entry(path: str) -> dict | None:
    """PROPFIND depth=0 sur une ressource, ou None si elle n'existe pas."""
    xml_text = await _webdav(
        "PROPFIND",
        path,
        extra_headers={"Depth": "0", "Content-Type": "application/xml"},
        content=_PROPFIND_BODY,
    )
    if not isinstance(xml_text, str):
        xml_text = xml_text.decode("utf-8") if isinstance(xml_text, bytes) else str(xml_text)
    items = _parse_propfind(xml_text)
    return items[0] if items else None


async def _resource_exists(path: str) -> bool:
    """Teste l'existence d'une ressource ; un 404 est une réponse, pas une erreur."""
    try:
        return await _propfind_entry(path) is not None
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (403, 404, 405):
            return False
        raise


def _parse_content_range_total(value: str) -> int | None:
    """Extrait la taille totale d'un en-tête `Content-Range: bytes 0-99/12345`.

    C'est la seule façon de connaître la taille réelle du fichier sans un
    aller-retour supplémentaire quand on n'en lit qu'une plage.
    """
    match = re.search(r"/(\d+)\s*$", value or "")
    return int(match.group(1)) if match else None


def _parse_content_range_start(value: str) -> int | None:
    """Extrait le premier octet d'un en-tête `Content-Range: bytes 100-199/12345`."""
    match = re.match(r"\s*bytes\s+(\d+)-", value or "")
    return int(match.group(1)) if match else None


class NextcloudIncompleteDownload(RuntimeError):
    """Fichier qu'on ne peut pas rendre entier, avec les tailles constatées."""

    def __init__(self, message: str, **details: Any) -> None:
        super().__init__(message)
        self.details = details


@dataclass
class _Transfer:
    """Ce que le flux a constaté, pour le contrôle final et la réponse de l'outil."""

    received: int = 0
    content_length: int | None = None
    content_range_total: int | None = None
    total: int | None = None
    etag: str = ""
    content_type: str = ""
    resumes: int = 0
    range_fallback: bool = False
    too_large: bool = False
    opened: bool = False

    def expected(self, offset: int, limit: int) -> int | None:
        """Octets attendus pour cette lecture, s'ils sont connus."""
        return None if self.total is None else min(limit, max(self.total - offset, 0))

    def incomplete(self, path: str, offset: int, limit: int, cause: str,
                   **details: Any) -> NextcloudIncompleteDownload:
        expected = self.expected(offset, limit)
        announced = "" if expected is None else f" sur {expected} attendus"
        return NextcloudIncompleteDownload(
            f"Fichier incomplet : {self.received} octets reçus{announced} pour {path}. {cause}",
            bytes_received=self.received,
            expected_size=expected,
            resumes=self.resumes,
            **details,
        )


def _declared_length(resp: httpx.Response) -> int | None:
    """Content-Length de cette réponse, s'il est exploitable."""
    value = resp.headers.get("content-length", "")
    return int(value) if value.isdigit() else None


def _open_segment(resp: httpx.Response, tr: _Transfer, path: str,
                  offset: int, limit: int, max_size: int | None) -> int:
    """Contrôle une réponse avant d'en écrire le corps, rend les octets à sauter."""
    start = offset + tr.received
    encoding = resp.headers.get("content-encoding", "identity").lower()
    if encoding != "identity":
        # Les plages et les tailles portent sur le fichier, pas sur sa forme compressée.
        raise tr.incomplete(path, offset, limit,
                            f"Le serveur a compressé la réponse ({encoding}) malgré "
                            "Accept-Encoding: identity : tailles non comparables.")
    content_length = _declared_length(resp)
    range_header = resp.headers.get("content-range", "")
    etag = resp.headers.get("etag", "").removeprefix("W/")

    if resp.status_code == 206:
        skip, total = 0, _parse_content_range_total(range_header)
        range_start = _parse_content_range_start(range_header)
        if range_start is not None and range_start != start:
            raise tr.incomplete(path, offset, limit,
                                f"Plage rendue à l'octet {range_start} pour une demande à "
                                f"l'octet {start} : assemblage refusé.")
        if tr.content_range_total is None:
            tr.content_range_total = total
    else:
        # Range ignoré ou repli sans Range : le corps repart du début du fichier.
        skip, total = start, content_length
        if skip > _MAX_SAVE_BYTES:
            raise tr.incomplete(path, offset, limit,
                                f"Le serveur ignore Range : atteindre l'octet {skip} "
                                "imposerait de relire tout ce qui précède.")

    if (tr.etag and etag and etag != tr.etag) or (
        tr.total is not None and total is not None and total != tr.total
    ):
        raise tr.incomplete(path, offset, limit,
                            "Le fichier a été modifié pendant le téléchargement : rejouer l'appel.")
    if not tr.opened:
        # Seule la première réponse part de `offset` : c'est elle qui annonce la lecture.
        tr.opened = True
        tr.content_type = resp.headers.get("content-type", "")
        tr.content_length = content_length
    tr.etag = tr.etag or etag
    tr.total = tr.total if total is None else total
    tr.too_large = max_size is not None and total is not None and total - offset > max_size
    return skip


async def _stream_file(path: str, offset: int, limit: int, write: Callable[[bytes], Any],
                       max_size: int | None = None) -> _Transfer:
    """Écrit dans `write` au plus `limit` octets du fichier, à partir de `offset`.

    Après une coupure, la lecture reprend par une plage à l'octet atteint, sans
    attendre tant que les requêtes apportent des octets : c'est le seul cas où
    insister a un sens. Si plus rien n'avance, un GET sans Range est tenté avant
    d'abandonner, certains stockages ne cassant que la lecture par plage.

    `aiter_raw` sans taille de bloc rend les octets dès leur réception. Avec une
    taille, le découpeur de httpx garde en tampon ce qui n'atteint pas un bloc, et
    l'exception de fin de flux emporte justement ces octets-là.
    """
    url = _webdav_url(path)
    label = _request_label("GET", url)
    tr = _Transfer()
    use_range = True
    saw_body = False
    failures = 0
    while True:
        before = tr.received
        start = offset + before
        headers = {"Accept-Encoding": "identity"}
        if use_range:
            headers["Range"] = f"bytes={start}-{offset + limit - 1}"
        transport_exc: httpx.TransportError | None = None
        status_exc: httpx.HTTPStatusError | None = None
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                logger.info("GET %s à l'octet %d (reprise %d)", url, start, tr.resumes)
                async with client.stream("GET", url, headers=headers, auth=_auth()) as resp:
                    if not resp.is_success:
                        await resp.aread()
                        resp.raise_for_status()
                    skip = _open_segment(resp, tr, path, offset, limit, max_size)
                    if tr.too_large:
                        return tr
                    saw_body = True
                    segment = 0
                    async for chunk in resp.aiter_raw():
                        segment += len(chunk)
                        dropped = min(skip, len(chunk))
                        skip -= dropped
                        chunk = chunk[dropped:limit - tr.received + dropped]
                        if chunk:
                            write(chunk)
                            tr.received += len(chunk)
                        if tr.received >= limit:
                            return tr
                    # Un corps délimité par la fermeture de la connexion finit sans
                    # exception : seule la comparaison au total révèle la coupure.
                    if tr.total is not None:
                        if offset + tr.received >= tr.total:
                            return tr
                    else:
                        declared = _declared_length(resp)
                        if declared is None or segment >= declared:
                            return tr
            last_error = "corps de réponse plus court qu'annoncé"
        except httpx.TransportError as exc:
            transport_exc = exc
            kind = type(exc).__name__
            detail = str(exc).strip() or _TRANSPORT_DEFAULT_DETAIL.get(kind, "échec du transport")
            last_error = f"{kind} : {detail}"
        except httpx.HTTPStatusError as exc:
            exc.nc_label = label
            exc.nc_mutating = False
            status = exc.response.status_code
            last_error = f"HTTP {status}"
            if status < 500:
                if tr.received:
                    raise tr.incomplete(path, offset, limit, f"Reprise refusée ({last_error}).",
                                        last_error=last_error) from exc
                raise
            status_exc = exc

        if tr.received > before:
            failures = 0
        else:
            failures += 1
            if failures > _MAX_RETRIES:
                if use_range and saw_body and start <= _MAX_SAVE_BYTES:
                    logger.warning("Plage sans progrès à l'octet %d de %s : GET sans Range",
                                   start, url)
                    use_range = False
                    tr.range_fallback = True
                    failures = 0
                    tr.resumes += 1
                    continue
                if not saw_body:
                    if status_exc is not None:
                        raise status_exc
                    raise NextcloudTransportError(
                        type(transport_exc).__name__, label, failures, True, str(transport_exc),
                    ) from transport_exc
                modes = "avec et sans Range" if tr.range_fallback else "par plage"
                raise tr.incomplete(
                    path, offset, limit,
                    f"La lecture s'arrête à l'octet {start} à chaque requête, {modes} : "
                    "défaut probable du fichier côté serveur plutôt qu'incident réseau. "
                    f"Dernière erreur : {last_error}.",
                    last_error=last_error,
                )
        tr.resumes += 1
        if tr.resumes > _MAX_DOWNLOAD_RESUMES:
            raise tr.incomplete(path, offset, limit,
                                f"Abandon après {_MAX_DOWNLOAD_RESUMES} reprises. "
                                f"Dernière erreur : {last_error}.",
                                last_error=last_error)
        logger.warning("Reprise de %s à l'octet %d (%s)", url, offset + tr.received, last_error)
        if failures:
            await asyncio.sleep(_RETRY_DELAY * (2 ** (failures - 1)))


async def _webdav_size(path: str) -> tuple[int | None, bool]:
    """Rend le getcontentlength (None s'il est absent) et si la ressource est un dossier.

    `_parse_propfind` rend 0 pour une taille absente : valeur correcte pour une
    liste, mais qui ferait passer ici tout fichier pour tronqué.
    """
    xml_text = await _webdav(
        "PROPFIND",
        path,
        extra_headers={"Depth": "0", "Content-Type": "application/xml"},
        content=_PROPFIND_BODY,
    )
    root = ET.fromstring(xml_text)
    size_el = root.find(f".//{_D}getcontentlength")
    text = (size_el.text or "").strip() if size_el is not None else ""
    return (int(text) if text.isdigit() else None, root.find(f".//{_D}collection") is not None)


async def _verify_whole_file(path: str, tr: _Transfer) -> tuple[dict, str]:
    """Compare un fichier reçu en entier à chaque taille annoncée.

    Rend les tailles contrôlées et un éventuel avertissement. Un PROPFIND
    indisponible n'invalide pas un corps déjà conforme à ses en-têtes : il est
    signalé, pas transformé en échec.
    """
    checks: dict[str, int] = {}
    if tr.content_length is not None:
        checks["content_length"] = tr.content_length
    if tr.content_range_total is not None:
        checks["content_range_total"] = tr.content_range_total
    warning = ""
    try:
        webdav_size, is_directory = await _webdav_size(path)
    except (httpx.HTTPError, NextcloudTransportError, ET.ParseError, TypeError, ValueError) as exc:
        webdav_size, is_directory = None, False
        warning = f"PROPFIND inexploitable ({type(exc).__name__}) : getcontentlength non contrôlé."
    if is_directory:
        raise ValueError(f"{path} est un dossier, pas un fichier.")
    if webdav_size is not None:
        checks["webdav_getcontentlength"] = webdav_size
    if not checks:
        warning = _append_sentence(warning, " Aucune taille annoncée : complétude non vérifiable.")
    mismatched = {name: value for name, value in checks.items() if value != tr.received}
    if mismatched:
        expected = max(mismatched.values())
        announced = ", ".join(f"{name}={value}" for name, value in mismatched.items())
        kind = "incomplet" if tr.received < expected else "de taille incohérente"
        raise NextcloudIncompleteDownload(
            f"Fichier {kind} : {tr.received} octets reçus pour {path}, annoncé {announced}.",
            bytes_received=tr.received,
            expected_size=expected,
            resumes=tr.resumes,
            size_checks=checks,
        )
    return checks, warning


# ---------------------------------------------------------------------------
# Tools — Opérations sur les fichiers (WebDAV)
# ---------------------------------------------------------------------------


@mcp.tool()
async def nextcloud_list_files(
    path: str = "/",
    depth: int = 1,
    limit: int = _DEFAULT_LIST_LIMIT,
    offset: int = 0,
    glob: str = "",
    modified_since: str = "",
) -> str:
    """Liste les fichiers et dossiers d'un chemin Nextcloud (PROPFIND), paginé.

    Les entrées sont triées par date de modification DÉCROISSANTE (le plus
    récent d'abord), puis paginées.

    Params :
      path           (str) — chemin absolu du dossier (défaut : racine).
      depth          (int) — 1 = contenu du dossier, 0 = le dossier seul.
      limit          (int) — nombre maximum d'entrées renvoyées (défaut 100,
                             plafond 1000).
      offset         (int) — nombre d'entrées sautées, pour paginer.
      glob           (str) — motif fnmatch sur le NOM de fichier, insensible à
                             la casse (ex : `*.pdf`, `2026-*`).
      modified_since (str) — ne garder que les entrées modifiées à partir de
                             cette date ISO (`2026-07-01` ou
                             `2026-07-01T08:00:00Z`).

    Retourne `total` (après filtres, avant pagination), `returned`, `offset` et
    `has_more` : une liste tronquée est donc toujours signalée. Chaque entrée
    porte path, filename, is_directory, size, last_modified, content_type (plus
    displayname s'il diffère du nom de fichier).
    """
    try:
        if limit < 1:
            return _compact({"error": "limit doit être ≥ 1."})
        limit = min(limit, _MAX_LIST_LIMIT)
        offset = max(offset, 0)

        since: datetime | None = None
        if modified_since:
            try:
                since = _parse_iso_datetime(modified_since)
            except ValueError:
                return _compact({
                    "error": f"modified_since illisible : {modified_since!r} "
                             "(attendu ISO, ex. 2026-07-01 ou 2026-07-01T08:00:00Z)."
                })

        xml_text = await _webdav(
            "PROPFIND",
            path,
            extra_headers={
                "Depth": str(depth),
                "Content-Type": "application/xml",
            },
            content=b"""<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:">
  <d:prop>
    <d:displayname/>
    <d:getcontenttype/>
    <d:getcontentlength/>
    <d:getlastmodified/>
    <d:resourcetype/>
  </d:prop>
</d:propfind>""",
        )
        if not isinstance(xml_text, str):
            xml_text = xml_text.decode("utf-8") if isinstance(xml_text, bytes) else str(xml_text)
        items = _parse_propfind(xml_text)

        # Depth ≥ 1 : PROPFIND renvoie aussi le dossier interrogé lui-même. On
        # l'identifie par son chemin, et avant le tri — le retirer par position
        # après tri retirerait une entrée au hasard.
        if depth >= 1 and items:
            wanted = _normalize_path(path)
            filtered = [it for it in items if it.get("path") != wanted]
            # Repli positionnel si le préfixe WebDAV n'a pas pu être reconnu :
            # la convention veut que la collection soit la première réponse.
            items = filtered if len(filtered) < len(items) else items[1:]

        if glob:
            # fnmatchcase sur deux chaînes abaissées : fnmatch() suit la casse du
            # système de fichiers local, ce qui n'a aucun sens face à un serveur
            # distant et rendrait le résultat dépendant de l'OS du client.
            pattern = glob.lower()
            items = [it for it in items if fnmatch.fnmatchcase(it["filename"].lower(), pattern)]

        # Date parsée une seule fois : elle sert au filtre ET à la clé de tri.
        dated = [(it, _parse_rfc1123(it.get("last_modified", ""))) for it in items]
        if since is not None:
            dated = [(it, dt) for it, dt in dated if dt is not None and dt >= since]
        # Les dates illisibles partent en fin de liste plutôt que de faire
        # échouer la comparaison.
        oldest = datetime.min.replace(tzinfo=timezone.utc)
        dated.sort(key=lambda pair: (pair[1] is not None, pair[1] or oldest), reverse=True)
        items = [it for it, _ in dated]

        total = len(items)
        page = items[offset:offset + limit]
        return _compact({
            "path": path,
            "total": total,
            "returned": len(page),
            "offset": offset,
            "limit": limit,
            "has_more": offset + len(page) < total,
            "sort": "last_modified desc",
            "items": page,
        })
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_get_file_info(path: str) -> str:
    """Retourne les métadonnées d'un fichier ou dossier (PROPFIND depth=0).

    Params : path (str) — chemin absolu dans Nextcloud (ex: /Documents/rapport.pdf).
    """
    try:
        entry = await _propfind_entry(path)
        if entry is None:
            return _compact({"error": "Ressource introuvable ou réponse vide."})
        return _compact(entry)
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_download_file(
    path: str,
    save_path: str = "",
    overwrite: bool = False,
    offset: int = 0,
    length: int = 0,
) -> str:
    """Télécharge un fichier Nextcloud, dans le contexte ou sur le disque local.

    Params :
      path      (str) — chemin absolu du fichier (ex: /Notes/todo.txt).
      save_path (str) — si fourni, écrit le fichier sur le disque au lieu de
                        renvoyer son contenu. Relatif : part de la racine de
                        téléchargement (NEXTCLOUD_DOWNLOAD_DIR, défaut
                        ~/Downloads). Absolu ou en `~` : accepté sous cette
                        racine et sous les dossiers de NEXTCLOUD_SAVE_DIRS, refusé
                        ailleurs avec `allowed_roots`. `..` et symlink sortant
                        sont toujours refusés. Un dossier (existant ou `/` final)
                        reprend le nom du fichier distant. Seule voie pour un
                        binaire ou un gros fichier (plafond 25 Mo,
                        NEXTCLOUD_MAX_SAVE_BYTES).
      overwrite (bool) — autorise le remplacement d'un fichier existant
                        (défaut : False, l'écriture échoue).
      offset    (int) — position de départ en octets (lecture par plage).
      length    (int) — nombre d'octets à lire ; 0 = jusqu'au plafond.

    Sans save_path, le contenu doit être du texte UTF-8 et tenir dans 100 KB.
    La lecture est toujours bornée, par un en-tête Range puis par l'arrêt du flux
    au plafond, donc un fichier de plusieurs Go n'est jamais rapatrié en entier. `total_size`
    renseigne la taille réelle du fichier quand le serveur l'expose, ce qui
    permet d'enchaîner les plages.

    Le corps est lu en flux. Après une coupure, la lecture reprend à l'octet
    atteint (`resumes`) ; si plus rien n'avance, un GET sans Range est tenté
    (`range_fallback`). Un fichier lu en entier, sans offset ni length, est comparé
    au Content-Length, au Content-Range et au getcontentlength WebDAV
    (`size_checks`, `size_verified`).

    Un fichier incomplet rend une erreur avec `incomplete`, `bytes_received`,
    `expected_size` et `last_error`. Rien n'est alors écrit, et un fichier
    existant reste intact.

    Limites : la comparaison porte sur la taille et l'ETag, pas sur le contenu ;
    `size_verified=false` et `warning` signalent un fichier sans aucune taille
    annoncée ; la reprise ne survit pas à l'appel d'outil, un nouvel appel repart
    de zéro.
    """
    try:
        if offset < 0 or length < 0:
            return _compact({"error": "offset et length doivent être ≥ 0."})

        # Le plafond dépend de la destination : le contexte est bien plus étroit
        # que le disque.
        cap = _MAX_SAVE_BYTES if save_path else _MAX_FILE_SIZE
        if length > cap:
            return _compact({
                "error": f"length demandé ({length} octets) au-delà du plafond {cap} octets."
            })

        def save_refusal(exc: ValueError) -> str:
            return _compact({
                "error": str(exc),
                "download_root": _NC_DOWNLOAD_DIR,
                "allowed_roots": _save_roots(),
            })

        # La cible est jugée avant le réseau : inutile de rapatrier un fichier
        # pour apprendre qu'on ne peut pas l'écrire.
        target = ""
        part: _PartFile | None = None
        if save_path:
            try:
                target = _resolve_save_path(save_path, path)
                _check_save_target(target, overwrite)
            except ValueError as exc:
                return save_refusal(exc)
            part = _PartFile(target)

        whole_file = not offset and not length
        buffer = bytearray()
        try:
            # Un Range est envoyé même sans demande explicite, pour que le serveur
            # ne déroule pas un fichier de plusieurs Go. On demande cap+1 octets
            # pour distinguer « pile à la limite » de « tronqué ».
            try:
                tr = await _stream_file(
                    path, offset, length or cap + 1,
                    part.write if part else buffer.extend,
                    max_size=None if length else cap,
                )
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code != 416:
                    raise
                if offset > 0:
                    return _compact({
                        "error": f"offset {offset} au-delà de la fin du fichier.",
                        "path": path,
                    })
                # 416 à l'offset 0 = fichier vide (une plage sur 0 octet est toujours
                # insatisfiable), pas une erreur. Le PROPFIND le confirme plus bas.
                tr = _Transfer()

            size = tr.received
            total_size = tr.total or 0
            # length explicite : la troncature est voulue. Sinon, cap+1 octets reçus
            # signifie que le fichier déborde du plafond.
            if tr.too_large or (not length and size > cap):
                return _compact({
                    "error": f"Fichier trop volumineux (> {cap} octets)."
                             + ("" if save_path else " Utiliser save_path pour l'écrire sur disque,"
                                                     " ou offset/length pour n'en lire qu'une plage."),
                    "size": total_size or size,
                })

            size_checks: dict[str, int] = {}
            warning = ""
            if whole_file:
                size_checks, warning = await _verify_whole_file(path, tr)
            report: dict[str, Any] = {}
            if whole_file:
                report["size_verified"] = bool(size_checks)
                report["size_checks"] = size_checks
            if tr.resumes:
                report["resumes"] = tr.resumes
            if tr.range_fallback:
                report["range_fallback"] = True
            if warning:
                report["warning"] = warning

            if part:
                try:
                    part.commit(overwrite)
                except ValueError as exc:
                    return save_refusal(exc)
        finally:
            if part:
                part.discard()

        content_type = tr.content_type
        if save_path:
            return _compact({
                "ok": True,
                "path": path,
                "saved_to": target,
                "bytes_written": size,
                "total_size": total_size or size,
                "content_type": content_type,
                "partial": bool(total_size and size < total_size),
                **report,
            })

        payload = bytes(buffer)
        lossy = False
        try:
            content = payload.decode("utf-8")
        except UnicodeDecodeError:
            if not (offset or length):
                return _compact({
                    "error": "Fichier binaire non supporté (impossible de décoder en UTF-8). "
                             "Utiliser save_path pour l'écrire sur disque.",
                    "size": total_size or size,
                    "content_type": content_type,
                })
            # Une plage coupe volontiers un caractère multi-octets à ses bords :
            # ce n'est pas un fichier binaire, seulement des bornes mal alignées.
            content = payload.decode("utf-8", errors="replace")
            lossy = True
        result = {
            "path": path,
            "size": size,
            "total_size": total_size or size,
            "content_type": content_type,
            "content": content,
        }
        if offset or length:
            result["offset"] = offset
            result["partial"] = bool(total_size and offset + size < total_size)
            if lossy:
                result["decode_warning"] = "plage coupée sur un caractère multi-octets"
        result.update(report)
        return _compact(result)
    except NextcloudIncompleteDownload as exc:
        written = " Aucun fichier écrit." if save_path else ""
        return _compact({
            "error": f"{exc}{written}",
            "path": path,
            "incomplete": True,
            **exc.details,
        })
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_upload_file(
    path: str,
    content: str | None = None,
    content_base64: str = "",
    local_path: str = "",
    content_type: str = "",
    overwrite: bool = True,
    sha256: str = "",
) -> str:
    """Crée ou remplace un fichier dans Nextcloud, en texte ou en binaire.

    Exactement UNE source doit être fournie :
      content        (str) — contenu textuel, encodé en UTF-8 (mode historique).
                             `content=""` écrit un fichier vide. Ne convient à
                             AUCUN binaire : un PDF passé par là est réencodé,
                             donc corrompu, sans qu'aucune erreur soit levée.
      content_base64 (str) — contenu binaire encodé en base64 (PDF, ODT, XLSX,
                             DOCX, image…). Espaces et retours à la ligne
                             tolérés ; un base64 invalide est refusé, jamais
                             décodé partiellement.
      local_path     (str) — fichier LOCAL à téléverser, chemin obligatoirement
                             RELATIF, cherché sur le poste qui exécute le
                             connecteur (pas dans le conteneur de la session
                             appelante), dans cet ordre :
                               1. la racine d'envoi NEXTCLOUD_UPLOAD_DIR ;
                               2. la racine de téléchargement
                                  NEXTCLOUD_DOWNLOAD_DIR (~/Downloads par
                                  défaut), où écrivent nextcloud_download_file
                                  et les connecteurs mail : une pièce jointe
                                  enregistrée avec un save_path relatif s'envoie
                                  avec le même chemin relatif.
                             La première racine où le fichier existe l'emporte ;
                             la réponse la nomme dans `local_root`. Sans
                             NEXTCLOUD_UPLOAD_DIR, les deux racines sont
                             confondues. Les dossiers de NEXTCLOUD_SAVE_DIRS ne
                             sont PAS lisibles ici. Absolu, `..` et symlink
                             sortant sont refusés : sans ce garde-fou, l'outil
                             recopie vers un dossier possiblement partagé
                             n'importe quel fichier lisible par le processus.
                             En cas de refus, `upload_roots` liste les racines
                             réellement consultées, résolues.

    Params complémentaires :
      path         (str)  — chemin absolu cible dans Nextcloud (ex: /Notes/todo.txt).
                            Le dossier parent doit exister (nextcloud_create_folder).
      content_type (str)  — type MIME de l'en-tête PUT ; déduit de l'extension
                            du chemin cible si vide, application/octet-stream
                            en dernier recours.
      overwrite    (bool) — True par défaut : un PUT remplace, c'est le
                            comportement historique. À False, la cible existante
                            est préservée et l'appel échoue (contrôle PROPFIND
                            préalable, doublé d'un `If-None-Match: *` qui rend
                            le refus atomique côté serveur).
      sha256       (str)  — condensat hexadécimal du fichier tel qu'il est à la
                            SOURCE. Fortement recommandé avec content_base64 :
                            un base64 recopié peut perdre un quantum entier et
                            rester décodable, auquel cas taille envoyée, taille
                            relue et serveur s'accordent tous sur un fichier
                            tronqué. En cas d'écart, rien n'est déposé. La
                            réponse porte de toute façon le `sha256` de ce qui a
                            été envoyé, à comparer à la source.

    Plafond : 25 Mo par fichier quelle que soit la source, réglable par
    NEXTCLOUD_MAX_UPLOAD_BYTES. Le contrôle a lieu AVANT tout appel réseau ;
    au-delà, passer par le client de synchronisation.

    Le dépôt est relu (PROPFIND) : `verified_size` et `verified_content_type`
    viennent du serveur, `size_mismatch` signale un écart avec ce qui a été
    envoyé, et `verify_warning` dit que la relecture a échoué plutôt que de
    laisser passer un `ok` non vérifié.
    """
    try:
        given = [
            name
            for name, present in (
                ("content", content is not None),
                ("content_base64", bool((content_base64 or "").strip())),
                ("local_path", bool((local_path or "").strip())),
            )
            if present
        ]
        if not given:
            return _compact({
                "error": "Aucune source fournie : content (texte), content_base64 "
                         "(binaire) ou local_path (fichier local)."
            })
        if len(given) > 1:
            return _compact({
                "error": "content, content_base64 et local_path sont exclusifs "
                         f"(reçus : {', '.join(given)})."
            })

        source = given[0]
        try:
            if source == "content":
                payload = (content or "").encode("utf-8")
            elif source == "content_base64":
                payload = _decode_base64(content_base64)
            else:
                local_file, local_root = _locate_upload_path(local_path)
                payload = _read_local_file(local_file)
        except ValueError as exc:
            refusal: dict[str, Any] = {"error": str(exc)}
            if source == "local_path":
                refusal["upload_root"] = os.path.realpath(_NC_UPLOAD_DIR)
                refusal["upload_root_configured"] = _NC_UPLOAD_DIR
                refusal["upload_roots"] = _upload_roots()
            return _compact(refusal)

        if len(payload) > _MAX_UPLOAD_BYTES:
            return _compact({
                "error": f"contenu de {len(payload)} octets — au-delà du plafond "
                         f"{_MAX_UPLOAD_BYTES} (NEXTCLOUD_MAX_UPLOAD_BYTES)."
            })

        try:
            digest = _check_declared_digest(payload, sha256)
        except ValueError as exc:
            return _compact({"error": str(exc), "path": path})

        ctype = (content_type or "").strip() or _guess_content_type(path)

        if not overwrite and await _resource_exists(path):
            return _compact({
                "error": f"{path} existe déjà (passer overwrite=True pour remplacer).",
                "path": path,
            })

        headers = {"Content-Type": ctype}
        if not overwrite:
            # Le contrôle ci-dessus laisse une fenêtre entre le PROPFIND et le
            # PUT ; l'en-tête la referme côté serveur.
            headers["If-None-Match"] = "*"
        try:
            await _webdav("PUT", path, extra_headers=headers, content=payload)
        except httpx.HTTPStatusError as exc:
            status = exc.response.status_code
            if status == 412:
                # Un PUT rejoué après une coupure réseau peut échouer ici alors
                # que le premier essai a bien écrit : le 412 dit « la cible
                # existe », pas « rien n'a été déposé ».
                return _compact({
                    "error": f"{path} existe déjà (refus du serveur, overwrite=False). "
                             "Si l'appel a été rejoué après une coupure réseau, le dépôt a pu "
                             "réussir au premier essai : vérifier avec nextcloud_get_file_info.",
                    "path": path,
                })
            if status in (404, 409):
                # Vérifié en production le 25/09/2026 : Nextcloud (sabre/dav)
                # répond 404 Sabre\DAV\Exception\NotFound sur un dossier parent
                # absent, là où la RFC laisse attendre un 409. Sans les deux, le
                # cas le plus banal du dépôt remonte en XML brut.
                parent = path.rsplit("/", 1)[0] or "/"
                return _compact({
                    "error": f"Erreur HTTP {status} : le dossier parent {parent} n'existe "
                             "pas (le créer avec nextcloud_create_folder).",
                    "path": path,
                })
            raise

        result = {
            "ok": True,
            "path": path,
            "size": len(payload),
            "source": source,
            "content_type": ctype,
            "sha256": digest,
        }
        if source == "local_path":
            result["local_root"] = local_root
        # Read-after-write : une taille annoncée par l'appelant ne prouve rien,
        # c'est le serveur qui dit ce qu'il a stocké.
        try:
            entry = await _propfind_entry(path)
        except Exception:
            entry = None
        if entry is None:
            result["verify_warning"] = (
                "relecture PROPFIND impossible : taille et type non vérifiés côté serveur"
            )
        else:
            result["verified_size"] = entry.get("size", 0)
            result["verified_content_type"] = entry.get("content_type", "")
            if entry.get("size", 0) != len(payload):
                result["size_mismatch"] = True
        return _compact(result)
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_create_folder(path: str) -> str:
    """Crée un dossier dans Nextcloud (MKCOL).

    Params : path (str) — chemin absolu du dossier à créer (ex: /Projets/nouveau-dossier).
    Les dossiers parents doivent exister.
    """
    try:
        await _webdav("MKCOL", path)
        return _compact({"ok": True, "path": path})
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_delete(path: str) -> str:
    """Supprime un fichier ou un dossier dans Nextcloud (DELETE).

    Params : path (str) — chemin absolu de la ressource à supprimer.
    Attention : la suppression d'un dossier est récursive.
    """
    try:
        await _webdav("DELETE", path)
        return _compact({"ok": True, "path": path, "deleted": True})
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_move(source_path: str, destination_path: str) -> str:
    """Déplace ou renomme un fichier/dossier dans Nextcloud (MOVE).

    Params :
      source_path      (str) — chemin source absolu.
      destination_path (str) — chemin destination absolu.
    """
    try:
        await _webdav(
            "MOVE",
            source_path,
            extra_headers={"Destination": _destination_header(destination_path), "Overwrite": "T"},
        )
        return _compact({"ok": True, "from": source_path, "to": destination_path})
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_copy(source_path: str, destination_path: str) -> str:
    """Copie un fichier ou dossier dans Nextcloud (COPY).

    Params :
      source_path      (str) — chemin source absolu.
      destination_path (str) — chemin destination absolu.
    """
    try:
        await _webdav(
            "COPY",
            source_path,
            extra_headers={"Destination": _destination_header(destination_path), "Overwrite": "T"},
        )
        return _compact({"ok": True, "from": source_path, "to": destination_path})
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


# ---------------------------------------------------------------------------
# Tools — Partage (OCS API)
# ---------------------------------------------------------------------------


@mcp.tool()
async def nextcloud_list_shares(path: str = "") -> str:
    """Liste les partages Nextcloud, avec filtre optionnel par chemin.

    Params :
      path (str, optionnel) — filtrer les partages sur ce chemin précis.

    Retourne pour chaque partage : id, share_type, share_with, path, permissions, url.
    Types de partage : 0=utilisateur, 1=groupe, 3=lien public, 4=e-mail, 6=dépôt fédéré.
    """
    try:
        params: dict = {}
        if path:
            params["path"] = path
        response = await _ocs_get("apps/files_sharing/api/v1/shares", params=params)
        data = _extract_ocs_data(response)
        shares = data if isinstance(data, list) else []
        formatted = [
            {
                "id": s.get("id"),
                "share_type": s.get("share_type"),
                "share_with": s.get("share_with"),
                "share_with_displayname": s.get("share_with_displayname"),
                "path": s.get("path"),
                "permissions": s.get("permissions"),
                "url": s.get("url"),
                "token": s.get("token"),
                "expiration": s.get("expiration"),
            }
            for s in shares
        ]
        return _compact({"count": len(formatted), "shares": formatted})
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_create_share(
    path: str,
    share_type: int,
    share_with: str = "",
    permissions: int = 1,
    password: str = "",
) -> str:
    """Crée un partage Nextcloud.

    Params :
      path        (str) — chemin absolu de la ressource à partager.
      share_type  (int) — 0=utilisateur, 1=groupe, 3=lien public.
      share_with  (str) — identifiant de l'utilisateur/groupe (ignoré pour lien public).
      permissions (int) — permissions : 1=lecture, 17=lecture+partage, 31=tout (défaut: 1).
      password    (str) — mot de passe pour les liens publics (optionnel).

    Retourne l'id, le token et l'URL du partage créé.
    """
    try:
        data: dict[str, Any] = {
            "path": path,
            "shareType": share_type,
            "permissions": permissions,
        }
        if share_with:
            data["shareWith"] = share_with
        if password:
            data["password"] = password
        response = await _ocs_post("apps/files_sharing/api/v1/shares", data=data)
        share = _extract_ocs_data(response)
        return _compact({
            "ok": True,
            "id": share.get("id"),
            "token": share.get("token"),
            "url": share.get("url"),
            "path": share.get("path"),
            "share_type": share.get("share_type"),
            "permissions": share.get("permissions"),
        })
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_delete_share(share_id: int) -> str:
    """Supprime un partage Nextcloud par son identifiant.

    Params :
      share_id (int) — identifiant numérique du partage (obtenu via nextcloud_list_shares).
    """
    try:
        await _ocs_delete(f"apps/files_sharing/api/v1/shares/{share_id}")
        return _compact({"ok": True, "share_id": share_id, "deleted": True})
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


# ---------------------------------------------------------------------------
# Tools — Collectifs (application Collectives, API OCS v1.0)
# ---------------------------------------------------------------------------
#
# Un collectif est un wiki adossé à une équipe (« circle ») : le créer par
# MKCOL sous le dossier des collectifs ne crée qu'un dossier ordinaire, sans
# équipe, sans membres et sans URL d'application. Les trois outils ci-dessous
# passent par l'API de l'application ; les pages, elles, restent des fichiers
# Markdown que les outils de fichiers lisent et écrivent directement.
#
# Références (application Collectives 4.x, équipes Nextcloud) :
#   GET  /ocs/v2.php/apps/collectives/api/v1.0/collectives
#   POST /ocs/v2.php/apps/collectives/api/v1.0/collectives           {name, emoji}
#   GET  /ocs/v2.php/apps/collectives/api/v1.0/collectives/{id}/pages
#   GET  /ocs/v2.php/apps/collectives/api/v1.0/settings/user/user_folder
#   GET  /ocs/v2.php/apps/circles/circles/{circleId}/members
#   POST /ocs/v2.php/apps/circles/circles/{circleId}/members/multi   {members: [{id, type}]}
# Adresse d'un collectif : « {slug}-{id} » (ex. Hermine-25), ou son nom pour
# un collectif antérieur aux slugs ; adresse d'une page : voir _page_link.

_COLLECTIVES_API = "apps/collectives/api/v1.0"
_COLLECTIVE_INDEX_PAGE = "Readme.md"
_MEMBER_TYPES = {0: "single", 1: "user", 2: "group", 4: "mail", 8: "contact",
                 16: "team", 10000: "app"}
_MEMBER_LEVELS = {0: "none", 1: "member", 4: "moderator", 8: "admin", 9: "owner"}
# Préfixes acceptés par nextcloud_create_collective(members=...) → type d'équipe.
_MEMBER_PREFIXES = {"user": 1, "group": 2, "team": 16}


def _collectives_app_url() -> str:
    """Racine web de l'application (route collectives.start.index)."""
    if not _NC_URL:
        raise ValueError("NEXTCLOUD_URL doit être configuré.")
    return f"{_NC_URL}/apps/collectives/"


def _collective_url_path(collective: dict) -> str:
    """Segment d'URL d'un collectif, comme Collective::getUrlPath()."""
    slug = collective.get("slug")
    if slug:
        return f"{slug}-{collective.get('id')}"
    return str(collective.get("name") or "")


def _collective_url(collective: dict) -> str:
    return _collectives_app_url() + urllib.parse.quote(_collective_url_path(collective), safe="")


def _page_link(collective: dict, page: dict) -> str:
    """URL absolue d'une page, comme PageService::getPageLink() de l'application.

    Page avec slug : « {collectif}/{slug}-{id} ». Sans slug (collectif ancien) :
    « {collectif}/{dossier}/{titre}?fileId={id} », sans titre pour une page
    d'index (Readme.md) et sans fileId pour la page d'accueil.
    """
    parts = [urllib.parse.quote(_collective_url_path(collective), safe="")]
    query = ""
    if page.get("slug"):
        parts.append(urllib.parse.quote(f"{page['slug']}-{page.get('id')}", safe=""))
    else:
        file_path = page.get("filePath") or ""
        if file_path:
            parts.append("/".join(urllib.parse.quote(seg, safe="")
                                  for seg in file_path.split("/")))
        if page.get("fileName") != _COLLECTIVE_INDEX_PAGE:
            parts.append(urllib.parse.quote(str(page.get("title") or ""), safe=""))
        if page.get("parentId") not in (0, None):
            query = f"?fileId={page.get('id')}"
    return _collectives_app_url() + "/".join(p for p in parts if p) + query


def _nfc_path(path: str) -> str:
    """Chemin normalisé pour comparaison : NFC, slash initial, sans slash final."""
    clean = posixpath.normpath("/" + unicodedata.normalize("NFC", path.strip()).lstrip("/"))
    return "/" if clean in ("/", "//") else clean


async def _collectives_folder() -> tuple[str | None, str | None]:
    """Dossier des collectifs de l'utilisateur (réglage user_folder) et avertissement.

    L'application le fixe à la première ouverture, dans la langue de
    l'utilisateur (« /.Collectifs » en français). Vide ou illisible : None, et
    l'avertissement le dit plutôt que de deviner un chemin.
    """
    try:
        data = _extract_ocs_data(
            await _ocs_get(f"{_COLLECTIVES_API}/settings/user/user_folder"))
    except Exception as exc:
        return None, f"Dossier des collectifs illisible : {_format_error(exc)}"
    folder = data.get("user_folder") if isinstance(data, dict) else None
    if not folder:
        return None, ("Dossier des collectifs non défini pour cet utilisateur : "
                      "ouvrir une fois l'application Collectifs dans le navigateur.")
    return "/" + str(folder).strip("/"), None


def _collective_folder(collective: dict, root: str | None) -> str | None:
    if not root or not collective.get("name"):
        return None
    return f"{root.rstrip('/')}/{collective['name']}"


def _collective_summary(collective: dict, root: str | None) -> dict:
    return {
        "id": collective.get("id"),
        "name": collective.get("name"),
        "emoji": collective.get("emoji"),
        "slug": collective.get("slug"),
        "url_path": _collective_url_path(collective),
        "url": _collective_url(collective),
        "folder": _collective_folder(collective, root),
        "circle_id": collective.get("circleId"),
        "level": _MEMBER_LEVELS.get(collective.get("level"), collective.get("level")),
        "can_edit": collective.get("canEdit"),
        "can_share": collective.get("canShare"),
    }


async def _team_members(circle_id: str) -> list[dict]:
    """Membres d'une équipe, via l'API des équipes (circles)."""
    response = await _ocs_get(
        f"apps/circles/circles/{urllib.parse.quote(circle_id, safe='')}/members")
    data = _extract_ocs_data(response)
    members = data if isinstance(data, list) else []
    return [
        {
            "id": m.get("userId"),
            "display_name": m.get("displayName"),
            "type": _MEMBER_TYPES.get(m.get("userType"), m.get("userType")),
            "level": _MEMBER_LEVELS.get(m.get("level"), m.get("level")),
            "status": m.get("status"),
        }
        for m in members if isinstance(m, dict)
    ]


async def _fetch_collectives() -> list[dict]:
    data = _extract_ocs_data(await _ocs_get(f"{_COLLECTIVES_API}/collectives"))
    items = data.get("collectives", []) if isinstance(data, dict) else []
    return [c for c in items if isinstance(c, dict)]


def _collectives_hint(exc: Exception) -> str:
    """Erreur formatée, avec l'hypothèse « application absente » sur un 404."""
    message = _format_error(exc)
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 404:
        message = _append_sentence(
            message, " L'application Collectifs est peut-être absente ou désactivée "
            "sur cette instance, ou l'objet demandé n'existe pas.")
    return message


def _parse_member_specs(members: list[str]) -> list[dict]:
    """« alice », « user:alice », « group:equipe », « team:<circleId> » → {id, type}."""
    parsed: list[dict] = []
    for raw in members:
        spec = str(raw).strip()
        prefix, sep, ident = spec.partition(":")
        if sep and prefix in _MEMBER_PREFIXES:
            kind, ident = _MEMBER_PREFIXES[prefix], ident.strip()
        else:
            kind, ident = 1, spec
        if not ident:
            raise ValueError(f"Membre vide ou mal formé : {raw!r}. Formats : "
                             "« alice », « user:alice », « group:<gid> », « team:<id> ».")
        parsed.append({"id": ident, "type": kind})
    return parsed


@mcp.tool()
async def nextcloud_list_collectives(include_members: bool = True) -> str:
    """Liste les collectifs (wikis de l'application Collectifs) accessibles.

    Params :
      include_members (bool, défaut True) — lit aussi les membres de l'équipe de
                      chaque collectif (un appel par collectif).

    Retourne, pour chaque collectif : id, name, emoji, slug, url_path (ex.
    « Hermine-25 »), url (adresse web), folder (dossier WebDAV, ex.
    « /.Collectifs/Hermine »), circle_id, level de l'utilisateur, can_edit,
    can_share, et members (id, display_name, type, level, status). Une équipe
    illisible donne members=null et members_error, sans faire échouer la liste.

    Les pages d'un collectif sont des fichiers Markdown sous `folder`
    (« Page.md », ou « Page/Readme.md » pour une page qui a des sous-pages) :
    les lire et les écrire avec nextcloud_list_files, nextcloud_download_file et
    nextcloud_upload_file. nextcloud_get_collective_page_url en donne l'adresse.
    """
    try:
        collectives = await _fetch_collectives()
        root, warning = await _collectives_folder()
        out = []
        for collective in collectives:
            entry = _collective_summary(collective, root)
            if include_members:
                circle_id = collective.get("circleId")
                if not circle_id:
                    entry["members"] = None
                    entry["members_error"] = "Équipe du collectif non communiquée par l'application."
                else:
                    try:
                        entry["members"] = await _team_members(str(circle_id))
                    except Exception as exc:
                        entry["members"] = None
                        entry["members_error"] = _format_error(exc)
            out.append(entry)
        result: dict[str, Any] = {
            "count": len(out),
            "collectives_folder": root,
            "collectives": out,
        }
        if warning:
            result["warning"] = warning
        return _compact(result)
    except Exception as exc:
        return _compact({"error": _collectives_hint(exc)})


@mcp.tool()
async def nextcloud_create_collective(
    name: str,
    emoji: str = "",
    members: list[str] | None = None,
) -> str:
    """Crée un collectif (wiki de l'application Collectifs) et son équipe.

    Ne pas utiliser nextcloud_create_folder pour cela : un dossier créé sous le
    dossier des collectifs n'est pas un collectif.

    Params :
      name    (str) — nom du collectif ; c'est aussi le nom de son dossier et de
                      son équipe. Refusé si un collectif ou une équipe porte déjà ce nom.
      emoji   (str, optionnel) — icône, un emoji (ex. « 📚 »).
      members (list[str], optionnel) — membres ajoutés à l'équipe après création :
                      « alice » ou « user:alice » (compte), « group:<gid> » (groupe),
                      « team:<circleId> » (autre équipe). Le créateur est propriétaire.

    Retourne ok, collective (mêmes champs que nextcloud_list_collectives, dont
    url et folder), info (message de l'application), et, si des membres sont
    demandés, members_added et members (relus). Si la création réussit mais que
    l'ajout des membres échoue, la réponse garde ok=true, members_added=false et
    members_error : NE PAS rejouer la création (le nom serait refusé), ajouter
    les membres par l'interface Équipes.

    En cas d'erreur réseau sur la création, l'état est inconnu : vérifier avec
    nextcloud_list_collectives avant de rejouer.

    La page d'accueil (Readme.md) et les autres pages sont ensuite des fichiers
    Markdown sous `folder`, à écrire avec nextcloud_upload_file.
    """
    try:
        clean = (name or "").strip()
        if not clean:
            return _compact({"error": "Le nom du collectif est obligatoire."})
        specs = _parse_member_specs(members or [])
        payload: dict[str, Any] = {"name": clean}
        if emoji.strip():
            payload["emoji"] = emoji.strip()
        data = _extract_ocs_data(
            await _ocs_post_json(f"{_COLLECTIVES_API}/collectives", payload))
        collective = data.get("collective") if isinstance(data, dict) else None
        if not isinstance(collective, dict):
            return _compact({"error": (
                "Réponse de création illisible : vérifier avec "
                "nextcloud_list_collectives avant de rejouer."), "response": data})
        root, warning = await _collectives_folder()
        result: dict[str, Any] = {
            "ok": True,
            "collective": _collective_summary(collective, root),
            "info": data.get("info") or None,
        }
        if warning:
            result["warning"] = warning
        if specs:
            circle_id = collective.get("circleId")
            try:
                if not circle_id:
                    raise ValueError("équipe du collectif non communiquée par l'application.")
                await _ocs_post_json(
                    f"apps/circles/circles/{urllib.parse.quote(str(circle_id), safe='')}"
                    "/members/multi",
                    {"members": specs},
                )
            except Exception as exc:
                result["members_added"] = False
                result["members_error"] = _format_error(exc)
                result["members_requested"] = specs
                result["warning"] = _append_sentence(
                    result.get("warning") or "",
                    " Collectif créé, membres non ajoutés : ne pas rejouer la création ; "
                    "ajouter les membres par l'interface Équipes.").strip()
                return _compact(result)
            result["members_added"] = True
            try:
                result["members"] = await _team_members(str(circle_id))
            except Exception as exc:
                result["members"] = None
                result["members_error"] = _format_error(exc)
        return _compact(result)
    except ValueError as exc:
        return _compact({"error": str(exc)})
    except Exception as exc:
        message = _collectives_hint(exc)
        if getattr(exc, "write_state", "") == "inconnu" or (
                isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500):
            message = _append_sentence(
                message, " Relire avec nextcloud_list_collectives avant toute nouvelle "
                "tentative : le collectif existe peut-être déjà.")
        return _compact({"error": message})


def _match_collective(collectives: list[dict], ref: str) -> dict | None:
    """Par id numérique, par nom (casse ignorée) ou par segment d'URL (« Hermine-25 »)."""
    ref = ref.strip()
    for c in collectives:
        if ref.isdigit() and str(c.get("id")) == ref:
            return c
    folded = unicodedata.normalize("NFC", ref).casefold()
    for c in collectives:
        if unicodedata.normalize("NFC", str(c.get("name") or "")).casefold() == folded:
            return c
    for c in collectives:
        if _collective_url_path(c) == ref:
            return c
    return None


def _page_dav_path(page: dict, folder: str | None) -> str | None:
    base = page.get("collectivePath") or (folder or "").lstrip("/")
    if not base:
        return None
    parts = [base.strip("/"), (page.get("filePath") or "").strip("/"), page.get("fileName") or ""]
    return _nfc_path("/".join(p for p in parts if p))


@mcp.tool()
async def nextcloud_get_collective_page_url(
    collective: str,
    page_path: str = "",
    page_id: int = 0,
) -> str:
    """Donne l'adresse web d'un collectif ou d'une de ses pages.

    Params :
      collective (str) — id, nom (casse ignorée) ou segment d'URL (« Hermine-25 »).
      page_path  (str, optionnel) — fichier de la page : chemin WebDAV complet
                 (« /.Collectifs/Hermine/Installation.md ») ou relatif au
                 collectif (« Installation.md », « Guide/Readme.md »). L'extension
                 peut être omise : « Guide » trouve « Guide.md » ou « Guide/Readme.md ».
      page_id    (int, optionnel) — identifiant de fichier de la page.
      Sans page_path ni page_id : adresse de la page d'accueil du collectif.

    Retourne url, collective (id, name, url, folder) et page (id, title, path,
    parent_id). Les pages sont des fichiers Markdown sous le dossier du
    collectif, créés et modifiés avec les outils de fichiers ; une page qui
    vient d'être déposée par WebDAV peut n'apparaître qu'après le prochain
    passage de l'application sur le dossier (rejouer l'appel si elle est
    annoncée introuvable juste après son dépôt).
    """
    try:
        collectives = await _fetch_collectives()
        target = _match_collective(collectives, collective or "")
        if target is None:
            return _compact({
                "error": f"Collectif introuvable : {collective!r}.",
                "available": [
                    {"id": c.get("id"), "name": c.get("name"),
                     "url_path": _collective_url_path(c)} for c in collectives],
            })
        root, warning = await _collectives_folder()
        folder = _collective_folder(target, root)
        summary = {"id": target.get("id"), "name": target.get("name"),
                   "url": _collective_url(target), "folder": folder}
        if not page_path.strip() and not page_id:
            result: dict[str, Any] = {"url": summary["url"], "collective": summary, "page": None}
            if warning:
                result["warning"] = warning
            return _compact(result)

        data = _extract_ocs_data(await _ocs_get(
            f"{_COLLECTIVES_API}/collectives/{target.get('id')}/pages"))
        pages = data.get("pages", []) if isinstance(data, dict) else []
        pages = [p for p in pages if isinstance(p, dict)]

        candidates: list[str] = []
        if page_path.strip():
            raw = page_path.strip()
            if not raw.startswith("/"):
                base = folder or ("/" + str(pages[0].get("collectivePath") or "").strip("/")
                                  if pages else None)
                if not base or base == "/":
                    return _compact({"error": (
                        "Chemin relatif impossible à résoudre : dossier du collectif "
                        "inconnu. Donner le chemin WebDAV complet ou page_id."),
                        "warning": warning})
                raw = f"{base}/{raw}"
            wanted = _nfc_path(raw)
            candidates = [wanted]
            if not wanted.endswith(".md"):
                candidates += [wanted + ".md", f"{wanted}/{_COLLECTIVE_INDEX_PAGE}"]

        found = None
        for page in pages:
            if page_id and page.get("id") != page_id:
                continue
            if candidates and _page_dav_path(page, folder) not in candidates:
                continue
            found = page
            break
        if found is None:
            return _compact({
                "error": ("Page introuvable dans le collectif "
                          f"{target.get('name')!r} (page_path={page_path!r}, "
                          f"page_id={page_id or None}). Vérifier le fichier avec "
                          "nextcloud_list_files ; une page tout juste déposée peut "
                          "demander quelques instants avant d'être indexée."),
                "collective": summary,
                "pages_scanned": len(pages),
            })
        result = {
            "url": _page_link(target, found),
            "collective": summary,
            "page": {
                "id": found.get("id"),
                "title": found.get("title"),
                "path": _page_dav_path(found, folder),
                "parent_id": found.get("parentId"),
            },
        }
        if warning:
            result["warning"] = warning
        return _compact(result)
    except Exception as exc:
        return _compact({"error": _collectives_hint(exc)})


# ---------------------------------------------------------------------------
# Tools — Recherche et statut
# ---------------------------------------------------------------------------


def _search_entry_path(entry: dict) -> str:
    """Chemin du fichier derrière une entrée Unified Search, "" si indéterminable."""
    attributes = entry.get("attributes") or {}
    if isinstance(attributes, dict) and attributes.get("path"):
        return _normalize_path(str(attributes["path"]))
    # Repli : le provider `files` met le chemin du dossier parent en subline.
    subline = entry.get("subline") or ""
    return _normalize_path(subline) if subline.startswith("/") else ""


@mcp.tool()
async def nextcloud_search(query: str, path: str = "/", cursor: str = "") -> str:
    """Recherche des fichiers par NOM DE FICHIER uniquement (Unified Search).

    ⚠️ Ce n'est PAS une recherche plein texte. Le provider `files` de l'Unified
    Search ne compare le terme qu'au NOM du fichier, comme une SOUS-CHAÎNE
    CONTIGUË insensible à la casse. Le contenu des fichiers n'est ni indexé ni
    lu, et le nom des dossiers parents n'entre pas dans la comparaison.
    Conséquence : un terme fléchi ou dérivé ne matche pas. « transcription » ne
    remonte AUCUN fichier de /MeetingRec_Transcripts/, parce que
    « transcription » n'est pas une sous-chaîne de « Transcripts ». Utiliser une
    racine plus courte (« transcript »), ou nextcloud_list_files avec un glob.

    Params :
      query  (str) — sous-chaîne à chercher dans les noms de fichiers.
      path   (str) — ne conserver que les résultats sous ce chemin. L'API ne
                     sait pas restreindre la recherche à un dossier : le filtre
                     est appliqué côté client, page après page. Avec un
                     filtre, l'outil enchaîne les pages serveur (25 entrées
                     chacune) jusqu'à remplir une page filtrée, épuiser les
                     résultats ou atteindre 8 pages (200 entrées).
      cursor (str) — curseur de pagination renvoyé par un appel précédent.

    Réponse :
      count          — résultats rendus, après filtre.
      server_entries — entrées lues côté serveur, toutes pages confondues.
      pages_scanned  — pages serveur lues dans cet appel.
      truncated      — d'autres résultats peuvent exister : rappeler l'outil
                       avec `cursor`.
      conclusive     — avec un filtre `path` seulement. false : la borne de
                       pages a été atteinte (ou le curseur serveur n'avance
                       plus) avant la fin des résultats, un `count` faible ou
                       nul ne prouve PAS l'absence de fichier sous ce chemin ;
                       `warning` le dit. Rappeler avec `cursor`, ou lister le
                       dossier avec nextcloud_list_files.
    """
    try:
        prefix = _normalize_path(path) if path else "/"
        filtered = prefix != "/"
        max_pages = _SEARCH_MAX_PAGES if filtered else 1

        results: list[dict] = []
        server_entries = 0
        pages = 0
        current = cursor or ""
        next_cursor = None
        truncated = False
        stalled = False
        while True:
            params: dict = {"term": query, "limit": _SEARCH_LIMIT}
            if current:
                params["cursor"] = current
            response = await _request(
                "GET",
                f"{_NC_URL}/ocs/v2.php/search/providers/files/search",
                extra_headers={"OCS-APIRequest": "true"},
                params=params,
            )
            pages += 1
            data = response.get("ocs", {}).get("data", {}) if isinstance(response, dict) else {}
            entries = data.get("entries") or []
            server_entries += len(entries)

            for entry in entries:
                entry_path = _search_entry_path(entry)
                if filtered and entry_path and not (
                    entry_path == prefix or entry_path.startswith(prefix + "/")
                ):
                    continue
                item = {"title": entry.get("title"), "resourceUrl": entry.get("resourceUrl")}
                if entry_path:
                    item["path"] = entry_path
                else:
                    # Pas de chemin exploitable : la subline reste le seul repère.
                    item["subline"] = entry.get("subline")
                results.append(item)

            # La troncature se mesure sur ce que le SERVEUR a renvoyé, pas sur
            # ce qui survit au filtre de chemin : sinon une page entièrement
            # filtrée passerait pour une fin de résultats.
            truncated = len(entries) >= _SEARCH_LIMIT
            raw_next = data.get("cursor")
            next_cursor = str(raw_next) if raw_next not in (None, "") else None
            if not truncated or not next_cursor:
                break
            if next_cursor == current:
                # Un curseur qui n'avance pas relirait la même page sans fin.
                stalled = True
                break
            if len(results) >= _SEARCH_LIMIT or pages >= max_pages:
                break
            current = next_cursor

        out: dict[str, Any] = {
            "query": query,
            "count": len(results),
            "server_entries": server_entries,
            "pages_scanned": pages,
            "truncated": truncated,
            "match": "nom de fichier, sous-chaîne contiguë, sans indexation du contenu",
            "results": results,
        }
        if truncated and next_cursor and not stalled:
            out["cursor"] = next_cursor
        if filtered:
            out["path_filter"] = prefix
            conclusive = not truncated
            out["conclusive"] = conclusive
            if not conclusive:
                out["warning"] = (
                    f"filtre {prefix} appliqué à {server_entries} entrées serveur sur "
                    f"{pages} page(s) seulement : un résultat absent ici peut exister plus "
                    "loin. "
                    + ("Rappeler l'outil avec `cursor`." if "cursor" in out else
                       "Le curseur serveur n'avance plus : lister le dossier avec "
                       "nextcloud_list_files.")
                )
        return _compact(out)
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_status() -> str:
    """Retourne les informations de statut et la version du serveur Nextcloud.

    Aucun paramètre requis. Utile pour vérifier la connectivité et la version.
    """
    try:
        response = await _request("GET", f"{_NC_URL}/status.php")
        if isinstance(response, (bytes, bytearray)):
            import json as _json
            response = _json.loads(response.decode("utf-8"))
        return _compact({
            "installed": response.get("installed"),
            "maintenance": response.get("maintenance"),
            "needsDbUpgrade": response.get("needsDbUpgrade"),
            "version": response.get("version"),
            "versionstring": response.get("versionstring"),
            "edition": response.get("edition"),
            "productname": response.get("productname"),
        })
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


@mcp.tool()
async def nextcloud_user_info() -> str:
    """Retourne les informations de l'utilisateur Nextcloud connecté.

    Aucun paramètre requis. Retourne : id, displayname, email, quota, groupes.
    """
    try:
        response = await _ocs_get("cloud/user")
        data = _extract_ocs_data(response)
        quota = data.get("quota", {})
        return _compact({
            "id": data.get("id"),
            "displayname": data.get("displayname"),
            "email": data.get("email"),
            "language": data.get("language"),
            "groups": data.get("groups", []),
            "quota": {
                "free": quota.get("free"),
                "used": quota.get("used"),
                "total": quota.get("total"),
                "relative": quota.get("relative"),
                "quota": quota.get("quota"),
            },
            "enabled": data.get("enabled"),
        })
    except Exception as exc:
        return _compact({"error": _format_error(exc)})


# ---------------------------------------------------------------------------
# Point d'entrée
# ---------------------------------------------------------------------------

def main() -> None:
    """Point d'entree du serveur MCP (stdio)."""
    mcp.run()


if __name__ == "__main__":
    main()
