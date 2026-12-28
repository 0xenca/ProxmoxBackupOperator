"""Idiomas. La app piensa y guarda en español, y traduce solo al enseñar.

Así el historial, la auditoría y los avisos salen siempre en el idioma elegido, también los apuntes antiguos.
Cada archivo de `idiomas/` es un JSON «texto en español»: «traducción». En los textos con partes variables,
`{x}` se deja igual y `{x:t}` se traduce a su vez. Para añadir un idioma basta con otro archivo.
"""
from __future__ import annotations

import json
import re
from functools import lru_cache
from pathlib import Path

FOLDER = Path(__file__).parent / "idiomas"
LANGUAGES = {"en": "English", "es": "Español"}
_HOLE = re.compile(r"\{(\w+)(:t)?\}")


@lru_cache
def _catalog(lang: str) -> tuple[dict, list]:
    texts = json.loads((FOLDER / f"{lang}.json").read_text(encoding="utf-8"))
    patterns = []
    for source, target in texts.items():
        if not _HOLE.search(source):
            continue
        parts, last = [], 0
        for m in _HOLE.finditer(source):
            parts += [re.escape(source[last:m.start()]), f"(?P<{m[1]}>.*?)"]
            last = m.end()
        nested = {m[1] for m in _HOLE.finditer(source) if m[2]}
        patterns.append((len(_HOLE.sub("", source)), re.compile("".join(parts) + re.escape(source[last:]), re.S), target, nested))
    patterns.sort(key=lambda p: -p[0])  # primero el más concreto
    return {k: v for k, v in texts.items() if not _HOLE.search(k)}, patterns


def _known(text: str, lang: str) -> str | None:
    exact, patterns = _catalog(lang)
    if " → " in text and text not in exact:
        return None
    for ending in ("", "."):  # al unir frases se les quita a veces el punto final
        if text + ending in exact:
            out = exact[text + ending]
        else:
            for _, pattern, target, nested in patterns:
                m = pattern.fullmatch(text + ending)
                if m:
                    values = {k: translate(v, lang) if k in nested else v for k, v in m.groupdict().items()}
                    out = _HOLE.sub(lambda h: values[h[1]], target)
                    break
            else:
                continue
        return out.removesuffix(ending) if ending else out
    return None


def _piece(text: str, lang: str) -> str:
    """Un trozo que no es una frase conocida: una lista, un cambio «ajuste: antes → después» o un dato."""
    if "; " in text:
        return "; ".join(translate(x, lang) for x in text.split("; "))
    m = re.fullmatch(r"([^:]+): (.*) → (.*)", text)
    if m:
        return f"{translate(m[1], lang)}: {translate(m[2], lang)} → {translate(m[3], lang)}"
    parts = [_catalog(lang)[0].get(x) for x in text.split(", ")]
    return ", ".join(parts) if all(parts) else text


@lru_cache(maxsize=20000)
def translate(text: str, lang: str) -> str:
    if lang not in LANGUAGES or lang == "es" or not text.strip():
        return text
    body = text.strip()
    start = text.index(body)
    pieces, out, at, unknown = body.split(". "), [], 0, False
    while at < len(pieces):
        for end in range(at + 1, len(pieces) + 1):
            found = _known(". ".join(pieces[at:end]), lang)
            if found is not None:
                break
        else:
            end, found, unknown = at + 1, _piece(pieces[at], lang), True
        out.append(found)
        at = end
    # Frase a frase no salía entera: puede ser un texto conocido de varias frases.
    whole = _known(body, lang) if unknown and len(pieces) > 1 or body in _catalog(lang)[0] else None
    return text[:start] + dates(". ".join(out) if whole is None else whole) + text[start + len(body):]


def dates(text: str) -> str:
    """Fuera del español, las fechas van como 2026-12-31: día y mes no se pueden confundir."""
    text = re.sub(r"\b(\d\d)/(\d\d)/(\d{4})(?: a las (?=\d\d:))?", lambda m: f"{m[3]}-{m[2]}-{m[1]}" + (" " if "a las" in m[0] else ""), text)
    return re.sub(r"\b(\d\d)/(\d\d)/(\d\d)(?= \d\d:\d\d)", r"20\3-\2-\1", text)
