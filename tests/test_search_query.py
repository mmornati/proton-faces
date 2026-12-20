from __future__ import annotations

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
