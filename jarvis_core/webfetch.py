"""Téléchargement web sûr pour le navigateur intégré, et recherche Wikipédia (sans clé).

Remplace l'ancien collect.py (collecte pour la base de connaissances, supprimée en 0.9.0) :
il ne reste que ce dont le navigateur a besoin — récupérer une page publique en refusant
les adresses du réseau local, et interroger Wikipédia en mode lecture.
"""
import ipaddress
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request

MAX_FETCH = 8 * 1024 * 1024
UA = "MiloPersonnel/0.9 (assistant personnel local ; usage individuel)"


class WebError(Exception):
    pass


def _check_host(url, allow_private):
    u = urllib.parse.urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise WebError("Adresse refusée : seules les adresses http(s) sont acceptées")
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except OSError:
        raise WebError(f"Site introuvable : {u.hostname}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast:
            raise WebError("Adresse refusée : elle pointe vers le réseau local")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_private):
        self.allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_host(newurl, self.allow_private)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, allow_private=False, timeout=30, headers=None):
    """Télécharge une page ou un fichier public. -> (octets, type de contenu, adresse finale)"""
    _check_host(url, allow_private)
    handlers = [_Redirects(allow_private)]
    if allow_private:
        handlers.append(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,application/pdf,text/plain,*/*",
                                               **(headers or {})})
    try:
        with urllib.request.build_opener(*handlers).open(req, timeout=timeout) as r:
            data = r.read(MAX_FETCH + 1)
            if len(data) > MAX_FETCH:
                raise WebError("Page trop volumineuse (8 Mo au maximum)")
            return data, (r.headers.get("Content-Type") or "").split(";")[0].strip().lower(), r.geturl()
    except urllib.error.HTTPError as e:
        raise WebError(f"Le site a répondu {e.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise WebError(f"Téléchargement impossible ({getattr(e, 'reason', e)})") from None


class Wikipedia:
    """Recherche Wikipédia pour le mode lecture du navigateur (aucune clé requise)."""

    def __init__(self, api="https://{lang}.wikipedia.org/w/api.php", allow_private=False):
        self.api, self.allow_private = api, allow_private

    def search(self, query, lang="fr", limit=8):
        if not re.fullmatch(r"[a-z]{2,3}", lang):
            raise WebError("Langue invalide")
        url = self.api.format(lang=lang) + "?" + urllib.parse.urlencode(
            {"action": "query", "list": "search", "srsearch": query, "srlimit": limit,
             "format": "json", "formatversion": "2"})
        data, _, _ = fetch(url, self.allow_private, 25)
        try:
            j = json.loads(data.decode("utf-8"))
        except ValueError:
            raise WebError("Réponse illisible de Wikipédia") from None
        out = []
        for s in j.get("query", {}).get("search", []):
            out.append({"title": s["title"], "lang": lang,
                        "snippet": re.sub(r"<[^>]+>", "", s.get("snippet", "")).replace("&quot;", '"'),
                        "url": f"https://{lang}.wikipedia.org/wiki/" + urllib.parse.quote(s["title"].replace(" ", "_"))})
        return out
