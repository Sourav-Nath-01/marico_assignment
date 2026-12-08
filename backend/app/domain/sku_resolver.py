"""Resolve a product request to exactly one catalogue SKU, or explain why not.

A request may give any combination of: an explicit SKU ID, product text (a
product name, alias or description, optionally with a pack size such as
"Parachute 200 ml"), a brand and a pack size. Rules:

1. ``RESOLVED`` only when exactly one SKU matches *all* supplied information.
2. ``AMBIGUOUS`` when several SKUs match; every candidate is returned and none
   is chosen (never "the first match").
3. ``NOT_FOUND`` when nothing matches. Close spellings and near misses may be
   returned as ``suggestions``, which always need retailer confirmation and are
   never a match.
4. ``INVALID_SKU_ID`` when an explicit SKU ID is not in the catalogue.

Matching is deterministic and exact at the word level:

* text is lower-cased and split into words; curated token aliases
  (``sku_aliases.json``) fix known spellings, e.g. "Advanced" -> catalogue
  spelling "Advansed";
* "<number> <unit>" in the text is a pack size (500 ml, 1L, 1 kg ...);
* filler words ("bottle", "wala") are ignored, and relative sizes ("small",
  "bada") are ignored *and* never used to pick a pack;
* if the remaining words exactly equal a product name or curated alias, that
  product family is the match; otherwise every SKU whose brand, name, category
  and aliases contain all the words matches;
* brand and pack-size restrictions are then applied to every path the same way.
"""

from __future__ import annotations

import difflib
import json
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping
from decimal import Decimal
from enum import StrEnum
from importlib import resources
from typing import Literal

from pydantic import Field, ValidationError, computed_field, model_validator

from app.domain.base import FrozenModel
from app.domain.catalogue import Catalogue
from app.domain.errors import AliasRegistryError
from app.domain.models import Product
from app.domain.units import MEASURE_UNITS, format_measure, is_measure_unit, parse_measure_label

ALIAS_REGISTRY_RESOURCE = "sku_aliases.json"
_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")
_FUZZY_CUTOFF = 0.8
_FUZZY_MIN_LENGTH = 4


class ResolutionStatus(StrEnum):
    RESOLVED = "RESOLVED"
    AMBIGUOUS = "AMBIGUOUS"
    NOT_FOUND = "NOT_FOUND"
    INVALID_SKU_ID = "INVALID_SKU_ID"


# --------------------------------------------------------------------------
# Alias registry
# --------------------------------------------------------------------------


class ProductAlias(FrozenModel):
    phrase: str = Field(min_length=1)
    sku_ids: tuple[str, ...] = Field(min_length=1)
    note: str = ""


class AliasRegistry(FrozenModel):
    """Curated aliases. Every SKU it names must exist in the catalogue."""

    version: int = Field(ge=1)
    description: str = ""
    token_aliases: dict[str, str] = Field(default_factory=dict)
    ignored_words: tuple[str, ...] = ()
    relative_size_words: tuple[str, ...] = ()
    product_aliases: tuple[ProductAlias, ...] = ()

    @model_validator(mode="after")
    def _well_formed(self) -> AliasRegistry:
        for source, target in self.token_aliases.items():
            if not re.fullmatch(r"[a-z]+", source) or not re.fullmatch(r"[a-z]+( [a-z]+)*", target):
                raise ValueError(f"token alias {source!r} -> {target!r} must be lower-case words")
        for word in (*self.ignored_words, *self.relative_size_words):
            if not re.fullmatch(r"[a-z]+", word):
                raise ValueError(f"ignored word {word!r} must be one lower-case word")
        return self

    @classmethod
    def load_default(cls) -> AliasRegistry:
        text = resources.files("app.domain").joinpath(ALIAS_REGISTRY_RESOURCE).read_text(encoding="utf-8")
        try:
            return cls.model_validate(json.loads(text))
        except (json.JSONDecodeError, ValidationError) as exc:
            raise AliasRegistryError(f"invalid {ALIAS_REGISTRY_RESOURCE}: {exc}") from exc

    def check_against(self, catalogue: Catalogue) -> None:
        known = set(catalogue.sku_ids)
        for alias in self.product_aliases:
            unknown = sorted(set(alias.sku_ids) - known)
            if unknown:
                raise AliasRegistryError(f"alias {alias.phrase!r} references unknown SKUs {unknown}")


# --------------------------------------------------------------------------
# Query and result models
# --------------------------------------------------------------------------


class SkuQuery(FrozenModel):
    """What the retailer (or a later tool call) supplied. At least one field is required."""

    sku_id: str | None = None
    product: str | None = None
    brand: str | None = None
    pack_size: str | None = None

    @model_validator(mode="after")
    def _not_empty(self) -> SkuQuery:
        if not any(v and v.strip() for v in (self.sku_id, self.product, self.brand, self.pack_size)):
            raise ValueError("a SKU query needs at least one of sku_id, product, brand or pack_size")
        return self

    def describe(self) -> str:
        parts = [
            f"{label} {value!r}"
            for label, value in (("SKU", self.sku_id), ("product", self.product),
                                 ("brand", self.brand), ("pack size", self.pack_size))
            if value is not None
        ]
        return ", ".join(parts)


class SkuCandidate(FrozenModel):
    sku_id: str
    display_name: str
    brand: str
    product_name: str
    pack_size: str

    @classmethod
    def of(cls, product: Product) -> SkuCandidate:
        return cls(sku_id=product.sku_id, display_name=product.display_name, brand=product.brand,
                   product_name=product.product_name, pack_size=product.pack_size)


class SkuResolution(FrozenModel):
    """Outcome of one resolution. Only ``RESOLVED`` carries a ``matched_sku_id``."""

    status: ResolutionStatus
    query: SkuQuery
    matched_sku_id: str | None = None
    candidates: tuple[SkuCandidate, ...] = ()   # exact matches (RESOLVED / AMBIGUOUS)
    suggestions: tuple[SkuCandidate, ...] = ()  # NOT_FOUND only; never confirmed automatically
    clarification_required: bool
    clarify: Literal["pack_size", "product"] | None = None
    reason: str

    @computed_field  # type: ignore[prop-decorator]
    @property
    def candidate_sku_ids(self) -> tuple[str, ...]:
        return tuple(c.sku_id for c in self.candidates)

    @computed_field  # type: ignore[prop-decorator]
    @property
    def suggested_sku_ids(self) -> tuple[str, ...]:
        return tuple(s.sku_id for s in self.suggestions)

    @model_validator(mode="after")
    def _consistent(self) -> SkuResolution:
        if self.status is ResolutionStatus.RESOLVED:
            ok = (len(self.candidates) == 1 and self.matched_sku_id == self.candidates[0].sku_id
                  and not self.clarification_required and not self.suggestions)
        elif self.status is ResolutionStatus.AMBIGUOUS:
            ok = len(self.candidates) >= 2 and self.matched_sku_id is None and self.clarification_required
        else:
            ok = not self.candidates and self.matched_sku_id is None and self.clarification_required
        if not ok:
            raise ValueError(f"inconsistent {self.status} resolution")
        return self


# --------------------------------------------------------------------------
# Resolver
# --------------------------------------------------------------------------


def _tokenise(text: str, token_aliases: Mapping[str, str]) -> list[str]:
    """Lower-case words; numbers split from units ("500ml" -> "500 ml"); aliases applied."""
    s = text.casefold().replace("×", " x ")
    s = re.sub(r"(?<=\d)(?=[a-z])|(?<=[a-z])(?=\d)", " ", s)
    s = re.sub(r"[^a-z0-9.]+", " ", s)
    tokens: list[str] = []
    for raw in s.split():
        raw = raw.strip(".")
        if raw:
            tokens.extend(token_aliases.get(raw, raw).split())
    return tokens


def _pack_label(pack: tuple[int, str]) -> str:
    return format_measure(pack[0], pack[1])  # type: ignore[arg-type]


def _label_number(product: Product) -> Decimal:
    return Decimal(re.match(r"[\d.]+", product.pack_size).group())  # type: ignore[union-attr]


class SkuResolver:
    """Deterministic resolver bound to one catalogue and one alias registry (both immutable)."""

    def __init__(self, catalogue: Catalogue, registry: AliasRegistry | None = None) -> None:
        self._catalogue = catalogue
        self._registry = registry if registry is not None else AliasRegistry.load_default()
        self._registry.check_against(catalogue)
        self._ignored = frozenset(self._registry.ignored_words)
        self._relative = frozenset(self._registry.relative_size_words)

        vocab: dict[str, set[str]] = {}
        families: dict[str, set[str]] = defaultdict(set)
        for p in catalogue.products:
            vocab[p.sku_id] = set(self._tokens(f"{p.brand} {p.product_name} {p.category}"))
            families[" ".join(self._tokens(p.product_name))].add(p.sku_id)
        for alias in self._registry.product_aliases:
            words = self._tokens(alias.phrase)
            families[" ".join(words)].update(alias.sku_ids)
            for sku_id in alias.sku_ids:
                vocab[sku_id].update(words)
        self._vocab = {k: frozenset(v) for k, v in vocab.items()}
        self._families = {k: frozenset(v) for k, v in families.items()}
        self._words = sorted(frozenset().union(*self._vocab.values()))
        self._brands = {" ".join(self._tokens(p.brand)): p.brand for p in catalogue.products}

    @property
    def catalogue(self) -> Catalogue:
        return self._catalogue

    def _tokens(self, text: str) -> list[str]:
        return _tokenise(text, self._registry.token_aliases)

    # -- public API ---------------------------------------------------------

    def resolve(self, query: SkuQuery | str) -> SkuResolution:
        """Resolve a structured query, or a plain product text such as ``"Saffola Gold 1 litre"``."""
        if isinstance(query, str):
            query = SkuQuery(product=query)
        pool: list[Product] = list(self._catalogue.products)

        # 1. An explicit SKU ID must exist in the catalogue.
        if query.sku_id is not None:
            sku_id = query.sku_id.strip().upper()
            product = self._catalogue.get(sku_id)
            if product is None:
                return self._result(query, ResolutionStatus.INVALID_SKU_ID, [],
                                    f"SKU ID {query.sku_id!r} is not in the product catalogue")
            pool = [product]

        # 2. Brand restriction.
        if query.brand is not None:
            brand_key = " ".join(self._tokens(query.brand))
            brand = self._brands.get(brand_key)
            if brand is None:
                return self._result(query, ResolutionStatus.NOT_FOUND, [],
                                    f"brand {query.brand!r} is not in the catalogue "
                                    f"(brands: {', '.join(sorted(set(self._brands.values())))})")
            pool = [p for p in pool if p.brand == brand]
            if not pool:
                return self._result(query, ResolutionStatus.NOT_FOUND, [],
                                    f"SKU {query.sku_id!r} is not a {brand} product")

        # 3. Pack size: from the pack_size field and/or "<number> <unit>" in the text.
        packs: list[tuple[int, str] | None] = []
        if query.pack_size is not None:
            packs.append(parse_measure_label(query.pack_size.replace("-", " ")))
            if packs[-1] is None:
                return self._result(query, ResolutionStatus.NOT_FOUND, [],
                                    f"pack size {query.pack_size!r} is not a recognised measure (e.g. 500 ml, 1 litre, 1 kg)")
        words: list[str] = []
        bare_numbers: list[str] = []
        if query.product is not None:
            words, text_packs, bare_numbers = self._split_packs(self._tokens(query.product))
            if any(p is None for p in text_packs):
                return self._result(query, ResolutionStatus.NOT_FOUND, [],
                                    "the pack size in the product text is not a positive whole measure")
            packs.extend(text_packs)
        distinct_packs = set(packs)
        if len(distinct_packs) > 1:
            labels = ", ".join(sorted(_pack_label(p) for p in distinct_packs))  # type: ignore[arg-type]
            return self._result(query, ResolutionStatus.NOT_FOUND, [],
                                f"conflicting pack sizes supplied ({labels}); ask which one is meant")
        pack: tuple[int, str] | None = packs[0] if packs else None

        # 4. Product words.
        relative = [w for w in words if w in self._relative]
        phrase = [w for w in words if w not in self._ignored and w not in self._relative and w not in MEASURE_UNITS]
        note = (f" Relative size words ({', '.join(relative)}) are not used to choose a pack."
                if relative else "")
        unknown = [w for w in phrase if w not in self._words]
        if unknown:
            return self._fuzzy_not_found(query, pool, phrase, unknown, pack, note)

        if phrase:
            exact_family = self._families.get(" ".join(phrase), frozenset())
            exact = [p for p in pool if p.sku_id in exact_family]
            contained = [p for p in pool if set(phrase) <= self._vocab[p.sku_id]]
            matches = exact or contained
        else:
            exact, contained, matches = [], [], list(pool)
        if not matches:
            if query.sku_id is not None:
                product = pool[0] if pool else self._catalogue.require(query.sku_id.strip().upper())
                reason = (f"SKU {product.sku_id} is {product.display_name}, which does not match "
                          f"{' '.join(phrase)!r}")
            else:
                reason = f"no catalogue product matches all of: {' '.join(phrase)!r}"
            return self._result(query, ResolutionStatus.NOT_FOUND, [], reason + note)

        # 5. A bare number has no unit: never assume one.
        if bare_numbers:
            numbers = {Decimal(n) for n in bare_numbers}
            hints = [p for p in matches if _label_number(p) in numbers]
            return self._result(query, ResolutionStatus.NOT_FOUND, [],
                                f"{', '.join(bare_numbers)} has no unit (ml, litre, g or kg); "
                                f"ask the retailer to confirm the pack size.{note}",
                                suggestions=hints)

        # 6. Pack restriction, applied the same way to every path.
        if pack is not None:
            sized = [p for p in matches if (p.pack_quantity, p.pack_unit) == pack]
            if not sized:
                near = [p for p in contained if (p.pack_quantity, p.pack_unit) == pack and p not in exact]
                suggestions = near or matches
                available = ", ".join(sorted({p.pack_size for p in matches}))
                return self._result(
                    query, ResolutionStatus.NOT_FOUND, [],
                    f"no {_pack_label(pack)} pack matches; matching products come in: {available}. "
                    f"If {_pack_label(pack)} is a total quantity rather than a pack size, use the "
                    f"quantity normaliser.{note}",
                    suggestions=suggestions,
                )
            matches = sized

        if len(matches) == 1:
            return self._result(query, ResolutionStatus.RESOLVED, matches,
                                f"exactly one SKU matches {query.describe()}")
        families = sorted({p.product_name for p in matches})
        if len(families) == 1:
            reason = (f"{families[0]} comes in {len(matches)} packs "
                      f"({', '.join(p.pack_size for p in sorted(matches, key=lambda p: p.sku_id))}); "
                      f"ask which pack size")
        else:
            reason = (f"{query.describe()} matches {len(matches)} SKUs across {len(families)} products "
                      f"({', '.join(families)}); ask which product and pack")
        return self._result(query, ResolutionStatus.AMBIGUOUS, matches, reason + note)

    # -- helpers --------------------------------------------------------------

    @staticmethod
    def _split_packs(tokens: list[str]) -> tuple[list[str], list[tuple[int, str] | None], list[str]]:
        """Split "<number> <unit>" pairs (pack sizes) and unit-less numbers out of the words."""
        words: list[str] = []
        packs: list[tuple[int, str] | None] = []
        bare: list[str] = []
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if _NUMBER_RE.match(token):
                if i + 1 < len(tokens) and is_measure_unit(tokens[i + 1]):
                    packs.append(parse_measure_label(f"{token} {tokens[i + 1]}"))
                    i += 2
                    continue
                bare.append(token)
            else:
                words.append(token)
            i += 1
        return words, packs, bare

    def _fuzzy_not_found(
        self,
        query: SkuQuery,
        pool: list[Product],
        phrase: list[str],
        unknown: list[str],
        pack: tuple[int, str] | None,
        note: str,
    ) -> SkuResolution:
        """Unknown words: suggest close catalogue spellings, but never resolve."""
        corrections = {
            w: difflib.get_close_matches(w, self._words, n=1, cutoff=_FUZZY_CUTOFF)
            for w in unknown
            if len(w) >= _FUZZY_MIN_LENGTH
        }
        suggestions: list[Product] = []
        if len(corrections) == len(unknown) and all(corrections.values()):
            corrected = [corrections[w][0] if w in corrections else w for w in phrase]
            suggestions = [p for p in pool if set(corrected) <= self._vocab[p.sku_id]
                           and (pack is None or (p.pack_quantity, p.pack_unit) == pack)]
            hint = "; ".join(f"{w!r} -> {corrections[w][0]!r}" for w in unknown)
            reason = (f"unrecognised word(s) {', '.join(map(repr, unknown))}; closest catalogue spelling: {hint}. "
                      f"Suggestions must be confirmed by the retailer.{note}")
        else:
            reason = f"unrecognised word(s) {', '.join(map(repr, unknown))} and no close catalogue spelling.{note}"
        return self._result(query, ResolutionStatus.NOT_FOUND, [], reason, suggestions=suggestions)

    @staticmethod
    def _result(
        query: SkuQuery,
        status: ResolutionStatus,
        matches: Iterable[Product],
        reason: str,
        *,
        suggestions: Iterable[Product] = (),
    ) -> SkuResolution:
        matched = sorted(matches, key=lambda p: p.sku_id)
        suggested = sorted(set(suggestions), key=lambda p: p.sku_id) if status is ResolutionStatus.NOT_FOUND else []
        clarify: Literal["pack_size", "product"] | None = None
        if status is ResolutionStatus.AMBIGUOUS:
            clarify = "pack_size" if len({p.product_name for p in matched}) == 1 else "product"
        elif status is not ResolutionStatus.RESOLVED:
            clarify = "product"
        return SkuResolution(
            status=status,
            query=query,
            matched_sku_id=matched[0].sku_id if status is ResolutionStatus.RESOLVED else None,
            candidates=tuple(SkuCandidate.of(p) for p in matched),
            suggestions=tuple(SkuCandidate.of(p) for p in suggested),
            clarification_required=status is not ResolutionStatus.RESOLVED,
            clarify=clarify,
            reason=reason,
        )
