"""Shapes for search (Phase 5)."""

from app.schemas.common import CamelModel


class HashtagResult(CamelModel):
    tag: str
    post_count: int
