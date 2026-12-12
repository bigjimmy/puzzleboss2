"""Pages load their scripts from this server, not from a CDN.

The board is useless if Vue fails to load, and during a hunt the network and
third parties are exactly what cannot be relied on. A floating CDN URL such as
vue@3 also ships whatever was released that morning. Libraries are vendored
under www/ instead; this test keeps a remote script from creeping back in.

It also keeps every module importing Vue from the SAME path: two different
URLs are two Vue instances, and refs made by one are not reactive in the other.
"""
import glob
import os
import re

WWW = os.path.join(os.path.dirname(__file__), "..", "www")
VENDORED = re.compile(r"(\.min\.js|vue\.(esm-browser|global)\.prod\.js)$")

REMOTE_SCRIPT = re.compile(
    r"""<script[^>]*\bsrc\s*=\s*["'](?:https?:)?//"""       # <script src="https://...">
    r"""|\bfrom\s+["']https?://"""                           # import ... from 'https://...'
    r"""|\bimport\s*\(\s*["']https?://"""                    # import('https://...')
    r"""|<link[^>]*\bhref\s*=\s*["'](?:https?:)?//[^"']*\.css""",  # remote stylesheet
    re.IGNORECASE,
)
VUE_IMPORT = re.compile(r"""\bfrom\s+["']([^"']*vue[^"']*)["']""")


def _sources():
    for path in sorted(glob.glob(os.path.join(WWW, "*.php")) + glob.glob(os.path.join(WWW, "*.js"))):
        if not VENDORED.search(path):
            with open(path, encoding="utf-8") as fh:
                yield os.path.basename(path), fh.read()


def test_no_script_or_stylesheet_is_loaded_from_another_host():
    offenders = [
        f"{name}:{text.count(chr(10), 0, m.start()) + 1}: {m.group(0)[:60]}"
        for name, text in _sources()
        for m in REMOTE_SCRIPT.finditer(text)
    ]
    assert not offenders, "remote scripts/styles found:\n" + "\n".join(offenders)


def test_every_module_imports_the_same_vue():
    paths = {m.group(1) for _, text in _sources() for m in VUE_IMPORT.finditer(text)}
    assert paths == {"./vue.esm-browser.prod.js"}, paths


def test_vendored_vue_files_are_present_and_the_same_release():
    versions = set()
    for name in ("vue.esm-browser.prod.js", "vue.global.prod.js"):
        with open(os.path.join(WWW, name), encoding="utf-8") as fh:
            head = fh.read(200)
        match = re.search(r"vue v(\d+\.\d+\.\d+)", head)
        assert match, f"{name} has no version banner"
        versions.add(match.group(1))
    assert len(versions) == 1, versions
