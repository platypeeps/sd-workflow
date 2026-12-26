"""Learning (sd:15772): the vault's books, articles, courses and videos as one list, documents.html opened at /learning.
Documents holds the API. The older /books and /videos addresses open the page too."""

from __future__ import annotations

from . import Page

PAGE = Page(section="Learning", routes=("/learning", "/books", "/videos"), html="documents.html", item="sd:15772")
