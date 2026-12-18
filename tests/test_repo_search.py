"""PuzzBot's code and documentation search (pbrepolib).

The properties that matter:
  * one rule decides what may be shown, for the indexer and the reader alike,
    and it never lets out puzzleboss.yaml or anything outside the repository;
  * restricted sources (the operations runbooks) are invisible unless the
    caller is vouched for;
  * chunks keep honest line numbers.
"""

import io
import os
import sys
import tarfile
import types

import pytest

_pb = types.ModuleType("pblib")
_pb.debug_log = lambda *a, **k: None
_saved = sys.modules.get("pblib")
sys.modules["pblib"] = _pb
sys.modules.pop("pbrepolib", None)
try:
    import pbrepolib as repo
finally:
    if _saved is not None:
        sys.modules["pblib"] = _saved


def _write(root, rel, text="x = 1\n"):
    full = os.path.join(root, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w") as fh:
        fh.write(text)


@pytest.fixture()
def tree(tmp_path):
    root = str(tmp_path / "app")
    for rel in (
        "pblib.py",
        "www/index.php",
        "docs/SETUP.md",
        "swag/getpuzzles.yaml",
        "Dockerfile.prod",
        "puzzleboss-SAMPLE.yaml",
    ):
        _write(root, rel)
    # Things that must never be listed or read.
    _write(root, "puzzleboss.yaml", "MYSQL:\n  PASSWORD: hunter2\n")
    _write(root, "puzzleboss-ECS.yaml", "MYSQL:\n  PASSWORD: hunter2\n")
    _write(root, "service-account.json", "{}")
    _write(root, "scripts/backups/20260101/full_database_backup.sql", "INSERT ...")
    _write(root, ".git/config", "[core]")
    _write(root, "www/marked.min.js", "!function(){}")
    _write(root, "requirements.txt", "flask==3.1.3")
    _write(root, "logo.png", "not text")
    _write(root, "infra-docs/OPERATIONS.md", "# Runbook\nthe secret procedure\n")
    return root


# --- what may be shown -------------------------------------------------------


def test_lists_code_and_docs_only(tree):
    assert repo.list_files(tree) == [
        "Dockerfile.prod",
        "docs/SETUP.md",
        "pblib.py",
        "puzzleboss-SAMPLE.yaml",
        "swag/getpuzzles.yaml",
        "www/index.php",
    ]


@pytest.mark.parametrize(
    "path",
    [
        "puzzleboss.yaml",
        "puzzleboss-ECS.yaml",
        "service-account.json",
        "scripts/backups/20260101/full_database_backup.sql",
        ".git/config",
        "infra-docs/OPERATIONS.md",  # restricted: not reachable via the app source
        "../outside.py",
        "www/../puzzleboss.yaml",
        "/etc/passwd",
        "",
        "www/",
        "does/not/exist.py",
    ],
)
def test_reader_refuses(tree, path):
    _write(os.path.dirname(tree), "outside.py")
    assert repo.resolve(tree, path) is None
    result = repo.read_file([repo.Source("puzzleboss2", tree, "")], "puzzleboss2", path)
    assert result["status"] == "error" and "hunter2" not in str(result)


def test_reader_refuses_symlink_out_of_the_repo(tree, tmp_path):
    secret = tmp_path / "secret.py"
    secret.write_text("TOKEN = 'abc'\n")
    os.symlink(str(secret), os.path.join(tree, "link.py"))
    assert repo.resolve(tree, "link.py") is None
    assert "link.py" not in repo.list_files(tree)


def test_a_checkout_nested_inside_the_repo_is_not_part_of_it(tree):
    """CI checks the private infra repo out inside the app's workspace, and it
    once reached the production image. Whatever it is called, a directory with
    its own .git must be invisible to both the indexer and the reader."""
    for name in ("puzzleboss2-infra", "some-other-checkout"):
        _write(tree, f"{name}/.git/HEAD", "ref: refs/heads/main")
        _write(tree, f"{name}/OPERATIONS.md", "private runbook")
        _write(tree, f"{name}/terraform/templates/utility-init.sh", "password hashes")
    # And by name alone, even with no .git (a tarball or a pruned copy).
    _write(tree, "docs/puzzleboss2-infra/secrets.tf", "x")

    listed = repo.list_files(tree)
    assert not [f for f in listed if "infra" in f or "other-checkout" in f]
    for path in (
        "puzzleboss2-infra/OPERATIONS.md",
        "puzzleboss2-infra/terraform/templates/utility-init.sh",
        "some-other-checkout/OPERATIONS.md",
        "docs/puzzleboss2-infra/secrets.tf",
    ):
        assert repo.resolve(tree, path) is None, path


def test_indexer_and_reader_agree(tree):
    """Anything listed is readable, and nothing else under the root is."""
    listed = set(repo.list_files(tree))
    for dirpath, _, filenames in os.walk(tree):
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), tree).replace(
                os.sep, "/"
            )
            assert (repo.resolve(tree, rel) is not None) == (rel in listed), rel


# --- reading and chunking ----------------------------------------------------


def test_read_file_numbers_lines_and_pages(tree):
    _write(tree, "big.py", "".join(f"line {i}\n" for i in range(1, 1001)))
    src = [repo.Source("puzzleboss2", tree, "")]
    first = repo.read_file(src, "puzzleboss2", "big.py")
    assert first["content"].startswith("1: line 1\n")
    assert first["end_line"] == repo.READ_MAX_LINES and first["truncated"] is True
    rest = repo.read_file(
        src, "puzzleboss2", "big.py", start_line=first["end_line"] + 1
    )
    assert rest["content"].startswith("401: line 401")
    last = repo.read_file(src, "puzzleboss2", "big.py", start_line=990)
    assert last["end_line"] == 1000 and last["truncated"] is False


def test_unknown_repo_names_the_available_ones(tree):
    result = repo.read_file([repo.Source("puzzleboss2", tree, "")], "nope", "pblib.py")
    assert result["status"] == "error" and "puzzleboss2" in result["error"]


def test_chunks_cover_every_line_once_with_true_line_numbers():
    text = "".join(f"def f{i}(): return {i}\n" for i in range(300))
    chunks = repo.chunk_file("a.py", text, max_chars=400)
    assert len(chunks) > 5
    assert chunks[0]["start_line"] == 1 and chunks[-1]["end_line"] == 300
    for before, after in zip(chunks, chunks[1:]):
        assert after["start_line"] == before["end_line"] + 1
    lines = text.splitlines()
    for c in chunks:
        assert c["content"].splitlines()[0] == lines[c["start_line"] - 1]
        assert len(c["content"]) <= 400


def test_blank_file_yields_no_chunks():
    assert repo.chunk_file("empty.py", "\n\n  \n") == []


# --- index, search and restriction ------------------------------------------


class FakeCollection:
    def __init__(self, metadata):
        self.metadata = metadata
        self.rows = []

    def add(self, ids, embeddings, documents, metadatas):
        assert len(ids) == len(embeddings) == len(documents) == len(metadatas)
        self.rows += list(zip(ids, documents, metadatas))

    def count(self):
        return len(self.rows)

    def query(self, query_embeddings, n_results, where, include):
        allowed = where["repo"]["$in"]
        hits = [r for r in self.rows if r[2]["repo"] in allowed][:n_results]
        return {
            "documents": [[h[1] for h in hits]],
            "metadatas": [[h[2] for h in hits]],
            "distances": [[0.25] * len(hits)],
        }


class FakeClient:
    def __init__(self):
        self.collection = None
        self.deletes = 0

    def get_collection(self, name):
        if self.collection is None:
            raise ValueError("no collection")
        return self.collection

    def delete_collection(self, name):
        self.deletes += 1
        self.collection = None

    def get_or_create_collection(self, name, metadata):
        self.collection = FakeCollection(metadata)
        return self.collection


def _embed(texts):
    _embed.calls += 1
    return [[float(len(t))] for t in texts]


@pytest.fixture()
def indexed(tree):
    _embed.calls = 0
    sources = [
        repo.Source("puzzleboss2", tree, "app"),
        repo.Source(
            "runbooks", os.path.join(tree, "infra-docs"), "ops", restricted=True
        ),
        repo.Source("puzzcord", os.path.join(tree, "not-fetched"), "bot"),
    ]
    client = FakeClient()
    count = repo.build_index(client, sources, _embed, "models/test")
    return sources, client, count


def test_index_holds_both_sources_and_a_missing_one_is_skipped(indexed):
    sources, client, count = indexed
    repos = {m["repo"] for _, _, m in client.collection.rows}
    assert repos == {"puzzleboss2", "runbooks"} and count == len(client.collection.rows)
    assert client.collection.metadata["embedding_model"] == "models/test"
    assert not any("hunter2" in doc for _, doc, _ in client.collection.rows)


def test_unchanged_files_are_not_embedded_again(indexed):
    sources, client, count = indexed
    calls, deletes = _embed.calls, client.deletes
    assert repo.build_index(client, sources, _embed, "models/test") == count
    assert _embed.calls == calls and client.deletes == deletes
    # A changed file, or a different model, does rebuild.
    _write(sources[0].root, "pblib.py", "x = 2\n")
    repo.build_index(client, sources, _embed, "models/test")
    assert _embed.calls > calls


def test_restricted_source_is_invisible_unless_allowed(indexed):
    sources, client, _ = indexed
    public = repo.visible_sources(sources, allow_restricted=False)
    assert [s.name for s in public] == [
        "puzzleboss2"
    ]  # runbooks hidden, puzzcord absent

    found = repo.search(client.collection, _embed, "procedure", public, n_results=50)
    assert found["count"] > 0 and {r["repo"] for r in found["results"]} == {
        "puzzleboss2"
    }
    assert "secret procedure" not in str(found)

    named = repo.search(client.collection, _embed, "procedure", public, repo="runbooks")
    assert named["status"] == "error" and named["results"] == []
    assert repo.read_file(public, "runbooks", "OPERATIONS.md")["status"] == "error"

    admin = repo.visible_sources(sources, allow_restricted=True)
    assert [s.name for s in admin] == ["puzzleboss2", "runbooks"]
    found = repo.search(client.collection, _embed, "procedure", admin, repo="runbooks")
    assert found["results"][0]["path"] == "OPERATIONS.md"
    assert (
        "secret procedure"
        in repo.read_file(admin, "runbooks", "OPERATIONS.md")["content"]
    )


def test_search_results_carry_location(indexed):
    sources, client, _ = indexed
    hit = repo.search(client.collection, _embed, "x", repo.visible_sources(sources))[
        "results"
    ][0]
    assert set(hit) == {
        "repo",
        "path",
        "start_line",
        "end_line",
        "relevance",
        "content",
    }
    assert hit["start_line"] == 1 and hit["relevance"] == 0.75


# --- fetching a repository ---------------------------------------------------


def test_tarball_extraction_keeps_only_servable_regular_files(tmp_path, monkeypatch):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:

        def add(name, data=b"print('hi')\n", **kw):
            info = tarfile.TarInfo("owner-repo-abc123/" + name)
            info.size = len(data)
            for k, v in kw.items():
                setattr(info, k, v)
            tar.addfile(info, io.BytesIO(data) if info.isfile() else None)

        add("bot.py")
        add("extensions/toys.py")
        add("config.json", b'{"token": "abc"}')
        add("../../escape.py")
        add("logo.png", b"\x89PNG")
        add("link.py", b"", type=tarfile.SYMTYPE, linkname="/etc/passwd", size=0)
    monkeypatch.setattr(
        repo.urllib.request,
        "urlopen",
        lambda url, timeout=None: io.BytesIO(buf.getvalue()),
    )

    dest = str(tmp_path / "cache" / "puzzcord")
    os.makedirs(dest)
    _write(dest, "stale.py")
    assert repo.fetch_github_tarball("dannybd/puzzcord", "main", dest) == 2

    assert repo.list_files(dest) == ["bot.py", "extensions/toys.py"]
    assert not os.path.exists(tmp_path / "escape.py")
    assert not os.path.exists(tmp_path / "cache" / "escape.py")


# --- who gets the restricted sources: the /v1/query gate ---------------------
# The runbooks open only when the request BOTH says restricted=true AND carries
# a valid internal token. The PHP tier sends that pair only after its own
# puzztech check; a browser, puzzcord, or anything else on the network cannot.


@pytest.mark.parametrize(
    "flag,token_ok,expected",
    [
        (True, True, True),
        (True, False, False),  # flag claimed without the server tier's token
        (None, True, False),  # token but no flag: an ordinary internal caller
        (False, True, False),
        ("true", True, False),  # must be JSON true, not a truthy string
        (1, True, False),
    ],
)
def test_query_opens_restricted_sources_only_with_flag_and_token(
    pbrest, client, flag, token_ok, expected
):
    from unittest.mock import MagicMock, patch

    seen = {}

    def fake_process(**kwargs):
        seen.update(kwargs)
        return {"status": "ok", "response": "hi", "user_id": kwargs.get("user_id")}

    body = {"text": "how do I deploy?", "user_id": "someone"}
    if flag is not None:
        body["restricted"] = flag
    config = {
        "GEMINI_API_KEY": "k",
        "GEMINI_SYSTEM_INSTRUCTION": "s",
        "GEMINI_MODEL": "m",
    }
    with (
        patch.dict(pbrest.configstruct, config),
        patch.object(pbrest, "GEMINI_AVAILABLE", True),
        patch.object(pbrest, "internal_token_valid", lambda _t: token_ok),
        patch.object(pbrest, "llm_process_query", fake_process),
        patch.object(pbrest, "mysql", MagicMock()),
    ):
        resp = client.post("/v1/query", json=body)

    assert resp.status_code == 200, resp.get_data(as_text=True)
    assert seen["allow_restricted"] is expected
