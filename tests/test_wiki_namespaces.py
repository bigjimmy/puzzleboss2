"""Which wiki pages PuzzBot's indexer lists.

MediaWiki's allpages API returns one namespace per request and defaults to the
main namespace, so User: pages (where people describe what they like to solve)
were never indexed. The indexer now walks WIKI_NAMESPACES, default main + User.
"""

import importlib.util
import os
import sys
from unittest.mock import MagicMock

import pytest


@pytest.fixture()
def wi(monkeypatch):
    """scripts/wiki_indexer.py with requests/urllib3 stubbed (CI's unit runner has neither)."""
    for name in ("requests", "urllib3"):
        monkeypatch.setitem(sys.modules, name, MagicMock())
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "wiki_indexer.py")
    spec = importlib.util.spec_from_file_location("wiki_indexer_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, (0, 2)),
        ("", (0, 2)),
        ("  ", (0, 2)),
        ("0", (0,)),
        ("0,2,4", (0, 2, 4)),
        (" 2 , 0 ,2", (2, 0)),
        ("0,User,-1", (0,)),
        ("nonsense", (0, 2)),
    ],
)
def test_parse_wiki_namespaces(wi, value, expected):
    assert wi.parse_wiki_namespaces(value) == expected


def _fake_wiki(pages_by_namespace):
    """requests.get stand-in: serves allpages per namespace, two pages at a time."""
    calls = []

    def get(url, params=None, verify=None):
        calls.append(dict(params))
        titles = pages_by_namespace.get(params["apnamespace"], [])
        start = int(params.get("apcontinue", 0))
        batch = titles[start : start + 2]
        data = {
            "query": {
                "allpages": [{"pageid": hash(t) % 10000, "title": t} for t in batch]
            }
        }
        if start + 2 < len(titles):
            data["continue"] = {"apcontinue": str(start + 2)}
        return MagicMock(json=lambda: data)

    return get, calls


def test_lists_every_configured_namespace_and_follows_continuation(wi):
    get, calls = _fake_wiki(
        {
            "0": ["Main Page", "Team Info", "Cryptics"],
            "2": ["User:Dannybd", "User:Benoc"],
        }
    )
    wi.requests.get = get

    pages = wi.get_all_wiki_pages("http://wiki/", namespaces=(0, 2))

    assert [p["title"] for p in pages] == [
        "Main Page",
        "Team Info",
        "Cryptics",
        "User:Dannybd",
        "User:Benoc",
    ]
    assert [c["apnamespace"] for c in calls] == ["0", "0", "2"]


def test_default_namespaces_include_user_pages(wi):
    get, calls = _fake_wiki({"0": ["Main Page"], "2": ["User:Dannybd"]})
    wi.requests.get = get
    assert "User:Dannybd" in [p["title"] for p in wi.get_all_wiki_pages("http://wiki/")]


def test_exclusions_apply_in_every_namespace(wi):
    get, _ = _fake_wiki({"0": ["Hunt 2014 Notes", "Cryptics"], "2": ["User:Old"]})
    wi.requests.get = get
    pages = wi.get_all_wiki_pages("http://wiki/", ["Hunt 2014", "User:Old"], (0, 2))
    assert [p["title"] for p in pages] == ["Cryptics"]
