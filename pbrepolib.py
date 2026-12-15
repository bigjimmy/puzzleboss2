"""Source-code and documentation search for PuzzBot.

PuzzBot can answer "how does X work" questions about the software itself by
searching an index of repository files and then reading the files it finds.
This module holds everything that does not need the LLM SDK:

  * which files may be shown (``is_servable``) -- one rule, used by the
    indexer AND by the file reader, so a file that is not indexed can never
    be read either;
  * line-based chunking that keeps path and line numbers;
  * building and querying the ChromaDB collection (the embedding function is
    passed in, so this is testable without Gemini);
  * fetching a public GitHub repository as a tarball.

Sources are directories on disk. The app's own repository is the directory
this file lives in, so what PuzzBot describes is exactly the deployed version.
A source can be marked ``restricted``; restricted sources are only searched or
read when the caller says the user is allowed (see pbllmlib.process_query).
"""

import fnmatch
import hashlib
import io
import os
import tarfile
import urllib.request
from dataclasses import dataclass

from pblib import debug_log

REPO_COLLECTION = "repo_files"

# Text file types worth indexing. Anything else (images, fonts, archives,
# binaries) is ignored.
INDEXED_EXTENSIONS = {
    ".py",
    ".php",
    ".js",
    ".css",
    ".md",
    ".sql",
    ".sh",
    ".gs",
    ".yaml",
    ".yml",
    ".conf",
    ".txt",
    ".tf",
    ".json-template",
    ".in",
}
# Files with no useful extension, matched by name.
INDEXED_NAMES = ("Dockerfile*", "README*", "LICENSE")

# Never shown, whatever their type: places credentials live or have lived.
# (puzzleboss.yaml, which is written into the app directory at container start
# with the database password and internal API token, is handled in is_servable.)
EXCLUDED_NAMES = (
    "*.pem",
    "*.key",
    "*.p12",
    "service-account*",
    "oidc-secrets*",
    ".env*",
    "*.tfvars",
    "*.tfstate*",
    "config.json",
    "LocalSettings*.php",
    "credentials.json",
    "token.json",
    "admintoken.json",
    # Noise rather than secrets: generated or vendored files.
    "requirements.txt",
    "*.min.js",
    "*.min.css",
    "*.lock",
    "vue.*.prod.js",
)
EXCLUDED_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    "backups",
    "logs",
    "venv",
    ".venv",
    ".pytest_cache",
    ".terraform",
    # CI checks the private infrastructure repository out to this name inside
    # the app's workspace. Dockerfile.prod.dockerignore keeps it out of the
    # image; this keeps it out of PuzzBot even if that ever fails again.
    "puzzleboss2-infra",
    # The operations runbooks are copied here inside the app directory at image
    # build time. They are their own restricted source (rooted AT this
    # directory), so they must not also be reachable through the app source.
    "infra-docs",
}
# Every puzzleboss*.yaml is live configuration with credentials, except the
# checked-in sample.
_CONFIG_SAMPLE = "puzzleboss-SAMPLE.yaml"

MAX_FILE_BYTES = 400_000  # larger files are skipped by the indexer and reader
CHUNK_CHARS = 1500  # target size of one indexed chunk
READ_MAX_LINES = 400  # most lines read_file returns in one call
READ_MAX_CHARS = 24_000  # and most characters


@dataclass(frozen=True)
class Source:
    """One searchable repository: a name, a directory, and who may see it."""

    name: str
    root: str
    description: str
    restricted: bool = False


def visible_sources(sources, allow_restricted=False):
    """The sources this caller may search and read, that exist on disk."""
    return [
        s
        for s in sources
        if os.path.isdir(s.root) and (allow_restricted or not s.restricted)
    ]


def is_servable(relpath):
    """May this repository-relative path be indexed and shown?

    The single rule for both the indexer and the reader.
    """
    parts = relpath.replace("\\", "/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        return False
    if any(p in EXCLUDED_DIRS for p in parts[:-1]):
        return False
    name = parts[-1]
    if fnmatch.fnmatch(name, "puzzleboss*.yaml") and name != _CONFIG_SAMPLE:
        return False
    if any(fnmatch.fnmatch(name, pat) for pat in EXCLUDED_NAMES):
        return False
    if any(fnmatch.fnmatch(name, pat) for pat in INDEXED_NAMES):
        return True
    return any(name.endswith(ext) for ext in INDEXED_EXTENSIONS)


def list_files(root):
    """Repository-relative paths of every servable file under root, sorted."""
    found = []
    for dirpath, dirnames, filenames in os.walk(root):
        # Skip excluded names and any nested repository: a directory with its
        # own .git is some other checkout that happens to sit inside this one,
        # and is never part of this source.
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in EXCLUDED_DIRS and not _is_nested_repo(os.path.join(dirpath, d))
        )
        for filename in filenames:
            full = os.path.join(dirpath, filename)
            rel = os.path.relpath(full, root).replace(os.sep, "/")
            if not is_servable(rel) or os.path.islink(full):
                continue
            try:
                if os.path.getsize(full) > MAX_FILE_BYTES:
                    continue
            except OSError:
                continue
            found.append(rel)
    return sorted(found)


def resolve(root, relpath):
    """Absolute path of a servable file inside root, or None.

    Refuses anything that escapes root (``..``, absolute paths, symlinks) and
    anything ``is_servable`` rejects.
    """
    if not relpath or os.path.isabs(relpath) or not is_servable(relpath):
        return None
    root_real = os.path.realpath(root)
    full = os.path.realpath(os.path.join(root_real, relpath))
    if full != root_real and not full.startswith(root_real + os.sep):
        return None
    if not os.path.isfile(full):
        return None
    # Same nested-repository rule as list_files: no directory between the
    # root and the file may be a checkout of something else.
    parent = os.path.dirname(full)
    while parent != root_real and parent.startswith(root_real + os.sep):
        if _is_nested_repo(parent):
            return None
        parent = os.path.dirname(parent)
    return full


def _is_nested_repo(directory):
    return os.path.exists(os.path.join(directory, ".git"))


def chunk_file(relpath, text, max_chars=CHUNK_CHARS):
    """Split a file into chunks of whole lines, each tagged with its line range."""
    chunks = []
    lines = text.splitlines()
    start = 0
    while start < len(lines):
        size = 0
        end = start
        while end < len(lines) and (
            end == start or size + len(lines[end]) + 1 <= max_chars
        ):
            size += len(lines[end]) + 1
            end += 1
        content = "\n".join(lines[start:end]).strip("\n")
        if content.strip():
            chunks.append(
                {
                    "path": relpath,
                    "start_line": start + 1,
                    "end_line": end,
                    # A single very long line (minified data) is cut, not dropped.
                    "content": content[: max_chars * 2],
                }
            )
        start = end
    return chunks


def read_file(sources, repo, path, start_line=1, max_lines=READ_MAX_LINES):
    """Read part of one file, with line numbers, for the LLM."""
    source = next((s for s in sources if s.name == repo), None)
    if source is None:
        return {
            "status": "error",
            "error": f"Unknown repository '{repo}'. Available: {', '.join(s.name for s in sources) or 'none'}",
        }
    full = resolve(source.root, path)
    if full is None or os.path.getsize(full) > MAX_FILE_BYTES:
        return {"status": "error", "error": f"No readable file '{path}' in {repo}"}

    with open(full, encoding="utf-8", errors="replace") as fh:
        lines = fh.read().splitlines()
    try:
        start = max(1, int(start_line or 1))
        count = max(1, min(int(max_lines or READ_MAX_LINES), READ_MAX_LINES))
    except (TypeError, ValueError):
        start, count = 1, READ_MAX_LINES

    out, used, end = [], 0, start - 1
    for number in range(start, min(len(lines), start + count - 1) + 1):
        line = f"{number}: {lines[number - 1]}"
        if used + len(line) + 1 > READ_MAX_CHARS and out:
            break
        out.append(line)
        used += len(line) + 1
        end = number
    return {
        "repo": repo,
        "path": path,
        "start_line": start,
        "end_line": end,
        "total_lines": len(lines),
        "truncated": end < len(lines),
        "content": "\n".join(out),
    }


def collect_chunks(sources):
    """Every chunk of every servable file in the given sources."""
    chunks = []
    for source in sources:
        files = list_files(source.root)
        for rel in files:
            try:
                with open(
                    os.path.join(source.root, rel), encoding="utf-8", errors="replace"
                ) as fh:
                    text = fh.read()
            except OSError as e:
                debug_log(2, f"repo index: cannot read {source.name}/{rel}: {e}")
                continue
            for chunk in chunk_file(rel, text):
                chunk["repo"] = source.name
                chunks.append(chunk)
        debug_log(3, f"repo index: {source.name}: {len(files)} files")
    return chunks


def _embedding_text(chunk):
    return (
        f"{chunk['repo']}/{chunk['path']} "
        f"(lines {chunk['start_line']}-{chunk['end_line']}):\n{chunk['content']}"
    )


def build_index(client, sources, embed_fn, embedding_model, batch_size=20):
    """Rebuild the repository collection from scratch. Returns the chunk count.

    ``sources`` should include restricted ones: restriction is applied when
    searching, by filtering on the stored repository name. ``embed_fn`` takes
    a list of strings and returns one vector per string.
    """
    chunks = collect_chunks([s for s in sources if os.path.isdir(s.root)])

    # Every gunicorn worker that starts (including ones recycled later) runs
    # the indexer. If the files and the model are unchanged since the last
    # build, keep the existing collection instead of paying for the embeddings
    # again.
    digest = hashlib.sha256()
    digest.update(embedding_model.encode())
    for c in chunks:
        digest.update(_embedding_text(c).encode("utf-8", "replace"))
    fingerprint = digest.hexdigest()
    try:
        existing = client.get_collection(REPO_COLLECTION)
        if (existing.metadata or {}).get(
            "fingerprint"
        ) == fingerprint and existing.count() == len(chunks):
            debug_log(3, f"repo index: unchanged ({len(chunks)} chunks), keeping it")
            return len(chunks)
    except Exception:
        pass

    try:
        client.delete_collection(REPO_COLLECTION)
    except Exception:
        pass
    collection = client.get_or_create_collection(
        name=REPO_COLLECTION,
        metadata={
            "description": "Source and documentation chunks for PuzzBot",
            "embedding_model": embedding_model,
            "fingerprint": fingerprint,
        },
    )
    added = 0
    for offset in range(0, len(chunks), batch_size):
        batch = chunks[offset : offset + batch_size]
        try:
            vectors = embed_fn([_embedding_text(c) for c in batch])
        except Exception as e:
            debug_log(2, f"repo index: embedding batch at {offset} failed: {e}")
            continue
        collection.add(
            ids=[f"{c['repo']}:{c['path']}:{c['start_line']}" for c in batch],
            embeddings=vectors,
            documents=[c["content"] for c in batch],
            metadatas=[
                {
                    "repo": c["repo"],
                    "path": c["path"],
                    "start_line": c["start_line"],
                    "end_line": c["end_line"],
                }
                for c in batch
            ],
        )
        added += len(batch)
    debug_log(3, f"repo index: {added} of {len(chunks)} chunks indexed")
    return added


def search(collection, embed_fn, query, sources, repo=None, n_results=6):
    """Semantic search over the sources this caller may see."""
    names = [s.name for s in sources]
    if repo:
        if repo not in names:
            return {
                "status": "error",
                "error": f"Unknown repository '{repo}'. Available: {', '.join(names) or 'none'}",
                "results": [],
            }
        names = [repo]
    if not names:
        return {"query": query, "count": 0, "results": []}

    found = collection.query(
        query_embeddings=embed_fn([query]),
        n_results=n_results,
        where={"repo": {"$in": names}},
        include=["documents", "metadatas", "distances"],
    )
    results = []
    for doc, meta, distance in zip(
        (found.get("documents") or [[]])[0],
        (found.get("metadatas") or [[]])[0],
        (found.get("distances") or [[]])[0],
    ):
        # Belt and braces: never return a chunk from a source the caller
        # may not see, whatever the store's filter did.
        if meta.get("repo") not in names:
            continue
        results.append(
            {
                "repo": meta.get("repo"),
                "path": meta.get("path"),
                "start_line": meta.get("start_line"),
                "end_line": meta.get("end_line"),
                "relevance": round(1.0 - float(distance), 3),
                "content": doc,
            }
        )
    return {"query": query, "count": len(results), "results": results}


def fetch_github_tarball(repo, ref, dest, timeout=60):
    """Download a public GitHub repository at ``ref`` into ``dest`` (replacing it).

    Only regular files that ``is_servable`` accepts are written, so nothing
    else from the archive (symlinks, device files, paths escaping dest) can
    land on disk.
    """
    url = f"https://github.com/{repo}/tarball/{ref}"
    with urllib.request.urlopen(url, timeout=timeout) as response:
        data = response.read()
    written = 0
    staging = dest + ".new"
    _rmtree(staging)
    os.makedirs(staging, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:gz") as archive:
        for member in archive:
            if not member.isfile() or member.size > MAX_FILE_BYTES:
                continue
            rel = "/".join(member.name.split("/")[1:])  # drop the top-level directory
            if not rel or not is_servable(rel):
                continue
            target = os.path.join(staging, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            source = archive.extractfile(member)
            if source is None:
                continue
            with open(target, "wb") as out:
                out.write(source.read())
            written += 1
    _rmtree(dest)
    os.rename(staging, dest)
    debug_log(3, f"repo index: fetched {repo}@{ref}: {written} files")
    return written


def _rmtree(path):
    import shutil

    if os.path.isdir(path):
        shutil.rmtree(path)
