"""Shared test helpers and global test setup.

conftest.py is imported by pytest before any test module is collected, so the
MySQLdb mock below is in place before test modules do `import pblib`. The unit
test suite runs on a bare runner (no mysqlclient — see the CI note below),
and pblib calls refresh_config() at import time, which imports
MySQLdb and reads the config table. Mocking MySQLdb here lets any test module
`import pblib` / `import pbcachelib` directly without its own boilerplate.

The mock is guarded: test modules that set up their own MySQLdb mock (e.g.
test_bigjimmybot, test_rate_limiter, test_pblib_id_types) check
`if 'MySQLdb' not in sys.modules` first, so this does not interfere with them.

CI installs pytest, pyyaml and the Flask trio (flask, flask_restful, flasgger)
— pure-Python wheels. The Flask packages are there so test_backup_archives can
import pbrest and exercise real routes through Flask's test client; that file
stubs flask_mysqldb itself. Everything awkward to build (mysqlclient) or
credential-bound (the Google and AWS SDKs) is still absent and must be mocked
by the test that needs it.
"""

import json
import os
import sys
from unittest.mock import MagicMock

# Make the project root importable (pblib, pbcachelib, etc.).
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

if "MySQLdb" not in sys.modules:
    _mock_mysqldb = MagicMock()
    _mock_cursor = MagicMock()
    # refresh_config() reads (key, val) rows from the config table.
    _mock_cursor.fetchall.return_value = [
        ("LOGLEVEL", "0"),
    ]
    _mock_conn = MagicMock()
    _mock_conn.cursor.return_value = _mock_cursor
    _mock_mysqldb.connect.return_value = _mock_conn
    _mock_mysqldb.cursors = MagicMock()
    sys.modules["MySQLdb"] = _mock_mysqldb
    sys.modules["MySQLdb.cursors"] = _mock_mysqldb.cursors


# puzzleboss.yaml is gitignored and absent from the CI checkout, but pblib's
# import-time refresh_config() reads it (and sys.exit(255)s on failure). Provide
# a minimal yaml on disk for the test session if it's missing, so test modules
# can `import pblib` directly. Created next to the project root that pblib's
# open("puzzleboss.yaml") resolves against (the test process cwd).
_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_YAML_PATH = os.path.join(_PROJECT_ROOT, "puzzleboss.yaml")
if not os.path.exists(_YAML_PATH):
    try:
        with open(_YAML_PATH, "w") as _f:
            _f.write(
                "MYSQL:\n  HOST: localhost\n  USERNAME: test\n"
                "  PASSWORD: test\n  DATABASE: test\n"
            )
    except OSError:
        pass  # read-only checkout; tests that need it mock open() themselves


def load_fixture(filename):
    """Load a JSON fixture file."""
    fixture_path = os.path.join(os.path.dirname(__file__), "fixtures", filename)
    with open(fixture_path) as f:
        return json.load(f)


# --- pbrest fixtures (shared by every test that drives real routes) ---------
#
# Importing pbrest pulls in flask_mysqldb and, through pbgooglelib, the Google
# client stack. CI installs neither. Stub whatever is absent BEFORE the import,
# here, so no test file depends on another having done it first.

import importlib
import types
from unittest.mock import patch

import pytest

_PBREST_STUBS = (
    "googleapiclient",
    "googleapiclient.discovery",
    "googleapiclient.errors",
    "google.auth",
    "google.auth.transport",
    "google.auth.transport.requests",
    "google.oauth2",
    "google.oauth2.service_account",
    "google_auth_httplib2",
    "httplib2",
    "boto3",
)


@pytest.fixture(scope="session")
def pbrest():
    """The real pbrest module with its un-installable dependencies stubbed."""
    added = []
    if "flask_mysqldb" not in sys.modules:
        fake = types.ModuleType("flask_mysqldb")

        class _MySQL:
            def __init__(self, app=None):
                self.connection = MagicMock()

        fake.MySQL = _MySQL
        sys.modules["flask_mysqldb"] = fake
        added.append("flask_mysqldb")
    for name in _PBREST_STUBS:
        if name in sys.modules:
            continue
        try:
            importlib.import_module(name)
        except ImportError:
            sys.modules[name] = MagicMock()
            added.append(name)
    import pbrest as _pbrest

    yield _pbrest
    for name in added:
        sys.modules.pop(name, None)


@pytest.fixture
def client(pbrest):
    """Flask test client; the per-request config refresh (a DB read) is off."""
    pbrest.app.config["TESTING"] = True
    with patch.object(pbrest, "maybe_refresh_config", lambda: None):
        with pbrest.app.test_client() as c:
            yield c
