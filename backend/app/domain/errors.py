"""Exceptions raised by the business-intelligence layer.

Expected business outcomes - an ambiguous product, a quantity that needs
clarification, stock below the request, a do-not-call retailer - are returned
as structured results with a status code, never raised. Exceptions are kept for
invalid arguments, unknown identifiers and broken data invariants, where
continuing would mean guessing.
"""

from __future__ import annotations


class DomainError(Exception):
    """Base class for business-layer errors."""


class UnknownRetailerError(DomainError, LookupError):
    """No retailer has the given Retailer_ID (retailers are never looked up by name)."""


class UnknownSkuError(DomainError, LookupError):
    """The SKU ID is not in the product catalogue."""


class InventoryRecordMissingError(DomainError, LookupError):
    """The mapped distributor has no inventory record for a catalogue SKU."""


class DistributorMismatchError(DomainError):
    """A caller claimed a distributor that is not the retailer's mapped distributor."""


class InvalidQuantityError(DomainError, ValueError):
    """A sellable-unit quantity is not a positive whole number."""


class NoPurchaseHistoryError(DomainError, ValueError):
    """Due-ness cannot be assessed without at least one purchase-history record."""


class DataIntegrityError(DomainError):
    """Reference data is inconsistent (e.g. a retailer without preferences)."""


class AliasRegistryError(DomainError, ValueError):
    """The curated SKU alias registry is malformed or references unknown SKUs."""


class UnknownOrderError(DomainError, LookupError):
    """No order has the given order ID."""


class InvalidTransitionError(DomainError):
    """An order status change that the order state machine does not allow (a programming error)."""
