"""Classify the user's reply that follows a finished task.

Labels:
  accepted     -> the bet is won
  correction   -> the bet is lost (the agent got something wrong)
  new_request  -> the bet is void (the user moved on; nothing to judge)
  unclear      -> the bet is void (better no data than wrong data)

This is a deliberately simple, transparent, bilingual (English/Italian)
heuristic. Every decision stores its label and a local excerpt of the reply so
it can be audited, corrected with ``delfi void``/``delfi settle`` or
re-labelled later by a stronger classifier.
"""

from __future__ import annotations

import re

_CORRECTION = [
    r"\bnon (funziona|va|compila|parte|gira|carica|torna|è corrett|e' corrett|e corrett)",
    r"\b(sbagliat|errat|rott[oaie]|manca|mancano|non hai|hai dimenticato|correggi|sistema |aggiusta)",
    r"\b(invece|deve essere|dovrebbe|non deve|non doveva|ancora (non|errore|rotto))",
    r"\b(errore|eccezione|crash|fallisce|fallito|regressione|bug)\b",
    r"\b(doesn'?t|does not|didn'?t|did not|isn'?t|is not|won'?t|can'?t) (work|compile|run|load|build|pass)",
    r"\b(wrong|broken|incorrect|missing|still (fails|broken|wrong|not)|you forgot|fix (it|this|that))",
    r"\b(should be|instead|must be|needs to be|not what i)",
    r"\b(error|exception|crash(es|ed)?|fails?|failing|failed|regression|bug)\b",
]

_ACCEPTED = [
    r"^\s*(ok|okay|perfetto|perfect|great|ottimo|grazie|thanks|thank you|lgtm|bene|benissimo|"
    r"funziona|works|it works|tutto ok|va bene|fatto|done|good|nice|super|top)\b",
    r"\b(funziona( tutto| bene| perfettamente)?|tutto ok|it works|works (fine|great|perfectly)|looks good|"
    r"lgtm|perfetto|perfect|approvato|approved|merged|mergiato|in produzione|deployed fine)\b",
]

_NEW_REQUEST = [
    r"^\s*(ora|adesso|poi|inoltre|aggiungi|aggiungiamo|facciamo|crea|implementa|now|next|then|also|add|"
    r"let'?s|create|implement|can you|puoi|potresti)\b",
    r"\b(aggiungi|aggiungere|anche|un'?altra|nuov[oa]|add|another|new feature|next step|passiamo)\b",
]


def _any(patterns: list[str], text: str) -> bool:
    return any(re.search(p, text, flags=re.IGNORECASE) for p in patterns)


def classify_reply(text: str) -> str:
    t = (text or "").strip().lower()
    if not t:
        return "unclear"
    accepted = _any(_ACCEPTED, t)
    correction = _any(_CORRECTION, t)
    new_request = _any(_NEW_REQUEST, t)
    # "ok funziona, ora aggiungi X": accepted, then a new request.
    if accepted and not correction:
        return "accepted"
    if correction and accepted:
        # "funziona ma il formato data è sbagliato" -> still a correction.
        return "correction"
    if correction:
        return "correction"
    if new_request:
        return "new_request"
    return "unclear"


LABEL_TO_OUTCOME = {
    "accepted": ("won", 1),
    "correction": ("lost", 0),
    "new_request": ("void", None),
    "unclear": ("void", None),
}
