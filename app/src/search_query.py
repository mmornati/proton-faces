"""Read a free-text search query for the place name it may contain.

CLIP knows what a house looks like, not which house is yours: "maison à
Willems" ranks every house in the library and ignores "Willems". When a query
names a city the library has photos from, the search restricts itself to that
city and ranks the photos there by the rest of the query, so "maison willems"
means "houses, among the photos taken in Willems", and "Willems" alone means
"the photos taken in Willems".

Matching is on whole words, accent- and case-insensitive, and hyphens count as
spaces ("bray dunes" finds "Bray-Dunes"). Only the city (the first segment of
the reverse-geocoded place, before the comma) is matched.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

# Words dropped right before a matched city: "maison à Willems" -> "maison".
_PREPOSITIONS = frozenset({
    "a", "au", "aux", "en", "de", "du", "des", "d", "pres", "vers", "sur",
    "in", "at", "near", "from", "of",
})
# A single-word city must be at least this long, so short words that are also
# town names ("Eu", "Y", "By") never turn a query into a place filter.
_MIN_SINGLE_WORD = 4
_MAX_WORDS = 4


def normalize(text: str) -> str:
    """Lowercase, accents removed, anything but letters and digits as one space."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def city_of(place: str) -> str:
    return (place or "").split(",", 1)[0].strip()


@dataclass
class ParsedQuery:
    text: str                                       # what is left for CLIP ("" = place only)
    city: str | None = None                         # the city as stored, e.g. "Willems"
    places: list[str] = field(default_factory=list)  # every stored place with that city


def build_city_index(places: list[tuple[str, int]]) -> dict[tuple[str, ...], tuple[str, list[str], int]]:
    """Map a city's normalized words to (city, its full place strings, photo count)."""
    index: dict[tuple[str, ...], tuple[str, list[str], int]] = {}
    for place, count in places:
        city = city_of(place)
        words = tuple(normalize(city).split())
        if not words or len(words) > _MAX_WORDS:
            continue
        if len(words) == 1 and len(words[0]) < _MIN_SINGLE_WORD:
            continue
        if words in index:
            name, full, n = index[words]
            index[words] = (name, full + [place], n + int(count or 0))
        else:
            index[words] = (city, [place], int(count or 0))
    return index


def parse(query: str, index: dict[tuple[str, ...], tuple[str, list[str], int]]) -> ParsedQuery:
    """Split ``query`` into a city it names (longest match, then most photos) and the rest."""
    raw = (query or "").split()
    words = [normalize(w) for w in raw]
    best = None  # (n_words, count, start, entry)
    for n in range(min(_MAX_WORDS, len(words)), 0, -1):
        for start in range(0, len(words) - n + 1):
            # A raw word may normalize to several ("Bray-Dunes" -> "bray dunes").
            key = tuple(" ".join(words[start:start + n]).split())
            entry = index.get(key)
            if entry and (best is None or (n, entry[2]) > (best[0], best[1])):
                best = (n, entry[2], start, entry)
        if best:
            break
    if best is None:
        return ParsedQuery(text=(query or "").strip())
    n, _, start, (city, places, _) = best
    before = raw[:start]
    if before and normalize(before[-1]) in _PREPOSITIONS:
        before = before[:-1]
    rest = " ".join(before + raw[start + n:]).strip()
    return ParsedQuery(text=rest, city=city, places=list(places))
