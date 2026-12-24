from __future__ import annotations

import datetime as dt
import time

import pytest

import search_query as sq

PLACES = [
    ("Willems, Nord-Pas-de-Calais", 3474),
    ("Bray-Dunes, Nord-Pas-de-Calais", 283),
    ("Lille, Nord-Pas-de-Calais", 389),
    ("Saint-Malo, Brittany", 12),
    ("Saint-Malo, Somewhere", 3),
    ("Eu, Normandy", 40),
]
INDEX = sq.build_city_index(PLACES)


def test_normalize_strips_accents_case_and_punctuation():
    assert sq.normalize("  Gâteau d'Anniversaire—Bray-Dunes ") == "gateau d anniversaire bray dunes"


def test_city_and_rest_with_french_preposition():
    p = sq.parse("maison à Willems", INDEX)
    assert (p.text, p.city, p.places) == ("maison", "Willems", ["Willems, Nord-Pas-de-Calais"])


def test_city_anywhere_and_case_insensitive():
    p = sq.parse("WILLEMS jardin en été", INDEX)
    assert (p.text, p.city) == ("jardin en été", "Willems")


def test_place_only_query():
    p = sq.parse("lille", INDEX)
    assert (p.text, p.city) == ("", "Lille")


def test_hyphenated_city_matches_spaced_or_hyphenated():
    assert sq.parse("plage bray dunes", INDEX).city == "Bray-Dunes"
    assert sq.parse("plage Bray-Dunes", INDEX).text == "plage"


def test_same_city_in_two_regions_keeps_every_place():
    p = sq.parse("saint malo", INDEX)
    assert p.city == "Saint-Malo"
    assert sorted(p.places) == ["Saint-Malo, Brittany", "Saint-Malo, Somewhere"]


def test_short_single_word_cities_are_ignored():
    p = sq.parse("eu chien", INDEX)
    assert (p.text, p.city) == ("eu chien", None)


def test_no_city_leaves_query_untouched():
    p = sq.parse("  chien sur la plage ", INDEX)
    assert (p.text, p.city, p.places) == ("chien sur la plage", None, [])


def test_longest_match_wins():
    index = sq.build_city_index([("Malo, X", 900), ("Saint-Malo, Y", 1)])
    assert sq.parse("saint malo", index).city == "Saint-Malo"


TODAY = dt.date(2026, 12, 24)
PEOPLE = sq.build_people_index([
    (1, "Anna Rossi"), (2, "Léo"), (3, "Marie Dupont"), (4, "Marie Martin"), (5, "Pierre"),
    (6, "Lille Dubois"), (7, "Léo"), (8, "Al"),
])


def _dates(query):
    p = sq.parse(query, INDEX, today=TODAY)
    return p.text, (str(p.dates.start), str(p.dates.end)) if p.dates else None


@pytest.mark.parametrize("query, text, expected", [
    ("plage 2019", "plage", ("2019-01-01", "2019-12-31")),
    ("plage en 2019", "plage", ("2019-01-01", "2019-12-31")),
    ("beach in 2019", "beach", ("2019-01-01", "2019-12-31")),
    ("chien 2018-2020", "chien", ("2018-01-01", "2020-12-31")),
    ("chien entre 2018 et 2020", "chien", ("2018-01-01", "2020-12-31")),
    ("chien de 2018 à 2020", "chien", ("2018-01-01", "2020-12-31")),
    ("dog between 2018 and 2020", "dog", ("2018-01-01", "2020-12-31")),
    ("août 2021", "", ("2021-08-01", "2021-08-31")),
    ("gâteau en décembre 2020", "gâteau", ("2020-12-01", "2020-12-31")),
    ("snow February 2024", "snow", ("2024-02-01", "2024-02-29")),
    ("jardin été 2022", "jardin", ("2022-06-01", "2022-08-31")),
    ("ski hiver 2021", "ski", ("2021-12-01", "2022-02-28")),
    ("sapin Noël 2023", "sapin", ("2023-12-23", "2023-12-26")),
    ("feu d'artifice 14 juillet 2019", "feu d'artifice", ("2019-07-14", "2019-07-14")),
    ("fireworks July 4th, 2019", "fireworks", ("2019-07-04", "2019-07-04")),
    ("14/07/2019", "", ("2019-07-14", "2019-07-14")),
    ("2019-07-14", "", ("2019-07-14", "2019-07-14")),
    ("plage l'été dernier", "plage", ("2026-06-01", "2026-08-31")),
    ("beach last summer", "beach", ("2026-06-01", "2026-08-31")),
    ("neige l'année dernière", "neige", ("2025-01-01", "2025-12-31")),
    ("neige l'an dernier", "neige", ("2025-01-01", "2025-12-31")),
    ("chat il y a 3 ans", "chat", ("2023-01-01", "2023-12-31")),
    ("cat 2 months ago", "cat", ("2026-10-01", "2026-10-31")),
    ("repas la semaine dernière", "repas", ("2026-12-14", "2026-12-20")),
    ("ce mois-ci", "", ("2026-12-01", "2026-12-31")),
    ("hier", "", ("2026-12-23", "2026-12-23")),
    ("photos today", "photos", ("2026-12-24", "2026-12-24")),
])
def test_dates_french_and_english(query, text, expected):
    assert _dates(query) == (text, expected)


@pytest.mark.parametrize("query", [
    "jardin en été", "feuilles d'automne", "sapin de noël", "march in the snow", "anniversaire 40 ans",
    "peugeot 208", "planète 2199", "marché de noel", "maison 1850",
])
def test_words_and_numbers_that_are_not_dates(query):
    assert _dates(query) == (query, None)


def test_date_label_keeps_the_words_typed_and_timestamps_follow_the_browser_zone():
    d = sq.parse("plage Été 2022", INDEX, today=TODAY).dates
    assert d.label == "Été 2022"
    start, end = sq.DateRange("x", dt.date(1970, 1, 2), dt.date(1970, 1, 2)).timestamps(-120)
    assert (start, end) == (86_400 - 7_200, 2 * 86_400 - 1 - 7_200)


@pytest.mark.parametrize("query, text, ids", [
    ("anna plage", "plage", [[1]]),
    ("Anna Rossi à la plage", "à la plage", [[1]]),
    ("anniversaire d'Anna", "anniversaire", [[1]]),
    ("Anna's birthday", "birthday", [[1]]),
    ("photos de Léo", "photos", [[2, 7]]),
    ("Anna et leo", "", [[1], [2, 7]]),
    ("vélo avec Anna et Léo", "vélo", [[1], [2, 7]]),
    ("marie", "marie", []),
    ("marie martin ski", "ski", [[4]]),
    ("maison en pierre", "maison en pierre", []),
    ("Pierre au ski", "au ski", [[5]]),
    ("al", "al", []),
])
def test_people(query, text, ids):
    p = sq.parse(query, INDEX, PEOPLE)
    assert (p.text, [i for _, i in p.people]) == (text, ids)


def test_name_shared_with_a_city_is_a_place_after_a_locative():
    assert sq.parse("chien à Lille", INDEX, PEOPLE).city == "Lille"
    assert sq.parse("chien avec Lille", INDEX, PEOPLE).people == [("Lille Dubois", [6])]


def test_people_city_and_dates_together():
    p = sq.parse("Anna gâteau à Willems en août 2021", INDEX, PEOPLE, TODAY)
    assert (p.text, p.city, p.people, p.dates.label) == ("gâteau", "Willems", [("Anna Rossi", [1])], "en août 2021")


def test_filler_words_do_not_slow_the_date_parser():
    start = time.perf_counter()
    sq.parse("en " * 4000, INDEX, today=dt.date(2026, 12, 24))
    assert time.perf_counter() - start < 1


def test_written_words():
    assert sq.written_words("Café de l'Été") == ["cafe", "de", "ete"]
    assert sq.written_words("IGN") == ["ign"]
    assert sq.written_words("les photos") == []
    assert sq.written_words("de la") == []
    assert sq.written_words("") == []


def test_aliases_name_people_and_settle_ambiguous_first_names():
    index = sq.build_people_index([(1, "Jeanne Rossi"), (2, "Marie Martin"), (3, "Marie Durand"), (4, "Lucie Roy")],
                                  {1: ["Mamie", "Tante Jo"], 3: ["Marie"], 4: ["mamie", "les"]})
    def found(q):
        p = sq.parse(q, {}, index)
        return p.text, p.people
    assert found("tante jo au ski") == ("au ski", [("Jeanne Rossi", [1])])
    assert found("marie plage") == ("plage", [("Marie Durand", [3])])
    assert found("photos de mamie") == ("photos", [("mamie", [1, 4])])
    assert found("les chiens") == ("les chiens", [])


@pytest.mark.parametrize("alias, ok", [
    ("Mamie", True), ("Tante Jo", True), ("JB", False), ("les", False), ("2019", False), ("été", False),
    ("de la", False), ("a b c d e", False), ("", False), ("!!", False),
])
def test_usable_alias(alias, ok):
    assert sq.usable_alias(alias) is ok
