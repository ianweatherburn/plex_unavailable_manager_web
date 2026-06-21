"""Data types and structures for Plex Unavailable Manager (web edition)."""

from dataclasses import dataclass
from typing import Optional


@dataclass
class BrokenItemCache:
    """Cache entry for a broken media item."""
    parent_metadata_id: int
    media_id: int
    part_id: int


@dataclass
class PurgedItem:
    """Represents an item that has been purged and tracked for ARR search."""
    id: Optional[int] = None        # For movies (Radarr)
    series_id: Optional[int] = None  # For TV shows (Sonarr)
    title: str = ""
    type: str = ""                   # "movie" or "series"


@dataclass
class ScanTarget:
    """Represents a target for scanning (movie or TV show)."""
    plex_obj: object          # Movie, Show, or Season object
    library_section: object   # Plex LibrarySection
    library_name: str
    display_title: str
