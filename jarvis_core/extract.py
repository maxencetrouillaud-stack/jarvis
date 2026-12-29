"""Petits utilitaires de texte pour le mode lecture du navigateur.

L'extraction de documents importés (DOCX, XLSX, PPTX, ODT, RTF…) servait à la base de
connaissances, supprimée en 0.9.0. Il ne reste que le décodage, le nettoyage et la
lecture du texte des PDF ouverts dans le navigateur.
PDF : nécessite le module facultatif « pypdf » (py -m pip install pypdf).
"""
import io
import re


class ExtractError(Exception):
    pass


def decode(data: bytes) -> str:
    encs = ("utf-16",) if data[:2] in (b"\xff\xfe", b"\xfe\xff") else ("utf-8-sig", "cp1252")
    for enc in encs:
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return data.decode("latin-1", "replace")


def clean(text: str) -> str:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    text = re.sub(r"[ \t ]+", " ", text)
    text = re.sub(r" ?\n ?", "\n", text)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def pdf_segments(data: bytes):
    try:
        import pypdf
    except ImportError:
        raise ExtractError("La lecture des PDF demande le module « pypdf ». Dans une invite de commandes : "
                           "py -m pip install pypdf  — puis relancez Milo.") from None
    try:
        reader = pypdf.PdfReader(io.BytesIO(data))
        if reader.is_encrypted:
            try:
                reader.decrypt("")
            except Exception:
                raise ExtractError("PDF protégé par mot de passe") from None
        segs = []
        for i, page in enumerate(reader.pages):
            txt = clean(page.extract_text() or "")
            if txt:
                segs.append((f"p. {i + 1}", txt))
    except ExtractError:
        raise
    except Exception as e:
        raise ExtractError(f"PDF illisible ({type(e).__name__})") from None
    if not segs:
        raise ExtractError("Aucun texte dans ce PDF (document scanné ? La reconnaissance de caractères n'est pas gérée)")
    return segs

