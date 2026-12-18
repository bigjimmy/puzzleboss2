#!/usr/bin/env python3
"""
Style snapshot: screenshot every page and dump its computed styles.

Built for stylesheet refactors and theme work, where the question is "did the
rendered result change, and only where I meant it to?". Runs inside the app
container against a freshly reset hunt:

    docker exec puzzleboss-app python3 /app/scripts/style_snapshot.py \
        --allow-destructive --out /tmp/style-snapshot
    docker cp puzzleboss-app:/tmp/style-snapshot ./style-snapshot

It seeds a fixed set of rounds, puzzles, tags, comments and hints, so two runs
produce the same DOM, then for every page writes:

    <name>.png   full-page screenshot
    <name>.json  computed styles of every element, keyed by its DOM position
                 (tag and child index, never class names, so renaming a class
                 does not shift the keys)

Compare two runs with scripts/style_snapshot_diff.py.

--scheme dark renders the dark theme (theme mode 'on'); light pins it 'off'.
"""

import argparse
import json
import os
import sys
import time

import requests
from playwright.sync_api import sync_playwright

from test_helpers import BASE_URL, API_URL, reset_hunt

USER = "testuser"

# Computed properties worth comparing. Sizes that depend on content (width,
# height) are left out: timestamps and counters change between runs.
PROPS = [
    "color",
    "background-color",
    "background-image",
    "border-top-color",
    "border-right-color",
    "border-bottom-color",
    "border-left-color",
    "border-top-width",
    "border-right-width",
    "border-bottom-width",
    "border-left-width",
    "border-top-style",
    "border-right-style",
    "border-bottom-style",
    "border-left-style",
    "border-top-left-radius",
    "border-top-right-radius",
    "border-bottom-left-radius",
    "border-bottom-right-radius",
    "border-collapse",
    "outline-color",
    "outline-style",
    "outline-width",
    "box-shadow",
    "opacity",
    "font-family",
    "font-size",
    "font-weight",
    "font-style",
    "line-height",
    "letter-spacing",
    "text-transform",
    "text-decoration-line",
    "text-decoration-style",
    "text-align",
    "vertical-align",
    "white-space",
    "word-break",
    "text-overflow",
    "padding-top",
    "padding-right",
    "padding-bottom",
    "padding-left",
    "margin-top",
    "margin-right",
    "margin-bottom",
    "margin-left",
    "display",
    "position",
    "box-sizing",
    "z-index",
    "flex-direction",
    "flex-wrap",
    "flex-grow",
    "flex-shrink",
    "flex-basis",
    "align-items",
    "align-self",
    "justify-content",
    "justify-items",
    "row-gap",
    "column-gap",
    "grid-template-columns",
    "min-width",
    "max-width",
    "min-height",
    "max-height",
    "overflow-x",
    "overflow-y",
    "cursor",
    "user-select",
    "resize",
    "transform",
    "animation-name",
    "content",
]

DUMP_JS = """
(props) => {
  const out = {};
  const key = (el) => {
    const parts = [];
    for (let n = el; n && n.nodeType === 1 && n !== document.documentElement; n = n.parentElement) {
      let i = 0;
      for (let s = n.previousElementSibling; s; s = s.previousElementSibling) i++;
      parts.unshift(n.tagName.toLowerCase() + ':' + i);
    }
    return parts.join('/');
  };
  const grab = (el, pseudo) => {
    const cs = getComputedStyle(el, pseudo);
    if (pseudo && (cs.content === 'none' || cs.content === 'normal')) return null;
    const o = {};
    for (const p of props) o[p] = cs.getPropertyValue(p);
    return o;
  };
  for (const el of document.querySelectorAll('body, body *')) {
    if (['SCRIPT', 'STYLE', 'TEMPLATE'].includes(el.tagName)) continue;
    const k = key(el);
    out[k] = grab(el, null);
    out[k]._class = typeof el.className === 'string' ? el.className : '';
    out[k]._id = el.id || '';
    for (const pseudo of ['::before', '::after']) {
      const p = grab(el, pseudo);
      if (p) out[k + pseudo] = p;
    }
  }
  return out;
}
"""


def api(method, path, **kw):
    r = requests.request(method, f"{API_URL}{path}", timeout=30, **kw)
    if not r.ok:
        print(f"  WARNING: {method} {path} -> {r.status_code} {r.text[:200]}")
    try:
        return r.json()
    except ValueError:
        return {}


def seed():
    """A fixed hunt: every status, a meta, a solved round, tags, hints."""
    reset_hunt()
    statuses = [s["name"] for s in api("GET", "/huntinfo").get("statuses", [])]
    print(f"  statuses: {statuses}")

    for name in ("Atrium", "BoilerRoom", "Catacombs"):
        api("POST", "/rounds", json={"name": name})
    rounds = {r["name"]: r["id"] for r in api("GET", "/rounds").get("rounds", [])}

    def puzzle(name, round_name, **extra):
        body = {
            "name": name,
            "round_id": rounds[round_name],
            "puzzle_uri": f"https://example.com/{name.lower()}",
        }
        body.update(extra)
        api("POST", "/puzzles", json={"puzzle": body})

    # One puzzle per status in the first round, so every status colour and
    # icon is on screen.
    for i, status in enumerate(statuses):
        puzzle(f"Status{i:02d}", "Atrium")
    puzzle("AtriumMeta", "Atrium", ismeta=1)
    puzzle("LongNamedPuzzleThatOverflowsItsColumn", "BoilerRoom")
    puzzle("Commented", "BoilerRoom")
    puzzle("Tagged", "BoilerRoom")
    puzzle("Mine", "BoilerRoom")
    puzzle("CatacombsMeta", "Catacombs", ismeta=1)
    puzzle("CatacombsOne", "Catacombs")

    by_name = {p["name"]: p["id"] for p in api("GET", "/puzzles").get("puzzles", [])}

    for i, status in enumerate(statuses):
        pid = by_name[f"Status{i:02d}"]
        if status == "Solved":
            api("POST", f"/puzzles/{pid}/answer", json={"answer": "SOLVEDANSWER"})
        elif status != "New":
            api("POST", f"/puzzles/{pid}/status", json={"status": status})

    api(
        "POST",
        f"/puzzles/{by_name['Commented']}/comments",
        json={"comments": "needs a fresh pair of eyes on the grid"},
    )
    api(
        "POST", f"/puzzles/{by_name['Commented']}/xyzloc", json={"xyzloc": "Room 4-237"}
    )
    for tag in ("cryptic", "logic"):
        api("POST", "/tags", json={"name": tag})
        api("POST", f"/puzzles/{by_name['Tagged']}/tags", json={"tags": {"add": tag}})

    # The whole Catacombs round is solved, meta included.
    for name in ("CatacombsMeta", "CatacombsOne"):
        api("POST", f"/puzzles/{by_name[name]}/answer", json={"answer": "ANSWER"})

    solver = api("GET", f"/solvers/byname/{USER}").get("solver", {})
    if solver.get("id"):
        api("POST", f"/solvers/{solver['id']}/puzz", json={"puzz": by_name["Mine"]})

    api(
        "POST",
        "/hints",
        json={
            "puzzle_id": by_name["Commented"],
            "solver": USER,
            "request_text": "We have the grid filled but cannot find the extraction.",
        },
    )
    api(
        "POST",
        "/hints",
        json={
            "puzzle_id": by_name["Tagged"],
            "solver": USER,
            "request_text": "Second request, waits behind the first.",
        },
    )
    hints = api("GET", "/hints").get("hints", [])
    if hints:
        api("POST", f"/hints/{hints[0]['id']}/submit", json={})

    # Drop the cached /all so the pages see the seeded state at once.
    api("POST", "/cache/invalidate")
    time.sleep(2)
    return by_name, rounds


def url(path):
    sep = "&" if "?" in path else "?"
    return f"{BASE_URL}/{path}{sep}assumedid={USER}"


def capture(page, out, name):
    page.wait_for_timeout(1500)
    data = page.evaluate(DUMP_JS, PROPS)
    with open(os.path.join(out, f"{name}.json"), "w") as f:
        json.dump(data, f, indent=0, sort_keys=True)
    page.screenshot(path=os.path.join(out, f"{name}.png"), full_page=True)
    print(f"  {name}: {len(data)} elements")


def probe(page, out, name, selectors):
    """Hover or focus single elements and record their style in that state."""
    result = {}
    for kind, sel in selectors:
        loc = page.locator(sel).first
        try:
            if loc.count() == 0 or not loc.is_visible():
                result[f"{kind} {sel}"] = "absent"
                continue
            if kind == "hover":
                loc.hover(timeout=3000)
            else:
                loc.focus(timeout=3000)
            page.wait_for_timeout(700)  # let transitions finish
            result[f"{kind} {sel}"] = loc.evaluate(
                "(el, props) => { const cs = getComputedStyle(el); const o = {};"
                " for (const p of props) o[p] = cs.getPropertyValue(p); return o; }",
                PROPS,
            )
        except Exception as e:  # a probe that cannot be reached is recorded, not fatal
            result[f"{kind} {sel}"] = f"failed: {type(e).__name__}"
    page.mouse.move(0, 0)
    with open(os.path.join(out, f"{name}.probes.json"), "w") as f:
        json.dump(result, f, indent=0, sort_keys=True)
    print(f"  {name}: {len(result)} probes")


def run(out, scheme):
    os.makedirs(out, exist_ok=True)
    by_name, rounds = seed()

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        ctx = browser.new_context(
            viewport={"width": 1400, "height": 900}, color_scheme=scheme
        )
        # The app's theme is the user's stored choice (see www/theme.js), not
        # the browser's colour-scheme preference, so pin it explicitly.
        ctx.add_init_script(
            "try { localStorage.setItem('theme', '%s'); } catch (e) {}"
            % ("on" if scheme == "dark" else "off")
        )
        page = ctx.new_page()
        page.on("dialog", lambda d: d.dismiss())

        def go(path, wait=None):
            page.goto(url(path), wait_until="networkidle")
            if wait:
                try:
                    page.wait_for_selector(wait, timeout=15000)
                except Exception:
                    print(f"  WARNING: {path}: {wait} never appeared")

        # --- main board
        go("index.php", ".puzzle")
        capture(page, out, "index")
        probe(
            page,
            out,
            "index",
            [
                ("hover", ".round-header"),
                ("hover", ".round-header.solved"),
                ("hover", ".puzzle-icon"),
                ("hover", ".nav-links a:not(.current)"),
                ("hover", ".toggle-row.pills label"),
                ("hover", ".round-header button"),
                ("hover", ".answer.done"),
            ],
        )
        # Advanced controls open, everything shown.
        try:
            page.locator(".toggle-row.pills label", has_text="Advanced").first.click(
                timeout=3000
            )
        except Exception:
            print("  WARNING: no Advanced toggle found")
        capture(page, out, "index-controls")
        probe(
            page,
            out,
            "index-controls",
            [
                ("hover", ".filter"),
                ("hover", ".filter.active"),
                ("hover", ".filter.filter-action"),
                ("focus", "#tag-search input"),
            ],
        )
        # A puzzle dialog (the status icon opens the editor).
        try:
            page.locator(".puzzle").nth(1).locator(".puzzle-icon").first.click(
                timeout=3000
            )
            page.wait_for_selector("dialog[open]", timeout=5000)
        except Exception:
            print("  WARNING: no puzzle dialog opened")
        capture(page, out, "index-dialog")

        # --- status dashboard
        go("status.php", ".puzzle-table")
        capture(page, out, "status")
        probe(
            page,
            out,
            "status",
            [
                ("hover", "#app th"),
                ("hover", "#app tbody tr"),
                ("hover", "button"),
                ("hover", ".btn-hint-request"),
                ("hover", ".hint-preview"),
                ("hover", ".gear-icon"),
                ("focus", "#app input[type=text]"),
                ("focus", "#app select"),
                ("hover", ".nav-links a:not(.current)"),
                ("hover", ".info-box-header"),
            ],
        )
        try:
            page.locator(".btn-hint-request").first.click(timeout=3000)
            page.wait_for_selector("dialog[open]", timeout=5000)
            capture(page, out, "status-hint-dialog")
            probe(page, out, "status-hint-dialog", [("focus", ".hint-textarea")])
        except Exception:
            print("  WARNING: no hint dialog opened")

        # --- admin pages
        # config.php opens behind a warning dialog; capture it, then the editor.
        go("config.php", ".modal")
        capture(page, out, "config-warning")
        page.evaluate("dismissWarning()")
        try:
            page.wait_for_selector(".config-row", timeout=15000)
        except Exception:
            print("  WARNING: config.php: editor never appeared")
        capture(page, out, "config")
        probe(
            page,
            out,
            "config",
            [
                ("hover", ".config-row"),
                ("hover", ".category-header"),
                ("hover", ".bool-toggle span"),
                ("focus", ".config-value input[type=text]"),
                ("focus", ".config-value textarea"),
                ("focus", ".filter-input"),
                ("hover", ".btn-save"),
                ("hover", ".btn-add-row"),
                ("hover", ".btn-remove-row"),
                ("focus", ".meta-editor input"),
            ],
        )
        go("accounts.php", "#accounts-table tbody tr")
        capture(page, out, "accounts")
        probe(
            page,
            out,
            "accounts",
            [
                ("hover", "#accounts-table th"),
                ("hover", "#accounts-table tbody tr"),
                ("hover", "#accounts-table .col-priv"),
                ("hover", "button.btn-danger"),
                ("hover", "button.btn-secondary"),
                ("focus", ".filter-input"),
            ],
        )
        try:
            page.locator("#accounts-table button.btn-danger").first.click(timeout=3000)
            page.wait_for_selector(".modal-overlay.active", timeout=5000)
            capture(page, out, "accounts-delete-modal")
        except Exception:
            print("  WARNING: no delete modal opened")

        for name, path, wait in [
            ("activity", "activity.php", ".activity-table"),
            ("admin", "admin.php", None),
            ("pbtools", "pbtools.php", None),
            ("puzzbot", "puzzbot.php", None),
            ("addpuzzle", "addpuzzle.php", None),
            ("addround", "addround.php", None),
            ("editpuzzle", f"editpuzzle.php?pid={by_name['Commented']}", None),
            (
                "editpuzzle-solved",
                f"editpuzzle.php?pid={by_name['CatacombsOne']}",
                None,
            ),
            ("editround", f"editround.php?rid={rounds['Atrium']}", None),
            ("editsolver", "editsolver.php", None),
            ("search", "search.php?tag=cryptic", None),
            ("search-empty", "search.php", None),
            ("old", "old.php", None),
            ("checkpriv", "checkpriv.php", None),
            ("setpriv", "setpriv.php", None),
            ("deletepuzzle", "deletepuzzle.php", None),
            ("changeconfig", "changeconfig.php", None),
        ]:
            go(path, wait)
            capture(page, out, name)

        go("puzzbot.php")
        probe(
            page,
            out,
            "puzzbot",
            [
                ("hover", ".example-chip"),
                ("focus", "#query-input"),
                ("hover", "#btn-send"),
            ],
        )
        go("pbtools.php")
        probe(
            page,
            out,
            "pbtools",
            [("hover", "input[type=submit]"), ("focus", "input[type=text]")],
        )

        browser.close()
    print(f"Snapshot written to {out}")


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--out", default="/tmp/style-snapshot")
    ap.add_argument("--scheme", choices=["light", "dark"], default="light")
    ap.add_argument(
        "--allow-destructive",
        action="store_true",
        help="required: the snapshot resets the hunt database first",
    )
    args = ap.parse_args()
    if not args.allow_destructive:
        sys.exit("This resets the hunt database. Pass --allow-destructive to confirm.")
    run(args.out, args.scheme)


if __name__ == "__main__":
    main()
