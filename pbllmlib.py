"""
PuzzleBoss LLM Library - Natural language query support via Google Gemini

This module provides LLM-powered natural language querying of hunt data.
It uses Google Gemini with function calling to interpret queries and
fetch relevant data. Also includes RAG support for wiki content.
"""

import threading
import fcntl
import os
import importlib.util

# Embedding model for wiki RAG (GEMINI_EMBEDDING_MODEL). The index and every
# query MUST use the same model (vectors from different models are not
# comparable): the indexer stamps the model into the collection metadata and
# search_wiki refuses to query a mismatched index. Helpers live in pblib so
# the indexer can use them without importing this module.
from pblib import debug_log, DEFAULT_EMBEDDING_MODEL, embedding_model_id  # noqa: F401
import pbrepolib

# Lazy-loaded modules (imported on first use to speed up worker startup)
genai = None
types = None
chromadb = None
Settings = None

# Check if optional dependencies are available WITHOUT importing them


def _spec_available(name):
    """find_spec, but False (not ModuleNotFoundError) when the parent package is
    missing entirely — e.g. "google.genai" on a box with no google-* packages."""
    try:
        return importlib.util.find_spec(name) is not None
    except ModuleNotFoundError:
        return False


GEMINI_AVAILABLE = _spec_available("google.genai")
CHROMADB_AVAILABLE = _spec_available("chromadb")

# Wiki indexer needs to be imported at startup (runs in background thread)
WIKI_INDEXER_AVAILABLE = False
index_wiki = None
load_wiki_config = None
try:
    from scripts.wiki_indexer import index_wiki, load_config as load_wiki_config

    WIKI_INDEXER_AVAILABLE = True
except ImportError:
    pass  # Silent - wiki indexing is optional

# Global ChromaDB client (lazy initialized)
_chroma_client = None
_wiki_collection = None


def _ensure_genai_imported():
    """Lazy import google-genai SDK on first use."""
    global genai, types
    if genai is None and GEMINI_AVAILABLE:
        try:
            from google import genai as _genai
            from google.genai import types as _types

            genai = _genai
            types = _types
            debug_log(3, "google-genai SDK loaded (lazy import)")
        except ImportError:
            debug_log(1, "google-genai import failed despite find_spec success")
            return False
    return genai is not None


def _ensure_chromadb_imported():
    """Lazy import chromadb on first use."""
    global chromadb, Settings
    if chromadb is None and CHROMADB_AVAILABLE:
        try:
            import chromadb as _chromadb
            from chromadb.config import Settings as _Settings

            chromadb = _chromadb
            Settings = _Settings
            debug_log(3, "ChromaDB loaded (lazy import)")
        except ImportError:
            debug_log(1, "chromadb import failed despite find_spec success")
            return False
    return chromadb is not None


def get_gemini_tools():
    """Define tools for Gemini function calling."""
    if not GEMINI_AVAILABLE or not _ensure_genai_imported():
        return []

    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="get_hunt_summary",
                    description="Get overall hunt status including total puzzles, solved count, open count, metas solved, breakdown by status, AND per-round summary with open/solved counts for each round. Use this to compare rounds.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT, properties={}, required=[]
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_round_status",
                    description="Get the status of all puzzles in a specific round. Returns puzzle names, statuses, answers, current solvers, lastact (last activity of any type), and lastsheetact (last sheet edit).",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "round_name": types.Schema(
                                type=types.Type.STRING,
                                description="The name of the round to query",
                            )
                        },
                        required=["round_name"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_open_puzzles_in_round",
                    description="Get only the open (unsolved) puzzles in a specific round.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "round_name": types.Schema(
                                type=types.Type.STRING,
                                description="The name of the round to query",
                            )
                        },
                        required=["round_name"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_puzzles_by_tag",
                    description="Get all puzzles that have a specific tag (like 'conundrum', 'logic', 'wordplay', etc).",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "tag_name": types.Schema(
                                type=types.Type.STRING,
                                description="The tag to search for",
                            )
                        },
                        required=["tag_name"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_solver_activity",
                    description="Get solver info by username. Returns: id, name, fullname, chat_uid, chat_name, currently_assigned_puzzle (the ONE puzzle they are working on right now), and puzzle_history (list of ALL puzzles they have ever worked on).",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "solver_name": types.Schema(
                                type=types.Type.STRING,
                                description="The username of the solver",
                            )
                        },
                        required=["solver_name"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_solver_by_id",
                    description="Get solver info by ID number. Returns: id, name, fullname, chat_uid, chat_name, currently_assigned_puzzle, and puzzle_history. Use this when you have a solver_id (e.g., from activity records) and need to find out who that solver is.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "solver_id": types.Schema(
                                type=types.Type.INTEGER,
                                description="The numeric ID of the solver",
                            )
                        },
                        required=["solver_id"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="search_puzzles",
                    description="Search for puzzles by name pattern.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "query": types.Schema(
                                type=types.Type.STRING,
                                description="The search query (partial name match)",
                            )
                        },
                        required=["query"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_puzzle_activity",
                    description="Get activity information for a specific puzzle. Returns lastact (last activity of any type including status changes, comments, assignments), lastsheetact (last sheet edit specifically), and xyzloc (physical location where puzzle is being worked on). Use this to check when a puzzle was last worked on or edited.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "puzzle_name": types.Schema(
                                type=types.Type.STRING,
                                description="The name of the puzzle",
                            )
                        },
                        required=["puzzle_name"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="get_all_data",
                    description="FALLBACK: Get complete hunt data including all rounds and all puzzles with full details. Puzzle fields include: name, status, answer, roundname, sheetcount (number of sheets in spreadsheet), cursolvers, xyzloc (physical location where puzzle is being worked on, e.g. room name or table), comments, ismeta, tags, drive_uri, drive_id, chat_channel_name, lastact (last activity of any type with solver_id, type, and time), lastsheetact (last sheet edit specifically with solver_id, type='revise', and time). Use this when other tools don't have the data needed.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT, properties={}, required=[]
                    ),
                ),
                types.FunctionDeclaration(
                    name="search_wiki",
                    description="Search the team wiki for information about puzzle-solving techniques, team resources, policies, historical knowledge, and general reference material. Use this for questions about 'how to solve X type puzzles', 'what tools do we have for Y', 'team policies', or any general knowledge questions.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "query": types.Schema(
                                type=types.Type.STRING,
                                description="The search query - describe what information you're looking for",
                            )
                        },
                        required=["query"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="search_repos",
                    description="Search the source code and documentation of the Puzzleboss software itself: the puzzleboss2 repository (Flask REST API and its swagger specs under swag/, PHP/Vue web UI under www/, BigJimmy bot, scripts, docs/) and, when present, the 'puzzcord' repository (the Discord bot: its commands and how it talks to the API and database). Administrators also get 'runbooks' (operations: deploys, scaling, the utility server, alerts, backups, troubleshooting). Use this whenever someone asks how to USE the tools (what a page, button, bot command or setting does), how to call or integrate with the API (endpoints, request and response fields, auth, examples), what a config key does, where something is implemented, or how the system is operated. NOT for hunt status or puzzle content. Returns snippets with repo, path and line numbers; call read_repo_file to read more of a file before answering. For API questions read the endpoint's swag/<name>.yaml and its handler in pbrest.py and give a concrete example request. Say which files you relied on.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "query": types.Schema(
                                type=types.Type.STRING,
                                description="What to look for, in natural language or as identifiers (function names, config keys, endpoint paths)",
                            ),
                            "repo": types.Schema(
                                type=types.Type.STRING,
                                description="Optional: restrict the search to one repository name, as seen in earlier results",
                            ),
                        },
                        required=["query"],
                    ),
                ),
                types.FunctionDeclaration(
                    name="read_repo_file",
                    description="Read a file from one of the repositories search_repos covers, with line numbers. Use after search_repos to read the surrounding code or the rest of a document. Returns at most 400 lines per call; pass start_line to continue.",
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "repo": types.Schema(
                                type=types.Type.STRING,
                                description="Repository name from a search result, e.g. 'puzzleboss2'",
                            ),
                            "path": types.Schema(
                                type=types.Type.STRING,
                                description="Repository-relative file path from a search result, e.g. 'pblib.py' or 'docs/OPERATIONS.md'",
                            ),
                            "start_line": types.Schema(
                                type=types.Type.INTEGER,
                                description="First line to return (default 1)",
                            ),
                        },
                        required=["repo", "path"],
                    ),
                ),
            ]
        )
    ]


# ============================================================================
# Tool Implementation Functions
# ============================================================================


def get_all_data(get_all_data_fn):
    """Get complete hunt data - use as fallback when specific tools aren't sufficient."""
    return get_all_data_fn()


def _init_wiki_search(chromadb_path, api_key):
    """Initialize ChromaDB client and collection for wiki search."""
    global _chroma_client, _wiki_collection

    if not CHROMADB_AVAILABLE or not _ensure_chromadb_imported():
        return None

    if _wiki_collection is not None:
        return _wiki_collection

    try:
        if not chromadb_path:
            debug_log(3, "WIKI_CHROMADB_PATH not configured")
            return None

        if not os.path.exists(chromadb_path):
            debug_log(
                3,
                f"ChromaDB path does not exist: {chromadb_path} - run wiki_indexer.py --full first",
            )
            return None

        # Check if ChromaDB has been initialized (look for chroma.sqlite3)
        chroma_db_file = os.path.join(chromadb_path, "chroma.sqlite3")
        if not os.path.exists(chroma_db_file):
            debug_log(
                3,
                f"ChromaDB not initialized at {chromadb_path} - run wiki_indexer.py --full first",
            )
            return None

        _chroma_client = chromadb.PersistentClient(
            path=chromadb_path, settings=Settings(anonymized_telemetry=False)
        )

        # Try to get existing collection
        try:
            _wiki_collection = _chroma_client.get_collection("wiki_pages")
            debug_log(
                3, f"Wiki collection loaded with {_wiki_collection.count()} documents"
            )
        except Exception:
            debug_log(
                3,
                "Wiki collection 'wiki_pages' not found - run wiki_indexer.py --full first",
            )
            return None

        return _wiki_collection

    except Exception as e:
        debug_log(2, f"Error initializing wiki search: {e}")
        return None


# Scoring for wiki search hits. Relevance comes from the embedding distance;
# priority and recency only reorder near-equal matches — they must never
# decide whether a page can be returned at all. The previous version applied
# a -0.8 penalty to pages older than 3 years and then dropped anything below
# 0.1, which on a 15-year-old team wiki (92% of pages >3y old, median 12.7y)
# excluded almost every page: with gemini-embedding-001 a strong match has
# cosine distance ~0.6, i.e. base_score ~0.4, so 0.4 - 0.8 was always dropped.
_WIKI_MIN_BASE_SCORE = 0.05  # distance > 0.95: essentially unrelated


def _score_wiki_hit(distance, metadata, now=None):
    """Return (final_score, keep) for one ChromaDB hit."""
    from datetime import datetime, timezone

    base_score = 1 - distance
    if base_score < _WIKI_MIN_BASE_SCORE:
        return base_score, False

    priority_boost = 0.15 if metadata.get("is_priority", False) else 0.0

    recency_boost = 0.0
    last_modified = metadata.get("last_modified", "")
    if last_modified:
        try:
            mod_date = datetime.fromisoformat(last_modified.replace("Z", "+00:00"))
            if mod_date.tzinfo is None:
                mod_date = mod_date.replace(tzinfo=timezone.utc)
            now = now or datetime.now(timezone.utc)
            days_old = (now - mod_date).days
            if days_old < 30:
                recency_boost = 0.10
            elif days_old < 365:
                recency_boost = 0.05
            elif days_old < 730:
                recency_boost = 0.0
            elif days_old < 1095:
                recency_boost = -0.05
            else:
                recency_boost = -0.10
        except Exception:
            pass

    return base_score + priority_boost + recency_boost, True


def search_wiki(query, chromadb_path, api_key, n_results=5, embedding_model=None):
    """Search the wiki for relevant content using semantic search.

    Results are boosted by:
    - Priority pages (marked in WIKI_PRIORITY_PAGES config)
    - Recency (more recently modified pages rank higher)
    """
    if not CHROMADB_AVAILABLE or not _ensure_chromadb_imported():
        return {
            "status": "error",
            "error": "Wiki search not available - chromadb not installed",
        }

    if not GEMINI_AVAILABLE or not _ensure_genai_imported():
        return {
            "status": "error",
            "error": "Wiki search not available - google-genai not installed",
        }

    collection = _init_wiki_search(chromadb_path, api_key)
    if collection is None:
        return {
            "status": "error",
            "error": "Wiki search not available - wiki has not been indexed yet",
            "results": [],
        }

    model_id = embedding_model_id(embedding_model)
    indexed_with = (collection.metadata or {}).get("embedding_model")
    if indexed_with and embedding_model_id(indexed_with) != model_id:
        debug_log(
            2,
            f"Wiki index was built with {indexed_with} but GEMINI_EMBEDDING_MODEL is "
            f"{model_id}; re-run scripts/wiki_indexer.py --full",
        )
        return {
            "status": "error",
            "error": (
                f"Wiki index was built with embedding model {indexed_with}, but "
                f"GEMINI_EMBEDDING_MODEL is now {model_id}. Re-index with "
                "scripts/wiki_indexer.py --full."
            ),
            "results": [],
        }

    try:
        # Create embedding for query using Gemini
        client = genai.Client(api_key=api_key)
        result = client.models.embed_content(model=model_id, contents=query)
        query_embedding = result.embeddings[0].values

        # Search ChromaDB - fetch more than needed for re-ranking
        results = collection.query(
            query_embeddings=[query_embedding],
            n_results=n_results * 3,  # Fetch extra for re-ranking
            include=["documents", "metadatas", "distances"],
        )

        # Format and score results
        wiki_results = []
        if results and results["documents"] and results["documents"][0]:
            for i, doc in enumerate(results["documents"][0]):
                metadata = results["metadatas"][0][i] if results["metadatas"] else {}
                distance = results["distances"][0][i] if results["distances"] else 1.0

                final_score, keep = _score_wiki_hit(distance, metadata)
                if not keep:
                    continue
                is_priority = bool(metadata.get("is_priority", False))
                last_modified = metadata.get("last_modified", "")

                wiki_results.append(
                    {
                        "title": metadata.get("title", "Unknown"),
                        "content": doc,
                        "relevance": round(final_score, 3),
                        "is_priority": is_priority,
                        "last_modified": last_modified,
                    }
                )

        # Sort by final score and take top n_results
        wiki_results.sort(key=lambda x: x["relevance"], reverse=True)
        wiki_results = wiki_results[:n_results]

        debug_log(4, f"Wiki search for '{query}' returned {len(wiki_results)} results")

        return {"query": query, "count": len(wiki_results), "results": wiki_results}

    except Exception as e:
        debug_log(2, f"Wiki search error: {e}")
        return {"status": "error", "error": str(e), "results": []}


# ----------------------------------------------------------------------------
# Repository search: the software's own code and docs (see pbrepolib)
# ----------------------------------------------------------------------------

APP_ROOT = os.path.dirname(os.path.abspath(__file__))
_repo_collection = None


def repo_sources(chromadb_path):
    """Every repository PuzzBot can search, whether or not it exists on disk.

    'runbooks' is restricted: it is only searched or read for a query the PHP
    tier has vouched for as coming from a puzztech user.
    """
    cache = os.path.join(chromadb_path or "/var/lib/puzzleboss/chromadb", "_repos")
    return [
        pbrepolib.Source(
            "puzzleboss2",
            APP_ROOT,
            "The Puzzleboss application: API, web UI, BigJimmy bot, scripts and docs",
        ),
        pbrepolib.Source(
            "runbooks",
            os.path.join(APP_ROOT, "infra-docs"),
            "Operations runbooks from the private infrastructure repository",
            restricted=True,
        ),
        pbrepolib.Source(
            "puzzcord",
            os.path.join(cache, "puzzcord"),
            "The puzzcord Discord bot (fetched only when REPO_INDEX_PUZZCORD_REF is set)",
        ),
    ]


def _embed_fn(api_key, embedding_model):
    """A list-of-strings -> list-of-vectors function bound to the Gemini client."""
    client = genai.Client(api_key=api_key)
    model_id = embedding_model_id(embedding_model)

    def embed(texts):
        texts = list(texts)
        try:
            result = client.models.embed_content(model=model_id, contents=texts)
            vectors = [e.values for e in result.embeddings]
            if len(vectors) == len(texts):
                return vectors
        except Exception as e:
            if len(texts) == 1:
                raise
            debug_log(3, f"Batch embedding failed ({e}); embedding one at a time")
        # Some embedding models take one input per request.
        return [
            client.models.embed_content(model=model_id, contents=t).embeddings[0].values
            for t in texts
        ]

    return embed


def _get_repo_collection(chromadb_path):
    """The repository collection, or None if it has not been built yet."""
    global _chroma_client, _repo_collection
    if _repo_collection is not None:
        return _repo_collection
    if not chromadb_path or not os.path.exists(
        os.path.join(chromadb_path, "chroma.sqlite3")
    ):
        return None
    try:
        if _chroma_client is None:
            _chroma_client = chromadb.PersistentClient(
                path=chromadb_path, settings=Settings(anonymized_telemetry=False)
            )
        _repo_collection = _chroma_client.get_collection(pbrepolib.REPO_COLLECTION)
    except Exception:
        return None
    return _repo_collection


def search_repos(
    query,
    chromadb_path,
    api_key,
    repo=None,
    embedding_model=None,
    allow_restricted=False,
):
    """Search the software's code and docs (and, when allowed, the runbooks)."""
    global _repo_collection
    if not CHROMADB_AVAILABLE or not _ensure_chromadb_imported():
        return {
            "status": "error",
            "error": "Repository search not available - chromadb not installed",
        }
    if not GEMINI_AVAILABLE or not _ensure_genai_imported():
        return {
            "status": "error",
            "error": "Repository search not available - google-genai not installed",
        }

    sources = pbrepolib.visible_sources(repo_sources(chromadb_path), allow_restricted)
    not_ready = {
        "status": "error",
        "error": (
            "Repository search is not available - the index has not been built yet. "
            "read_repo_file still works if you know the path "
            f"(repositories: {', '.join(s.name for s in sources)})."
        ),
        "results": [],
    }
    # A collection handle goes stale when another worker rebuilds the index,
    # so on a failure drop it and try once more with a fresh one.
    for attempt in (1, 2):
        collection = _get_repo_collection(chromadb_path)
        if collection is None:
            return not_ready
        try:
            indexed_with = (collection.metadata or {}).get("embedding_model")
            if indexed_with and indexed_with != embedding_model_id(embedding_model):
                return {
                    "status": "error",
                    "error": (
                        f"Repository index was built with {indexed_with} but "
                        f"GEMINI_EMBEDDING_MODEL is now {embedding_model_id(embedding_model)}; "
                        "it is rebuilt at the next API start."
                    ),
                    "results": [],
                }
            return pbrepolib.search(
                collection,
                _embed_fn(api_key, embedding_model),
                query,
                sources,
                repo=repo,
            )
        except Exception as e:
            _repo_collection = None
            if attempt == 2:
                debug_log(2, f"Repository search error: {e}")
                return {"status": "error", "error": str(e), "results": []}


def read_repo_file(repo, path, chromadb_path, start_line=1, allow_restricted=False):
    """Read a file from a repository this caller may see."""
    sources = pbrepolib.visible_sources(repo_sources(chromadb_path), allow_restricted)
    return pbrepolib.read_file(sources, repo, path, start_line=start_line)


def get_hunt_summary(get_all_data_fn):
    """Get overall hunt status summary including per-round breakdown."""
    data = get_all_data_fn()
    rounds = data.get("rounds", [])

    total_puzzles = 0
    solved_puzzles = 0
    open_puzzles = 0
    metas_solved = 0
    metas_total = 0
    puzzles_by_status = {}
    rounds_summary = []

    for rnd in rounds:
        round_total = 0
        round_solved = 0
        round_open = 0

        for puzzle in rnd.get("puzzles", []):
            total_puzzles += 1
            round_total += 1
            status = puzzle.get("status", "Unknown")
            puzzles_by_status[status] = puzzles_by_status.get(status, 0) + 1

            if status == "Solved":
                solved_puzzles += 1
                round_solved += 1
            elif status != "[hidden]" and status != "Unnecessary":
                open_puzzles += 1
                round_open += 1

            if puzzle.get("ismeta"):
                metas_total += 1
                if status == "Solved":
                    metas_solved += 1

        rounds_summary.append(
            {
                "name": rnd.get("name"),
                "total_puzzles": round_total,
                "solved_puzzles": round_solved,
                "open_puzzles": round_open,
            }
        )

    return {
        "total_rounds": len(rounds),
        "total_puzzles": total_puzzles,
        "solved_puzzles": solved_puzzles,
        "open_puzzles": open_puzzles,
        "metas_solved": metas_solved,
        "metas_total": metas_total,
        "puzzles_by_status": puzzles_by_status,
        "rounds": rounds_summary,
    }


def get_round_status(round_name, get_all_data_fn):
    """Get status of puzzles in a specific round."""
    data = get_all_data_fn()

    for rnd in data.get("rounds", []):
        if rnd.get("name", "").lower() == round_name.lower():
            puzzles = []
            for puzzle in rnd.get("puzzles", []):
                puzzles.append(
                    {
                        "name": puzzle.get("name"),
                        "status": puzzle.get("status"),
                        "answer": puzzle.get("answer"),
                        "ismeta": puzzle.get("ismeta"),
                        "cursolvers": puzzle.get("cursolvers"),
                        "tags": puzzle.get("tags"),
                        "lastact": puzzle.get("lastact"),  # Last activity of any type
                        "lastsheetact": puzzle.get(
                            "lastsheetact"
                        ),  # Last sheet edit specifically
                    }
                )
            return {
                "round_name": rnd.get("name"),
                "round_status": rnd.get("status"),
                "puzzle_count": len(puzzles),
                "puzzles": puzzles,
            }

    return {"status": "error", "error": f"Round '{round_name}' not found"}


def get_open_puzzles_in_round(round_name, get_all_data_fn):
    """Get open (unsolved) puzzles in a specific round."""
    round_data = get_round_status(round_name, get_all_data_fn)
    if "error" in round_data:
        return round_data

    open_puzzles = [
        p
        for p in round_data["puzzles"]
        if p["status"] not in ["Solved", "[hidden]", "Unnecessary"]
    ]

    return {
        "round_name": round_data["round_name"],
        "open_count": len(open_puzzles),
        "open_puzzles": open_puzzles,
    }


def get_puzzles_by_tag(tag_name, get_tag_id_by_name_fn, get_puzzles_by_tag_id_fn):
    """Get all puzzles with a specific tag using injected functions from pbrest.py."""
    # Find tag ID
    tag_id = get_tag_id_by_name_fn(tag_name)
    if tag_id is None:
        return {
            "status": "error",
            "error": f"Tag '{tag_name}' not found",
            "puzzles": [],
        }

    # Get puzzles with this tag
    puzzles = get_puzzles_by_tag_id_fn(tag_id)

    return {
        "tag": tag_name,
        "count": len(puzzles),
        "puzzles": [
            {
                "name": p["name"],
                "status": p["status"],
                "answer": p["answer"],
                "roundname": p["roundname"],
                "tags": p["tags"],
            }
            for p in puzzles
        ],
    }


def _format_solver_result(solver):
    """Helper to format solver data consistently."""
    puzzles_worked = solver.get("puzzles", "") or ""
    current_puzzle = solver.get("puzz", "")

    return {
        "id": solver.get("id"),
        "name": solver.get("name"),
        "fullname": solver.get("fullname"),
        "chat_uid": solver.get("chat_uid"),
        "chat_name": solver.get("chat_name"),
        # The ONE puzzle they are actively assigned to right now (or null if none)
        "currently_assigned_puzzle": current_puzzle if current_puzzle else None,
        # Historical list of ALL puzzles they have ever worked on
        "puzzle_history": [p.strip() for p in puzzles_worked.split(",") if p.strip()],
        "total_puzzles_in_history": len(
            [p for p in puzzles_worked.split(",") if p.strip()]
        ),
    }


def get_solver_activity(solver_name, cursor):
    """Get solver's info and puzzle history by username."""
    cursor.execute(
        "SELECT * FROM solver_view WHERE LOWER(name) = LOWER(%s)", (solver_name,)
    )
    solver = cursor.fetchone()
    if not solver:
        return {"status": "error", "error": f"Solver '{solver_name}' not found"}

    return _format_solver_result(solver)


def get_solver_by_id(solver_id, get_one_solver_fn):
    """Get solver's info and puzzle history by ID using pbrest function."""
    try:
        result = get_one_solver_fn(solver_id)
        solver = result.get("solver")
        if not solver:
            return {"status": "error", "error": f"Solver with ID {solver_id} not found"}
        return _format_solver_result(solver)
    except Exception:
        return {"status": "error", "error": f"Solver with ID {solver_id} not found"}


def search_puzzles(query, cursor):
    """Search puzzles by name pattern."""
    cursor.execute(
        "SELECT name, status, answer, roundname, tags, cursolvers FROM puzzle_view WHERE LOWER(name) LIKE LOWER(%s)",
        (f"%{query}%",),
    )
    puzzles = cursor.fetchall()

    return {"query": query, "count": len(puzzles), "puzzles": list(puzzles)}


def get_puzzle_activity(
    puzzle_name, get_puzzle_id_by_name_fn, get_one_puzzle_fn, get_last_sheet_activity_fn
):
    """Get activity information for a specific puzzle using injected functions from pbrest.py."""
    # Find puzzle ID by name
    puzzle_id = get_puzzle_id_by_name_fn(puzzle_name)
    if not puzzle_id:
        return {"status": "error", "error": f"Puzzle '{puzzle_name}' not found"}

    # Get full puzzle info (includes lastact)
    puzzle_data = get_one_puzzle_fn(puzzle_id)
    puzzle = puzzle_data["puzzle"]
    lastact = puzzle_data.get("lastact")

    # Get lastsheetact separately (not included in get_one_puzzle)
    lastsheetact = get_last_sheet_activity_fn(puzzle_id)

    return {
        "puzzle_name": puzzle["name"],
        "round_name": puzzle["roundname"],
        "status": puzzle["status"],
        "lastact": lastact,  # Last activity of any type (status change, comment, assignment, etc.)
        "lastsheetact": lastsheetact,  # Last sheet edit (revise type activity)
        "cursolvers": puzzle["cursolvers"],
        "xyzloc": puzzle["xyzloc"],  # Physical location where puzzle is being worked on
    }


def execute_tool(
    tool_name,
    tool_args,
    get_all_data_fn,
    cursor,
    get_last_sheet_activity_fn=None,
    get_puzzle_id_by_name_fn=None,
    get_one_puzzle_fn=None,
    get_one_solver_fn=None,
    get_tag_id_by_name_fn=None,
    get_puzzles_by_tag_id_fn=None,
    wiki_chromadb_path=None,
    api_key=None,
    embedding_model=None,
    allow_restricted=False,
):
    """Execute an LLM tool and return the result."""
    if tool_name == "get_hunt_summary":
        return get_hunt_summary(get_all_data_fn)
    elif tool_name == "get_round_status":
        return get_round_status(tool_args.get("round_name", ""), get_all_data_fn)
    elif tool_name == "get_open_puzzles_in_round":
        return get_open_puzzles_in_round(
            tool_args.get("round_name", ""), get_all_data_fn
        )
    elif tool_name == "get_puzzles_by_tag":
        return get_puzzles_by_tag(
            tool_args.get("tag_name", ""),
            get_tag_id_by_name_fn,
            get_puzzles_by_tag_id_fn,
        )
    elif tool_name == "get_solver_activity":
        return get_solver_activity(tool_args.get("solver_name", ""), cursor)
    elif tool_name == "get_solver_by_id":
        return get_solver_by_id(tool_args.get("solver_id", 0), get_one_solver_fn)
    elif tool_name == "search_puzzles":
        return search_puzzles(tool_args.get("query", ""), cursor)
    elif tool_name == "get_puzzle_activity":
        return get_puzzle_activity(
            tool_args.get("puzzle_name", ""),
            get_puzzle_id_by_name_fn,
            get_one_puzzle_fn,
            get_last_sheet_activity_fn,
        )
    elif tool_name == "get_all_data":
        return get_all_data(get_all_data_fn)
    elif tool_name == "search_wiki":
        return search_wiki(
            tool_args.get("query", ""),
            wiki_chromadb_path,
            api_key,
            embedding_model=embedding_model,
        )
    elif tool_name == "search_repos":
        return search_repos(
            tool_args.get("query", ""),
            wiki_chromadb_path,
            api_key,
            repo=tool_args.get("repo") or None,
            embedding_model=embedding_model,
            allow_restricted=allow_restricted,
        )
    elif tool_name == "read_repo_file":
        return read_repo_file(
            tool_args.get("repo", ""),
            tool_args.get("path", ""),
            wiki_chromadb_path,
            start_line=tool_args.get("start_line") or 1,
            allow_restricted=allow_restricted,
        )
    else:
        return {"status": "error", "error": f"Unknown tool: {tool_name}"}


# ============================================================================
# Main Query Processing
# ============================================================================


# Conversation history is held by the caller (the PuzzBot page keeps it in the
# browser) and sent with each query, so the API stays stateless. Only the text
# of earlier turns is carried: tool results are not, so a follow-up question
# re-reads live hunt data instead of trusting a stale answer.
MAX_HISTORY_MESSAGES = 20
MAX_HISTORY_MESSAGE_CHARS = 4000

_HISTORY_ROLES = {"user": "user", "assistant": "model", "model": "model"}


# How much the model reasons before answering (GEMINI_THINKING_LEVEL). "low" is
# what Google recommends for chat with simple tool calls and is accepted by
# every current model; the models' own defaults range from minimal
# (Flash-Lite) to high (Gemini 4), which is slow for a chat box.
DEFAULT_THINKING_LEVEL = "low"
THINKING_LEVELS = ("minimal", "low", "medium", "high", "xhigh")


def resolve_thinking_level(value):
    """Config value -> level to send, or None to leave the model's default.

    Unset (None) means DEFAULT_THINKING_LEVEL. "default" or a blank value
    sends nothing. Anything unrecognised falls back to the default with a
    warning rather than failing every query on a typo.
    """
    if value is None:
        return DEFAULT_THINKING_LEVEL
    level = str(value).strip().lower()
    if level in ("", "default"):
        return None
    if level not in THINKING_LEVELS:
        debug_log(
            2,
            f"GEMINI_THINKING_LEVEL '{value}' is not one of {', '.join(THINKING_LEVELS)} "
            f"or 'default'; using {DEFAULT_THINKING_LEVEL}",
        )
        return DEFAULT_THINKING_LEVEL
    return level


def with_api_reference(system_instruction, domain):
    """Tell the model where the interactive API reference lives.

    The Swagger page is served at /apidocs/ on the site's own domain
    (DOMAINNAME in the config table), so the link is built here rather than
    kept in each deployment's system prompt. Nothing is added when the domain
    is unknown or the prompt already mentions /apidocs.
    """
    domain = str(domain or "").strip().strip("/")
    if not system_instruction or not domain or "/apidocs" in system_instruction:
        return system_instruction
    if not domain.startswith(("http://", "https://")):
        domain = "https://" + domain
    return (
        system_instruction.rstrip()
        + "\n\nWhen a question is about the API, end your answer with a link to the "
        "interactive API reference (Swagger), where every endpoint can be browsed "
        f"and tried: {domain}/apidocs/"
    )


def normalize_history(history):
    """Validate caller-supplied conversation history.

    Takes a list of {"role": "user" | "assistant", "text": str} in order and
    returns [(gemini_role, text), ...]: blank messages dropped, each text
    capped, only the most recent MAX_HISTORY_MESSAGES kept, and starting on a
    user turn. Raises ValueError if the shape is wrong.
    """
    if history is None:
        return []
    if not isinstance(history, list):
        raise ValueError("'history' must be a list")

    turns = []
    for item in history:
        if not isinstance(item, dict):
            raise ValueError("each history entry must be an object")
        role = _HISTORY_ROLES.get(item.get("role"))
        text = item.get("text")
        if role is None or not isinstance(text, str):
            raise ValueError(
                "each history entry needs a role of 'user' or 'assistant' and a text string"
            )
        text = text.strip()
        if text:
            turns.append((role, text[:MAX_HISTORY_MESSAGE_CHARS]))

    turns = turns[-MAX_HISTORY_MESSAGES:]
    while turns and turns[0][0] != "user":
        turns.pop(0)
    return turns


def process_query(
    query_text,
    api_key,
    system_instruction,
    model,
    get_all_data_fn,
    cursor,
    user_id="unknown",
    get_last_sheet_activity_fn=None,
    get_puzzle_id_by_name_fn=None,
    get_one_puzzle_fn=None,
    get_one_solver_fn=None,
    get_tag_id_by_name_fn=None,
    get_puzzles_by_tag_id_fn=None,
    wiki_chromadb_path=None,
    embedding_model=None,
    history=None,
    thinking_level=None,
    allow_restricted=False,
):
    """
    Process a natural language query using Google Gemini.

    Args:
        query_text: The natural language query
        api_key: Google Gemini API key
        system_instruction: System prompt for the LLM (required)
        model: Gemini model name (e.g. "gemini-2.0-flash-exp")
        get_all_data_fn: Function that returns all hunt data (rounds/puzzles)
        cursor: Database cursor for direct queries
        user_id: ID of the user making the query (for logging)
        get_last_sheet_activity_fn: Function to get last sheet activity for a puzzle (from pbrest.py)
        get_puzzle_id_by_name_fn: Function to get puzzle ID by name (from pbrest.py)
        get_one_puzzle_fn: Function to get full puzzle info by ID (from pbrest.py)
        get_one_solver_fn: Function to get solver info by ID (from pbrest.py)
        get_tag_id_by_name_fn: Function to get tag ID by name (from pbrest.py)
        get_puzzles_by_tag_id_fn: Function to get puzzles by tag ID (from pbrest.py)
        wiki_chromadb_path: Path to ChromaDB storage for wiki RAG
        history: Earlier turns of this conversation, as returned by
            normalize_history(); None or empty for a one-off question
        thinking_level: Raw GEMINI_THINKING_LEVEL config value (see
            resolve_thinking_level); None means the default, "low"
        allow_restricted: True only when the caller is vouched for as a
            puzztech user; lets the repository tools see restricted sources
            (the operations runbooks)

    Returns:
        dict with 'status', 'response', and 'user_id'
    """
    if not GEMINI_AVAILABLE or not _ensure_genai_imported():
        return {"status": "error", "error": "Google Generative AI SDK not installed"}

    if not api_key:
        return {"status": "error", "error": "GEMINI_API_KEY not configured"}

    if not system_instruction:
        return {"status": "error", "error": "GEMINI_SYSTEM_INSTRUCTION not configured"}

    if not model:
        return {"status": "error", "error": "GEMINI_MODEL not configured"}

    debug_log(3, f"LLM query from user {user_id}: {query_text[:100]}")

    try:
        # Prepend user context to query so LLM knows who is asking
        contextualized_query = (
            f"[The user asking this question is: {user_id}]\n\n{query_text}"
        )

        # Create Gemini client
        client = genai.Client(api_key=api_key)

        # Create config with tools
        config_args = {
            "system_instruction": system_instruction,
            "tools": get_gemini_tools(),
        }
        level = resolve_thinking_level(thinking_level)
        if level:
            config_args["thinking_config"] = types.ThinkingConfig(thinking_level=level)
        config = types.GenerateContentConfig(**config_args)

        # Start the chat, seeded with the earlier turns if the caller sent any
        prior_turns = [
            types.Content(role=role, parts=[types.Part(text=text)])
            for role, text in (history or [])
        ]
        chat = client.chats.create(model=model, config=config, history=prior_turns)

        response = chat.send_message(contextualized_query)

        # Handle function calling loop
        max_iterations = 10
        iteration = 0
        while iteration < max_iterations:
            iteration += 1

            # Check if there are function calls to handle
            function_calls = []
            if (
                response.candidates
                and response.candidates[0].content
                and response.candidates[0].content.parts
            ):
                for part in response.candidates[0].content.parts:
                    if (
                        hasattr(part, "function_call")
                        and part.function_call
                        and part.function_call.name
                    ):
                        function_calls.append(part)

            if not function_calls:
                break

            # Execute function calls and collect results
            function_responses = []
            for part in function_calls:
                fc = part.function_call
                tool_name = fc.name
                tool_args = dict(fc.args) if fc.args else {}

                debug_log(4, f"LLM calling tool: {tool_name} with {tool_args}")
                result = execute_tool(
                    tool_name,
                    tool_args,
                    get_all_data_fn,
                    cursor,
                    get_last_sheet_activity_fn,
                    get_puzzle_id_by_name_fn,
                    get_one_puzzle_fn,
                    get_one_solver_fn,
                    get_tag_id_by_name_fn,
                    get_puzzles_by_tag_id_fn,
                    wiki_chromadb_path,
                    api_key,
                    embedding_model=embedding_model,
                    allow_restricted=allow_restricted,
                )

                function_responses.append(
                    types.Part.from_function_response(
                        name=tool_name, response={"result": result}
                    )
                )

            # Send function results back to model
            response = chat.send_message(function_responses)

        # Extract final text response
        final_response = ""
        if (
            response.candidates
            and response.candidates[0].content
            and response.candidates[0].content.parts
        ):
            for part in response.candidates[0].content.parts:
                if hasattr(part, "text") and part.text:
                    final_response += part.text

        debug_log(4, f"LLM response: {final_response[:200]}")

        return {"status": "ok", "response": final_response, "user_id": user_id}

    except Exception as e:
        debug_log(1, f"LLM query error: {str(e)}")
        return {"status": "error", "error": str(e)}


def index_repos(config):
    """Rebuild the repository index (see pbrepolib). Returns the chunk count.

    Config keys: REPO_INDEX_ENABLED (default true) and REPO_INDEX_PUZZCORD_REF
    (a branch, tag or commit of dannybd/puzzcord to fetch and include; blank,
    the default, leaves puzzcord out).
    """
    if str(config.get("REPO_INDEX_ENABLED", "true")).strip().lower() in (
        "false",
        "0",
        "no",
    ):
        debug_log(3, "REPO_INDEX_ENABLED is false - skipping repository index")
        return 0
    api_key = config.get("GEMINI_API_KEY", "")
    if not api_key:
        debug_log(3, "GEMINI_API_KEY not configured - skipping repository index")
        return 0
    if not (
        CHROMADB_AVAILABLE
        and _ensure_chromadb_imported()
        and GEMINI_AVAILABLE
        and _ensure_genai_imported()
    ):
        return 0

    chromadb_path = config.get("WIKI_CHROMADB_PATH", "/var/lib/puzzleboss/chromadb")
    sources = repo_sources(chromadb_path)

    puzzcord_ref = str(config.get("REPO_INDEX_PUZZCORD_REF") or "").strip()
    puzzcord = next(s for s in sources if s.name == "puzzcord")
    if puzzcord_ref:
        try:
            pbrepolib.fetch_github_tarball(
                "dannybd/puzzcord", puzzcord_ref, puzzcord.root
            )
        except Exception as e:
            debug_log(
                2,
                f"Could not fetch puzzcord@{puzzcord_ref} for the repository index: {e}",
            )
    else:
        pbrepolib._rmtree(puzzcord.root)

    os.makedirs(chromadb_path, exist_ok=True)
    client = chromadb.PersistentClient(
        path=chromadb_path, settings=Settings(anonymized_telemetry=False)
    )
    embedding_model = config.get("GEMINI_EMBEDDING_MODEL")
    return pbrepolib.build_index(
        client,
        sources,
        _embed_fn(api_key, embedding_model),
        embedding_model_id(embedding_model),
    )


def _run_wiki_index_background():
    """Build the wiki and repository indexes in a background thread at startup.

    Uses a file lock so only one gunicorn worker does the work.
    """
    if not WIKI_INDEXER_AVAILABLE:
        return

    try:
        wiki_config = load_wiki_config()
        wiki_url = wiki_config.get("WIKI_URL", "")
        chromadb_path = wiki_config.get(
            "WIKI_CHROMADB_PATH", "/var/lib/puzzleboss/chromadb"
        )

        # Use a lock file to ensure only one worker indexes at a time
        lock_file_path = os.path.join(chromadb_path, ".wiki_index.lock")

        # Ensure directory exists
        os.makedirs(chromadb_path, exist_ok=True)

        try:
            lock_file = open(lock_file_path, "w")
            # Try to acquire exclusive lock (non-blocking)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (IOError, OSError):
            debug_log(4, "Another worker is already indexing - skipping")
            return

        try:
            if wiki_url:
                debug_log(3, "Starting background wiki full reindex (acquired lock)...")
                success = index_wiki(wiki_config, full_reindex=True)
                if success:
                    debug_log(3, "Background wiki index completed successfully")
                else:
                    debug_log(2, "Background wiki index failed")
            else:
                debug_log(3, "WIKI_URL not configured - skipping wiki index")

            # The repository index does not depend on the wiki; a failure in
            # either must not stop the other.
            try:
                count = index_repos(wiki_config)
                if count:
                    debug_log(
                        3, f"Background repository index completed ({count} chunks)"
                    )
            except Exception as e:
                debug_log(2, f"Background repository index error: {e}")
        finally:
            # Release lock
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            lock_file.close()

    except Exception as e:
        debug_log(2, f"Background index error: {e}")


# Start wiki indexing in background thread (non-blocking)
if WIKI_INDEXER_AVAILABLE:
    wiki_thread = threading.Thread(target=_run_wiki_index_background, daemon=True)
    wiki_thread.start()
