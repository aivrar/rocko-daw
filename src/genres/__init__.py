"""Declarative Universal Genre Packs for Rocko DAW (19 genres)."""
from __future__ import annotations

from .catalog import (
    GENRE_PACKS,
    get_genre,
    infer_meter_from_prompt,
    list_genres,
    match_genre_from_prompt,
)

__all__ = [
    "GENRE_PACKS",
    "get_genre",
    "infer_meter_from_prompt",
    "list_genres",
    "match_genre_from_prompt",
]
