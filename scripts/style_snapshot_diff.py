#!/usr/bin/env python3
"""
Compare two style snapshots taken by scripts/style_snapshot.py.

    python3 scripts/style_snapshot_diff.py BEFORE_DIR AFTER_DIR [--page NAME] [--all]

For each page, reports elements added or removed and every computed-style
change, grouped as "property: old -> new" with a count and example elements.
Grouping is what makes a palette change reviewable: one line per colour that
moved, however many elements it touched.

Exit status is 1 if anything differs, 0 otherwise.
"""

import argparse
import collections
import json
import os
import sys


def load(path):
    with open(path) as f:
        return json.load(f)


def label(key, el):
    if not isinstance(el, dict):
        return key
    tag = key.rsplit("/", 1)[-1].split(":")[0]
    ident = ("#" + el["_id"]) if el.get("_id") else ""
    cls = "." + ".".join(el["_class"].split()) if el.get("_class") else ""
    return f"{tag}{ident}{cls}" + ("::" + key.split("::")[1] if "::" in key else "")


def diff_page(before, after, show_all):
    lines = []
    only_before = sorted(set(before) - set(after))
    only_after = sorted(set(after) - set(before))
    if only_before:
        lines.append(
            f"  {len(only_before)} element(s) only in BEFORE, e.g. "
            + ", ".join(label(k, before[k]) for k in only_before[:4])
        )
    if only_after:
        lines.append(
            f"  {len(only_after)} element(s) only in AFTER, e.g. "
            + ", ".join(label(k, after[k]) for k in only_after[:4])
        )

    groups = collections.defaultdict(list)
    for key in sorted(set(before) & set(after)):
        b, a = before[key], after[key]
        if not isinstance(b, dict) or not isinstance(a, dict):
            if b != a:
                groups[("state", str(b), str(a))].append(key)
            continue
        for prop in b:
            if prop.startswith("_"):
                continue
            if b.get(prop) != a.get(prop):
                groups[(prop, b.get(prop), a.get(prop))].append(label(key, a))
    for (prop, old, new), els in sorted(
        groups.items(), key=lambda kv: (-len(kv[1]), kv[0])
    ):
        examples = list(dict.fromkeys(els))
        shown = examples if show_all else examples[:3]
        more = (
            ""
            if show_all or len(examples) <= 3
            else f" (+{len(examples) - 3} more kinds)"
        )
        lines.append(f"  {len(els):4d} x {prop}: {old} -> {new}")
        lines.append(f"         {', '.join(shown)}{more}")
    return lines


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("before")
    ap.add_argument("after")
    ap.add_argument("--page", help="only this snapshot name (e.g. status)")
    ap.add_argument(
        "--all", action="store_true", help="list every element kind, not three examples"
    )
    args = ap.parse_args()

    names = sorted(f for f in os.listdir(args.before) if f.endswith(".json"))
    missing = sorted(
        set(f for f in os.listdir(args.after) if f.endswith(".json")) ^ set(names)
    )
    changed = 0
    for name in names:
        if args.page and name.split(".")[0] != args.page:
            continue
        after_path = os.path.join(args.after, name)
        if not os.path.exists(after_path):
            continue
        lines = diff_page(
            load(os.path.join(args.before, name)), load(after_path), args.all
        )
        if lines:
            changed += 1
            print(f"{name}")
            print("\n".join(lines))
        else:
            print(f"{name}: identical")
    if missing:
        print(f"Present in only one snapshot: {', '.join(missing)}")
    sys.exit(1 if changed or missing else 0)


if __name__ == "__main__":
    main()
