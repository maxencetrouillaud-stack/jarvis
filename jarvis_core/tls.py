"""Connexions HTTPS de Milo : vérification des certificats toujours activée, racines toujours trouvables.

Sur certains PC Windows (Python du Microsoft Store, magasin de certificats incomplet…), Python ne trouve
aucune autorité racine et refuse tout site HTTPS : « SSL certificate verify failed : unable to get local
issuer certificate ». Milo combine donc, dans cet ordre, sans jamais désactiver la vérification :
  1. truststore, s'il est installé : le magasin de certificats du système (Windows), comme Edge/Chrome ;
  2. le contexte par défaut de Python (magasin du système sous Windows) ;
  3. en complément, les racines publiques Mozilla livrées dans cacert.pem (et certifi s'il est installé).
Un certificat invalide ou un site qui se fait passer pour un autre reste refusé.
"""
import ssl
import urllib.error
import urllib.request
from pathlib import Path

_BUNDLE = Path(__file__).with_name("cacert.pem")
_ctx = None


def ssl_context():
    """Contexte TLS partagé : système d'abord, racines publiques livrées en complément."""
    global _ctx
    if _ctx is not None:
        return _ctx
    ctx = None
    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    except Exception:
        ctx = None
    if ctx is None:
        ctx = ssl.create_default_context()
    # Complément : racines publiques (Mozilla). load_verify_locations ajoute aux racines déjà présentes,
    # il ne remplace pas celles du système (un antivirus qui inspecte le trafic garde donc sa racine).
    for cafile in (_BUNDLE, _certifi_where()):
        if cafile and Path(cafile).exists():
            try:
                ctx.load_verify_locations(cafile=str(cafile))
            except (ssl.SSLError, OSError):
                pass
    _ctx = ctx
    return ctx


def _certifi_where():
    try:
        import certifi
        return certifi.where()
    except Exception:
        return None


def https_opener(*handlers):
    """Ouvreur urllib avec le contexte TLS de Milo (à utiliser pour tout téléchargement HTTPS)."""
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=ssl_context()), *handlers)


def is_certificate_error(e):
    reason = getattr(e, "reason", e)
    return isinstance(reason, ssl.SSLCertVerificationError) or "certificate verify failed" in str(reason).lower()


def friendly_error(e, what="Le téléchargement"):
    """Message en français simple ; le détail technique reste en fin de message, entre parenthèses."""
    reason = getattr(e, "reason", e)
    if is_certificate_error(e):
        return (f"{what} a été arrêté : Milo n'a pas pu vérifier l'identité du site (certificat de sécurité). "
                "Vérifiez la date et l'heure du PC, puis réessayez ; si ça continue, le site ou le réseau "
                f"a peut-être un problème. (détail : {reason})")
    return f"{what} impossible ({reason})"
