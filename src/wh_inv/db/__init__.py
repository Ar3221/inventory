"""Persistence layer (SQLite local store mirroring PostgreSQL 16+ append-only schema)."""

from .store import InventoryStore

__all__ = ["InventoryStore"]
