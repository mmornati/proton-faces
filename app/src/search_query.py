"""Read a free-text search query for the place, people and dates it may contain.

CLIP knows what a house looks like, not which house is yours: "maison à
Willems" ranks every house in the library and ignores "Willems". When a query
names a city the library has photos from, the search restricts itself to that
city and ranks the photos there by the rest of the query, so "maison willems"
means "houses, among the photos taken in Willems", and "Willems" alone means
"the photos taken in Willems".

Matching is on whole words, accent- and case-insensitive, and hyphens count as
spaces ("bray dunes" finds "Bray-Dunes"). Only the city (the first segment of
the reverse-geocoded place, before the comma) is matched.

People and dates work the same way, in French and English: "anna plage été 2022"
means "beach, among the photos of Anna taken in summer 2022". A month or a season
counts as a date only with a year or "last"/"dernier", so "jardin en été" still
goes to the model, which knows what summer looks like.
"""
from __future__ import annotations

import datetime as dt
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
_MIN_WRITTEN_WORD = 3
# Words that say nothing about a photo when a search is made of them alone.
_COMMON_WORDS = frozenset({
    "les", "des", "une", "aux", "sur", "par", "pour", "avec", "dans", "sans", "chez", "est", "sont", "qui", "que",
    "mon", "mes", "ton", "tes", "son", "ses", "nos", "vos", "leur", "photo", "photos", "image", "images",
    "the", "and", "for", "with", "without", "from", "near", "our", "your", "his", "her", "their",
})


def normalize(text: str) -> str:
    """Lowercase, accents removed, anything but letters and digits as one space."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).lower()
    return " ".join(re.findall(r"[a-z0-9]+", plain))


def text_words(text: str) -> list[str]:
    """Words of a text in any alphabet, lowercase and without accents."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return re.findall(r"[^\W_]+", "".join(c for c in decomposed if not unicodedata.combining(c)).lower())


def written_words(text: str) -> list[str]:
    """Words to look for in the text written on photos; none if they are all too short or too common."""
    words = [w for w in dict.fromkeys(text_words(text)) if len(w) > 1]
    if not any(len(w) >= _MIN_WRITTEN_WORD and w not in _COMMON_WORDS for w in words):
        return []
    return words


def city_of(place: str) -> str:
    return (place or "").split(",", 1)[0].strip()


@dataclass
class DateRange:
    label: str       # the words of the query it was read from
    start: dt.date
    end: dt.date     # inclusive

    def timestamps(self, tz_offset_minutes: int = 0) -> tuple[int, int]:
        """First and last second of the range; offset as JS getTimezoneOffset (UTC - local)."""
        shift = tz_offset_minutes * 60
        midnight = dt.time(tzinfo=dt.timezone.utc)
        first = int(dt.datetime.combine(self.start, midnight).timestamp())
        last = int(dt.datetime.combine(self.end, midnight).timestamp()) + 86_399
        return first + shift, last + shift


@dataclass
class ParsedQuery:
    text: str                                       # what is left for CLIP ("" = place only)
    city: str | None = None                         # the city as stored, e.g. "Willems"
    places: list[str] = field(default_factory=list)  # every stored place with that city
    people: list[tuple[str, list[int]]] = field(default_factory=list)  # (name, person ids)
    dates: DateRange | None = None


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


# First names that are also everyday words: read as a person only when capitalized.
_COMMON_WORD_NAMES = frozenset({
    "ambre", "april", "august", "blanche", "capucine", "clementine", "daisy", "faith", "grace", "hope",
    "iris", "jade", "joy", "june", "lily", "marguerite", "marine", "mark", "max", "may", "melody", "olive",
    "pierre", "prune", "rose", "ruby", "summer", "violette", "will",
})
_MIN_NAME = 3
_MAX_PEOPLE = 5
_JOINERS = _PREPOSITIONS | {"avec", "et", "and", "with", "le", "la", "les", "l", "the", "s"}
_LOCATIVES = frozenset({"a", "in", "at", "near", "pres", "vers"})


def usable_alias(alias: str) -> bool:
    """Whether search can read this alias without hijacking ordinary queries ("les", "2019", "été")."""
    words = normalize(alias).split()
    fillers = _JOINERS | _MONTHS.keys() | _SEASONS.keys() | _CHRISTMAS
    return (0 < len(words) <= _MAX_WORDS and len("".join(words)) >= _MIN_NAME
            and not all(w in fillers or w.isdigit() for w in words))


def build_people_index(people: list[tuple[int, str]], aliases: dict[int, list[str]] | None = None,
                       ) -> dict[tuple[str, ...], tuple[str, list[int]]]:
    """Map names to (display name, person ids): full names, aliases, and first names borne by one person only."""
    index: dict[tuple[str, ...], tuple[str, list[int]]] = {}
    firsts: dict[str, set[tuple[str, ...]]] = {}
    for pid, name in people:
        words = tuple(normalize(name).split())
        if not words or len(words) > _MAX_WORDS or len(words[0]) < _MIN_NAME:
            continue
        index.setdefault(words, (name.strip(), []))[1].append(pid)
        firsts.setdefault(words[0], set()).add(words)
    for pid, name in people:
        for alias in (aliases or {}).get(pid, []):
            words = tuple(normalize(alias).split())
            if not usable_alias(alias):
                continue
            if words in index:
                shown, ids = index[words]
                if pid not in ids:
                    index[words] = (shown if normalize(shown).split() == list(words) else alias, [*ids, pid])
            else:
                index[words] = (name.strip(), [pid])
    for first, full in firsts.items():
        if len(full) == 1:
            index.setdefault((first,), index[next(iter(full))])
    return index


_MONTHS = {name: number for number, names in enumerate((
    "janvier january janv jan", "fevrier february fevr fev feb", "mars march mar", "avril april avr apr",
    "mai may", "juin june jun", "juillet july juil jul", "aout august aug", "septembre september sept sep",
    "octobre october oct", "novembre november nov", "decembre december dec"), 1) for name in names.split()}
# First month of each season; winter runs into the following year.
_SEASONS = {"printemps": 3, "spring": 3, "ete": 6, "summer": 6, "automne": 9, "autumn": 9, "fall": 9,
            "hiver": 12, "winter": 12}
_CHRISTMAS = {"noel", "christmas", "xmas"}
_YEAR = r"(?P<{}>(?:19|20)\d\d)"
_PERIOD = "(?P<period>" + "|".join(sorted([*_MONTHS, *_SEASONS, *_CHRISTMAS], key=len, reverse=True)) + ")"
_MONTH = "(?P<month>" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + ")"
_LEAD = r"\b(?:(?:en|in|du|de|d|le|l|on|the|a|au|from|of|cet|cette) ){0,3}?"
_Y, _Y2 = _YEAR.format("y"), _YEAR.format("y2")
_DAY = r"(?P<d>[0-3]?\d)(?:er|st|nd|rd|th)?"
_UNITS = {"jour": "day", "day": "day", "semaine": "week", "week": "week", "mois": "month", "month": "month",
          "an": "year", "annee": "year", "year": "year"}
_UNIT = r"(?P<unit>jour|day|semaine|week|mois|month|annee|an|year)s?"
_DATE_PATTERNS = [re.compile(p + r"\b") for p in (
    _LEAD + r"(?P<y>(?:19|20)\d\d) (?P<m>[01]\d) (?P<d>[0-3]\d)",
    _LEAD + r"(?P<d>[0-3]?\d) (?P<m>[01]?\d) " + _Y,
    _LEAD + _DAY + " (?:of )?" + _MONTH + " " + _Y,
    _LEAD + _MONTH + " " + _DAY + " " + _Y,
    r"\b(?:(?:entre|between|de|from) )?" + _Y + "(?: (?:a|et|and|to|au))? " + _Y2,
    _LEAD + _PERIOD + " (?:(?:de|of) )?" + _Y,
    _LEAD + _PERIOD + " (?P<last>dernier|derniere)",
    _LEAD + "(?P<last>last) " + _PERIOD,
    r"\bil y a (?P<n>\d{1,2}) " + _UNIT,
    r"\b(?P<n>\d{1,2}) " + _UNIT + " ago",
    r"\b(?:(?:la|le|l) )?" + _UNIT + " (?P<last>dernier|derniere|passe|passee)",
    r"\b(?P<last>last) " + _UNIT,
    r"\b(?P<this>cette|ce|this) " + _UNIT + "(?: ci)?",
    r"\b(?P<today>aujourd hui|today)", r"\b(?P<yesterday>hier|yesterday)",
    _LEAD + _Y,
)]


def _month_range(year: int, month: int, count: int = 1) -> tuple[dt.date, dt.date]:
    after = year * 12 + month - 1 + count
    return dt.date(year, month, 1), dt.date(after // 12, after % 12 + 1, 1) - dt.timedelta(days=1)


def _period_range(name: str, year: int) -> tuple[dt.date, dt.date]:
    if name in _CHRISTMAS:
        return dt.date(year, 12, 23), dt.date(year, 12, 26)
    if name in _SEASONS:
        return _month_range(year, _SEASONS[name], 3)
    return _month_range(year, _MONTHS[name])


def _unit_range(unit: str, back: int, today: dt.date) -> tuple[dt.date, dt.date]:
    """The calendar day, week, month or year ``back`` units before today's."""
    if unit == "day":
        day = today - dt.timedelta(days=back)
        return day, day
    if unit == "week":
        monday = today - dt.timedelta(days=today.weekday() + 7 * back)
        return monday, monday + dt.timedelta(days=6)
    if unit == "month":
        months = today.year * 12 + today.month - 1 - back
        return _month_range(months // 12, months % 12 + 1)
    return dt.date(today.year - back, 1, 1), dt.date(today.year - back, 12, 31)


def _match_range(g: dict, today: dt.date) -> tuple[dt.date, dt.date] | None:
    if g.get("today") or g.get("yesterday"):
        return _unit_range("day", 1 if g.get("yesterday") else 0, today)
    if g.get("unit"):
        back = int(g["n"]) if g.get("n") else (1 if g.get("last") else 0)
        return _unit_range(_UNITS[g["unit"]], back, today)
    if g.get("period"):
        if g.get("y"):
            return _period_range(g["period"], int(g["y"]))
        past = [r for r in (_period_range(g["period"], today.year - n) for n in (0, 1, 2)) if r[1] < today]
        return past[0]
    if g.get("y2"):
        first, last = sorted((int(g["y"]), int(g["y2"])))
        return dt.date(first, 1, 1), dt.date(last, 12, 31)
    if g.get("d"):
        day = dt.date(int(g["y"]), _MONTHS.get(g.get("month") or "") or int(g["m"]), int(g["d"]))
        return day, day
    return dt.date(int(g["y"]), 1, 1), dt.date(int(g["y"]), 12, 31)


def _take_dates(raw: list[str], today: dt.date) -> tuple[list[str], DateRange | None]:
    joined, owner = "", []
    for i, word in enumerate(raw):
        plain = normalize(word)
        if plain:
            piece = (" " if joined else "") + plain
            joined += piece
            owner += [i] * len(piece)
    for pattern in _DATE_PATTERNS:
        for m in pattern.finditer(joined):
            try:
                found = _match_range(m.groupdict(), today)
            except (ValueError, OverflowError):
                continue
            if found is None or found[0] > today or found[0].year < 1900:
                continue
            taken = {owner[k] for k in range(m.start(), m.end()) if joined[k] != " "}
            label = " ".join(raw[i] for i in sorted(taken))
            return [w for i, w in enumerate(raw) if i not in taken], DateRange(label, *found)
    return raw, None


def _take_people(raw: list[str], index: dict, cities: dict) -> tuple[list[str], list[tuple[str, list[int]]]]:
    found: list[tuple[str, list[int]]] = []
    raw = list(raw)
    size = _MAX_WORDS
    while size and index:
        start = 0
        while start + size <= len(raw) and len(found) < _MAX_PEOPLE:
            words = " ".join(normalize(w) for w in raw[start:start + size]).split()
            lead = words[0] if words and words[0] == "d" else ""
            words = words[1:] if lead else words
            if len(words) > 1 and words[-1] == "s":
                words = words[:-1]
            key = tuple(words)
            before = lead or (normalize(raw[start - 1]) if start else "")
            entry = index.get(key)
            ordinary = len(key) == 1 and key[0] in _COMMON_WORD_NAMES and not raw[start][:1].isupper()
            if entry is None or ordinary or (key in cities and before in _LOCATIVES):
                start += 1
                continue
            if entry not in found:
                found.append(entry)
            del raw[start:start + size]
            if start and not lead and before in _JOINERS:
                start -= 1
                del raw[start]
        size -= 1
    return raw, found


def parse(query: str, index: dict[tuple[str, ...], tuple[str, list[str], int]],
          people: dict[tuple[str, ...], tuple[str, list[int]]] | None = None,
          today: dt.date | None = None) -> ParsedQuery:
    """Split ``query`` into the dates (when ``today`` is given), people and city it names, and the rest."""
    raw = (query or "").split()
    dates = None
    if today:
        raw, dates = _take_dates(raw, today)
    raw, found = _take_people(raw, people or {}, index)
    out = _take_city(raw, index)
    out.dates, out.people = dates, found
    if (dates or found) and all(w in _JOINERS for w in normalize(out.text).split()):
        out.text = ""
    return out


def _take_city(raw: list[str], index: dict[tuple[str, ...], tuple[str, list[str], int]]) -> ParsedQuery:
    """The city named (longest match, then most photos) and the rest."""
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
        return ParsedQuery(text=" ".join(raw))
    n, _, start, (city, places, _) = best
    before = raw[:start]
    if before and normalize(before[-1]) in _PREPOSITIONS:
        before = before[:-1]
    rest = " ".join(before + raw[start + n:]).strip()
    return ParsedQuery(text=rest, city=city, places=list(places))
