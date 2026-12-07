"""Éléments communs aux collecteurs."""

from __future__ import annotations


class CollectorConfigError(RuntimeError):
    """Collecteur mal configuré : il ne démarre pas (les autres continuent)."""
