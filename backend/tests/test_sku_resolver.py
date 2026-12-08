"""Part 3: SKU resolver."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app.domain.errors import AliasRegistryError
from app.domain.sku_resolver import AliasRegistry, ResolutionStatus, SkuQuery, SkuResolver

RESOLVED, AMBIGUOUS = ResolutionStatus.RESOLVED, ResolutionStatus.AMBIGUOUS
NOT_FOUND, INVALID = ResolutionStatus.NOT_FOUND, ResolutionStatus.INVALID_SKU_ID


def _check_invariants(result):
    assert result.clarification_required == (result.status is not RESOLVED)
    if result.status is not RESOLVED:
        assert result.matched_sku_id is None
    assert list(result.candidate_sku_ids) == sorted(result.candidate_sku_ids)


# -- explicit SKU IDs ---------------------------------------------------------


@pytest.mark.parametrize("sku_id", ["P006", "p006", " P006 "])
def test_exact_sku_id_resolves(resolver, sku_id):
    result = resolver.resolve(SkuQuery(sku_id=sku_id))
    assert (result.status, result.matched_sku_id, result.candidate_sku_ids) == (RESOLVED, "P006", ("P006",))
    assert result.candidates[0].display_name == "Saffola Gold 1 litre"
    _check_invariants(result)


@pytest.mark.parametrize("sku_id", ["P999", "P021", "P6", "P0006", "Parachute", "R039"])
def test_invalid_sku_id_is_rejected(resolver, sku_id):
    result = resolver.resolve(SkuQuery(sku_id=sku_id))
    assert result.status is INVALID
    assert result.candidates == () and result.suggestions == () and result.clarification_required
    _check_invariants(result)


def test_sku_id_must_agree_with_the_other_details(resolver):
    assert resolver.resolve(SkuQuery(sku_id="P006", brand="Saffola", pack_size="1 litre")).matched_sku_id == "P006"
    assert resolver.resolve(SkuQuery(sku_id="P006", product="Saffola Gold")).matched_sku_id == "P006"
    for query in (SkuQuery(sku_id="P006", brand="Parachute"),
                  SkuQuery(sku_id="P006", pack_size="5 litre"),
                  SkuQuery(sku_id="P006", product="Parachute Coconut Oil")):
        result = resolver.resolve(query)
        assert result.status is NOT_FOUND, query
        _check_invariants(result)


# -- product name + pack --------------------------------------------------------


@pytest.mark.parametrize(
    "query, expected",
    [
        (SkuQuery(product="Parachute Coconut Oil 500 ml"), "P001"),
        (SkuQuery(product="parachute coconut oil 200ML"), "P002"),
        (SkuQuery(product="Parachute 500 ml"), "P001"),
        (SkuQuery(product="Saffola Gold 1 litre"), "P006"),
        (SkuQuery(product="Saffola Gold 1L"), "P006"),
        (SkuQuery(product="Saffola Gold", pack_size="5 L"), "P007"),
        (SkuQuery(product="Saffola Gold", pack_size="5000 ml"), "P007"),
        (SkuQuery(product="Saffola Oats 1 kg"), "P010"),
        (SkuQuery(product="Saffola Oats 1000 g"), "P010"),
        (SkuQuery(product="Nihar 500ml"), "P018"),
        (SkuQuery(brand="Livon", pack_size="50 ml"), "P013"),
        (SkuQuery(product="coconut oil 500 ml", brand="Nihar"), "P018"),
        (SkuQuery(product="coconut oil 500 ml", brand="Parachute"), "P001"),
        (SkuQuery(product="masala oats"), "P011"),
        (SkuQuery(product="peanut butter"), "P020"),
        (SkuQuery(product="Set Wet deo"), "P015"),
        (SkuQuery(product="setwet hair gel"), "P014"),
        (SkuQuery(product="nariyal tel", brand="Nihar", pack_size="200 ml"), "P017"),
    ],
)
def test_exact_product_and_pack_resolve(resolver, query, expected):
    result = resolver.resolve(query)
    assert (result.status, result.matched_sku_id) == (RESOLVED, expected), result.reason
    _check_invariants(result)


# -- required ambiguities -------------------------------------------------------


@pytest.mark.parametrize(
    "query, candidates, clarify",
    [
        ("Parachute 200 ml", ("P002", "P004", "P005"), "product"),
        ("coconut oil 500 ml", ("P001", "P018"), "product"),
        ("Saffola Gold", ("P006", "P007"), "pack_size"),
        ("oats", ("P009", "P010", "P011"), "product"),
        ("Livon Serum", ("P012", "P013"), "pack_size"),
        ("Saffola", ("P006", "P007", "P008", "P009", "P010", "P011", "P019", "P020"), "product"),
    ],
)
def test_required_ambiguities_return_every_candidate(resolver, query, candidates, clarify):
    result = resolver.resolve(query)
    assert result.status is AMBIGUOUS, result.reason
    assert result.candidate_sku_ids == candidates
    assert result.clarify == clarify and result.clarification_required
    assert result.matched_sku_id is None
    _check_invariants(result)


def test_saffola_alone_spans_several_product_families(resolver):
    result = resolver.resolve("Saffola")
    families = {c.product_name for c in result.candidates}
    assert families == {"Saffola Gold", "Saffola Active", "Saffola Oats", "Saffola Masala Oats",
                        "Saffola Honey", "Saffola Peanut Butter"}
    assert "6 products" in result.reason


def test_no_arbitrary_first_match_anywhere_in_the_catalogue(resolver, catalogue):
    """A product name alone resolves only if that product has one pack; name + pack always resolves exactly."""
    for product in catalogue.products:
        packs = catalogue.packs_of(product.product_name)
        by_name = resolver.resolve(product.product_name)
        if len(packs) == 1:
            assert by_name.matched_sku_id == product.sku_id
        else:
            assert by_name.status is AMBIGUOUS and set(by_name.candidate_sku_ids) == {p.sku_id for p in packs}
        exact = resolver.resolve(f"{product.product_name} {product.pack_size}")
        assert exact.matched_sku_id == product.sku_id, exact.reason
    for brand in {p.brand for p in catalogue.products}:
        assert resolver.resolve(SkuQuery(brand=brand)).status is AMBIGUOUS


# -- aliases and spelling -------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("Parachute Advanced Jasmine", "P004"),
        ("Parachute Advansed Jasmine", "P004"),
        ("parachute advanced jasmine 200 ml", "P004"),
        ("Advanced Aloe Vera", "P005"),
        ("advanced aloevera 200ml", "P005"),
    ],
)
def test_advanced_is_an_alias_of_the_catalogue_spelling_advansed(resolver, text, expected):
    result = resolver.resolve(text)
    assert (result.status, result.matched_sku_id) == (RESOLVED, expected), result.reason


def test_advanced_without_variant_is_ambiguous(resolver):
    result = resolver.resolve("Parachute Advanced")
    assert (result.status, result.candidate_sku_ids) == (AMBIGUOUS, ("P004", "P005"))


def test_fuzzy_spelling_only_suggests_and_never_resolves(resolver):
    result = resolver.resolve("Parashute 500 ml")
    assert result.status is NOT_FOUND and result.matched_sku_id is None
    assert result.suggested_sku_ids == ("P001",)
    assert "parachute" in result.reason and "confirmed by the retailer" in result.reason
    _check_invariants(result)


# -- not found ------------------------------------------------------------------


@pytest.mark.parametrize("text", ["Colgate toothpaste", "Dabur Honey", "Parachute Gold", "Livon 1 litre"])
def test_unknown_product_is_not_found(resolver, text):
    result = resolver.resolve(text)
    assert result.status is NOT_FOUND and result.candidates == ()
    _check_invariants(result)


def test_unknown_brand_is_not_found(resolver):
    result = resolver.resolve(SkuQuery(brand="Dabur"))
    assert result.status is NOT_FOUND and "Dabur" in result.reason


def test_pack_size_not_in_family_suggests_the_real_packs(resolver):
    result = resolver.resolve("Saffola Gold 10 litre")
    assert result.status is NOT_FOUND
    assert result.suggested_sku_ids == ("P006", "P007")
    assert "quantity normaliser" in result.reason


def test_exact_name_beats_partial_words(resolver):
    """'Saffola Oats' is a catalogue product; Masala Oats is only a suggestion for 40 g."""
    assert resolver.resolve("Saffola Oats").candidate_sku_ids == ("P009", "P010")
    result = resolver.resolve("Saffola Oats 40 g")
    assert result.status is NOT_FOUND and result.suggested_sku_ids == ("P011",)


def test_conflicting_pack_sizes_are_not_guessed(resolver):
    result = resolver.resolve(SkuQuery(product="Saffola Gold 1 litre", pack_size="5 litre"))
    assert result.status is NOT_FOUND and "conflicting pack sizes" in result.reason


def test_relative_size_words_never_pick_a_pack(resolver):
    result = resolver.resolve("Parachute small bottle")
    assert result.status is AMBIGUOUS
    assert result.candidate_sku_ids == ("P001", "P002", "P003", "P004", "P005", "P016")
    assert "small" in result.reason


def test_number_without_unit_is_not_assumed(resolver):
    result = resolver.resolve("Parachute 500")
    assert result.status is NOT_FOUND and result.matched_sku_id is None
    assert result.suggested_sku_ids == ("P001",) and "has no unit" in result.reason


def test_query_needs_at_least_one_field():
    with pytest.raises(ValidationError):
        SkuQuery()
    with pytest.raises(ValidationError):
        SkuQuery(product="   ")


# -- alias registry -------------------------------------------------------------


def test_default_alias_registry_is_valid_against_the_catalogue(catalogue):
    registry = AliasRegistry.load_default()
    registry.check_against(catalogue)
    assert registry.token_aliases["advanced"] == "advansed"


def test_alias_registry_rejects_unknown_skus(catalogue):
    bad = AliasRegistry(version=1, product_aliases=[{"phrase": "mystery oil", "sku_ids": ["P099"]}])
    with pytest.raises(AliasRegistryError, match="P099"):
        SkuResolver(catalogue, bad)


def test_alias_registry_rejects_malformed_aliases():
    with pytest.raises(ValidationError):
        AliasRegistry(version=1, token_aliases={"Advanced!": "advansed"})


def test_results_are_deterministic(resolver):
    queries = ["Saffola", "Parachute 200 ml", "Parashute 500 ml", "Saffola Gold 1 litre"]
    assert [resolver.resolve(q) for q in queries] == [resolver.resolve(q) for q in queries]
