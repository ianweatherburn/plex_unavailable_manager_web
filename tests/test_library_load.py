"""Building the library list must never make plexapi re-fetch an item (one HTTP call per title)."""
from xml.etree import ElementTree as ET

from plexapi.video import Movie, Show

from app.job_manager import library_item


class _NoServer:
    """Any request means plexapi tried to reload the item."""
    def query(self, *a, **k):
        raise AssertionError("plexapi tried to re-fetch an item from Plex")

    def __getattr__(self, name):
        raise AssertionError(f"plexapi touched the server ({name})")


def _obj(cls, xml):
    return cls(_NoServer(), ET.fromstring(xml), initpath="/library/sections/1/all")


def test_show_without_optional_fields_does_not_reload():
    show = _obj(Show, '<Directory ratingKey="10" key="/library/metadata/10/children" type="show" '
                      'title="The Handmaid&apos;s Tale" guid="plex://show/abc" childCount="6"/>')
    it = library_item(show, "Shows", "show")
    assert it == {"id": "10", "title": "The Handmaid's Tale", "original_title": None, "year": None,
                  "library_name": "Shows", "thumb": None, "guid": "plex://show/abc", "seasons": 6,
                  "sort_key": "the handmaid's tale", "released": None, "added_at": None}


def test_movie_fields():
    movie = _obj(Movie, '<Video ratingKey="20" key="/library/metadata/20" type="movie" title="Amélie" '
                        'titleSort="Amelie" originalTitle="Le Fabuleux Destin d&apos;Amélie Poulain" year="2001" '
                        'thumb="/library/metadata/20/thumb/1" guid="local://20" '
                        'originallyAvailableAt="2001-04-25" addedAt="1700000000"/>')
    it = library_item(movie, "Movies", "movie")
    assert it["year"] == 2001 and it["original_title"].startswith("Le Fabuleux")
    assert it["sort_key"] == "amelie" and it["guid"] is None and it["seasons"] is None
    assert it["released"] == "2001-04-25" and it["added_at"] == 1700000000
