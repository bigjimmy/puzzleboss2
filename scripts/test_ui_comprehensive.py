#!/usr/bin/env python3
"""
Comprehensive Playwright UI test suite for Puzzleboss.

Tests user workflows, real-time updates, form validation, error handling, and more.
Uses actual UI workflows (addround.php, addpuzzle.php) instead of direct API calls.

Usage:
    python scripts/test_ui_comprehensive.py --allow-destructive

WARNING: This script will RESET THE HUNT DATABASE, destroying all puzzle data!
         The --allow-destructive flag is REQUIRED to run.
         DO NOT run this on a production system!

Requirements:
    - Docker container running (docker-compose up)
    - --allow-destructive flag (safety check)
"""

from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
import sys
import time
import requests
import json
import argparse

from test_helpers import (
    BASE_URL,
    API_URL,
    get_full_config,
    get_signup_code,
    get_internal_token,
    REFRESH_TIMEOUT,
    DIALOG_TIMEOUT,
    PAGE_LOAD_TIMEOUT,
    CREATION_TIMEOUT,
    NAV_TIMEOUT,
    TestRunnerBase,
    reset_hunt,
    ensure_test_solvers_ui,
    make_arg_parser,
    handle_list_and_destructive,
    resolve_selected_tests,
    playwright_browser,
    playwright_browsers,
    MainPage,
    create_round_via_ui,
    create_puzzle_via_ui,
)

# ──────────────────────────────────────────────────────────
# Legacy aliases — thin wrappers so existing tests keep working
# with the old standalone-function calling convention.
# These delegate to MainPage or test_helpers equivalents.
# ──────────────────────────────────────────────────────────


def watch_page(page):
    """Print what a page failed to load or run, once per page.

    A test that times out waiting for something to appear says nothing about
    why it never appeared. The board renders nothing at all if a script fails
    to load (Vue comes from a CDN at runtime) or throws, so those are the
    first things to rule out when a wait times out. Quiet unless something
    goes wrong.
    """
    if getattr(page, "_pb_watched", False):
        return
    page._pb_watched = True
    page.on(
        "requestfailed",
        lambda r: print(f"    [page] request FAILED: {r.method} {r.url} ({r.failure})"),
    )
    page.on(
        "response",
        lambda r: r.status >= 500
        and print(f"    [page] HTTP {r.status}: {r.request.method} {r.url}"),
    )
    page.on("pageerror", lambda e: print(f"    [page] script error: {e}"))
    page.on(
        "console",
        lambda m: m.type == "error" and print(f"    [page] console error: {m.text}"),
    )


def goto_main(page):
    """Navigate to the main index page as testuser."""
    watch_page(page)
    page.goto(f"{BASE_URL}/index.php?assumedid=testuser")


def find_puzzle(page, name):
    return MainPage(page).find_puzzle(name)


def find_round_header(page, name):
    return MainPage(page).find_round_header(name)


def get_puzzle_icons(puzzle_elem):
    return puzzle_elem.locator(".puzzle-icon").all()


def change_puzzle_status(page, puzzle_elem, status):
    MainPage(page).change_puzzle_status(puzzle_elem, status)


def solve_puzzle(page, puzzle_elem, answer):
    MainPage(page).solve_puzzle(puzzle_elem, answer)


def save_and_close_dialog(page):
    MainPage(page).save_and_close_dialog()


def close_dialog(page):
    MainPage(page).close_dialog()


def save_settings_dialog(page):
    MainPage(page).save_settings_dialog()


def claim_puzzle(page, puzzle_elem):
    MainPage(page).claim_puzzle(puzzle_elem)


def add_tag_to_puzzle(page, puzzle_elem, tag_name):
    MainPage(page).add_tag_to_puzzle(puzzle_elem, tag_name)


def wait_for_puzzle_status(page, puzzle_name, status, timeout=REFRESH_TIMEOUT):
    MainPage(page).wait_for_puzzle_status(puzzle_name, status, timeout)


def wait_for_round_solved(page, round_name, timeout=REFRESH_TIMEOUT):
    MainPage(page).wait_for_round_solved(round_name, timeout)


def wait_for_solver_on_puzzle(page, puzzle_name, solver_name, timeout=REFRESH_TIMEOUT):
    MainPage(page).wait_for_solver_on_puzzle(puzzle_name, solver_name, timeout)


def wait_for_solver_removed(page, puzzle_name, solver_name, timeout=REFRESH_TIMEOUT):
    MainPage(page).wait_for_solver_removed(puzzle_name, solver_name, timeout)


def enable_all_puzzle_filters(page):
    MainPage(page).enable_all_puzzle_filters()


# ──────────────────────────────────────────────────────────
# Test 1: Puzzle Lifecycle
# ──────────────────────────────────────────────────────────


def test_puzzle_lifecycle():
    """Test complete puzzle lifecycle from creation to solve."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Test Round")["name"]
        puzzle_name = create_puzzle_via_ui(page, "Test Lifecycle Puzzle", round_name)[
            "name"
        ]

        goto_main(page)
        page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        # Verify initial "New" status
        puzzle_elem = page.locator(".puzzle").first
        assert (
            puzzle_elem.locator('.puzzle-icon[title*="New"]').count() > 0
        ), "Initial 'New' status not found"

        # Claim puzzle
        print("  Assigning solver via UI...")
        claim_puzzle(page, puzzle_elem)

        # Wait for solver icon to appear
        print("  Waiting for auto-refresh to show solver assignment...")
        page.wait_for_function(
            """() => {
            const puzzle = document.querySelector('.puzzle');
            return puzzle && puzzle.innerText.includes('👥');
        }""",
            timeout=REFRESH_TIMEOUT,
        )

        # Change to "Being worked"
        print("  Changing status to 'Being worked' via UI...")
        puzzle_elem = page.locator(".puzzle").first
        change_puzzle_status(page, puzzle_elem, "Being worked")
        save_and_close_dialog(page)

        print("  Waiting for auto-refresh to show status change...")
        wait_for_puzzle_status(page, puzzle_name, "Being worked")

        puzzle_elem = page.locator(".puzzle").first
        assert (
            puzzle_elem.locator('.puzzle-icon[title*="Being worked"]').count() > 0
        ), "Being worked status not found"

        # Solve the puzzle
        print("  Solving puzzle via UI...")
        puzzle_elem = page.locator(".puzzle").first
        solve_puzzle(page, puzzle_elem, "TEST ANSWER")

        print("  Waiting for auto-refresh to show answer and solved status...")
        mp = MainPage(page)
        mp.wait_for_answer_text(puzzle_name, "TEST ANSWER")

        # Verify answer and solved status
        puzzle_elem = page.locator(".puzzle").first
        answer_text = puzzle_elem.locator(".answer").inner_text().strip()
        assert (
            "TEST ANSWER" in answer_text
        ), f"Answer 'TEST ANSWER' not in UI (found: {answer_text})"
        assert (
            puzzle_elem.locator('.puzzle-icon[title*="Solved"]').count() > 0
        ), "Solved status not found"

        browser.close()
        print("✓ Puzzle lifecycle completed successfully")


# ──────────────────────────────────────────────────────────
# Test 2: Speculative Puzzle Promotion (Concurrency Test)
# ──────────────────────────────────────────────────────────


def test_speculative_puzzle_promotion():
    """Test creating and promoting a speculative puzzle with concurrent browser verification."""
    with sync_playwright() as p:
        browser1 = p.chromium.launch(headless=True)
        browser2 = p.chromium.launch(headless=True)
        page1 = browser1.new_page()
        page2 = browser2.new_page()

        round_name = create_round_via_ui(page1, "Spec Test Round")["name"]
        puzzle_name = create_puzzle_via_ui(
            page1, "Speculative Test Puzzle", round_name, is_speculative=True
        )["name"]

        # Browser 2: Verify speculative status via auto-refresh
        print("  [Browser 2] Waiting for new puzzle to appear via auto-refresh...")
        goto_main(page2)
        page2.wait_for_selector(f"text={puzzle_name}", timeout=NAV_TIMEOUT)

        print("  [Browser 2] Verifying Speculative status in UI...")
        wait_for_puzzle_status(page2, puzzle_name, "Speculative")

        puzzle = find_puzzle(page2, puzzle_name)
        status_title = puzzle.locator(".puzzle-icon").first.get_attribute("title")
        assert (
            "Speculative" in status_title
        ), f"Status not 'Speculative' (found: {status_title})"
        print(f"  [Browser 2] ✓ Verified Speculative status: {status_title}")

        # Browser 1: Promote puzzle
        print("  [Browser 1] Promoting puzzle...")
        page1.goto(f"{BASE_URL}/addpuzzle.php?assumedid=testuser")
        page1.wait_for_selector("#promote-puzzle-fields", timeout=DIALOG_TIMEOUT)

        radio_selector = f"tr:has-text('{puzzle_name}') input[name='promote_puzzle_id']"
        page1.wait_for_selector(radio_selector, timeout=DIALOG_TIMEOUT)
        page1.click(radio_selector)
        page1.wait_for_timeout(500)

        page1.fill("input[name='puzzle_uri']", "https://example.com/real_puzzle")
        page1.click("input[type='submit']")
        page1.wait_for_selector(
            "h2:has-text('Puzzle promoted successfully')", timeout=PAGE_LOAD_TIMEOUT
        )
        print("  [Browser 1] ✓ Promotion completed")

        # Browser 2: Verify promotion to New status via auto-refresh (NO RELOAD!)
        print(
            "  [Browser 2] Waiting for auto-refresh to show promotion to New status..."
        )
        wait_for_puzzle_status(page2, puzzle_name, "New")

        puzzle = find_puzzle(page2, puzzle_name)
        status_title = puzzle.locator(".puzzle-icon").first.get_attribute("title")
        assert (
            "New" in status_title
        ), f"Status not 'New' after promotion (found: {status_title})"
        print(
            f"  [Browser 2] ✓ Verified promotion to New status via auto-refresh: {status_title}"
        )

        browser1.close()
        browser2.close()
        print(
            "✓ Speculative puzzle promotion with concurrent verification completed successfully"
        )


# ──────────────────────────────────────────────────────────
# Test 3: Round Completion via Meta Puzzles
# ──────────────────────────────────────────────────────────


def test_round_completion_meta():
    """Test that rounds are marked complete when all metas are solved, and unmarked when new unsolved metas are added."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Meta Test Round")["name"]
        create_puzzle_via_ui(page, "Meta Puzzle 1", round_name, is_meta=True)
        create_puzzle_via_ui(page, "Meta Puzzle 2", round_name, is_meta=True)

        goto_main(page)
        page.wait_for_selector(f"text={round_name}", timeout=PAGE_LOAD_TIMEOUT)

        # Wait for meta puzzles to render
        page.wait_for_selector(".puzzle.meta", timeout=PAGE_LOAD_TIMEOUT)

        # Verify round not yet solved
        round_header = page.locator(".round-header").first
        assert "solved" not in round_header.get_attribute(
            "class"
        ), "Round marked solved before metas solved"

        # Solve first meta
        print("  Solving first meta puzzle...")
        meta1 = page.locator(".puzzle.meta").first
        solve_puzzle(page, meta1, "META1")

        print("  Waiting for auto-refresh...")
        time.sleep(6)

        # Enable all filters to see solved puzzles
        enable_all_puzzle_filters(page)
        page.wait_for_selector(f"text={round_name}", timeout=PAGE_LOAD_TIMEOUT)

        assert "solved" not in page.locator(".round-header").first.get_attribute(
            "class"
        ), "Round marked solved with only 1/2 metas solved"

        # Expand round if collapsed
        header = page.locator(".round-header").first
        if "▶" in header.inner_text():
            header.click()
            time.sleep(0.5)

        # Solve second meta
        print("  Solving second meta puzzle...")
        meta2 = find_puzzle(page, "MetaPuzzle2")
        solve_puzzle(page, meta2, "META2")

        print("  Waiting for auto-refresh to show round marked as solved...")
        wait_for_round_solved(page, round_name)

        round_header = find_round_header(page, round_name)
        assert "solved" in round_header.get_attribute(
            "class"
        ), "Round not marked solved after all metas solved"

        # Add third unsolved meta - should unmark round
        create_puzzle_via_ui(page, "Meta Puzzle 3", round_name, is_meta=True)

        goto_main(page)
        page.wait_for_selector(f"text={round_name}", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(1)

        round_header = find_round_header(page, round_name)
        assert "solved" not in round_header.get_attribute(
            "class"
        ), "Round still marked solved after adding unsolved meta"
        print("  ✓ Round correctly unmarked as Solved after adding unsolved meta")

        # Expand and solve third meta
        if "▶" in round_header.inner_text():
            round_header.click()
            time.sleep(0.5)

        print("  Solving third meta puzzle...")
        meta3 = find_puzzle(page, "MetaPuzzle3")
        solve_puzzle(page, meta3, "META3")

        print("  Waiting for auto-refresh to show round marked as solved again...")
        wait_for_round_solved(page, round_name)

        round_header = find_round_header(page, round_name)
        assert "solved" in round_header.get_attribute(
            "class"
        ), "Round not marked solved after solving all 3 metas"
        print("  ✓ Round marked as Solved again after solving third meta")

        browser.close()
        print("✓ Round completion/unmarking logic working correctly")


# ──────────────────────────────────────────────────────────
# Test 4: Tag Management
# ──────────────────────────────────────────────────────────


def test_tag_management():
    """Test adding tags and filtering puzzles by tags."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Tag Test Round")["name"]
        create_puzzle_via_ui(page, "Cryptic Puzzle", round_name)
        create_puzzle_via_ui(page, "Logic Puzzle", round_name)

        goto_main(page)
        page.wait_for_selector("text=CrypticPuzzle", timeout=PAGE_LOAD_TIMEOUT)

        timestamp = str(int(time.time()))
        tag_name1 = f"cryptic{timestamp}"
        tag_name2 = f"logic{timestamp}"

        # Add tags
        print(f"  Adding tag '{tag_name1}' to CrypticPuzzle...")
        add_tag_to_puzzle(page, find_puzzle(page, "CrypticPuzzle"), tag_name1)

        print(f"  Adding tag '{tag_name2}' to LogicPuzzle...")
        add_tag_to_puzzle(page, find_puzzle(page, "LogicPuzzle"), tag_name2)

        # Wait for auto-refresh to show tags in tooltips
        print("  Waiting for auto-refresh to show tags in tooltips...")
        page.wait_for_function(
            f"""() => {{
            const puzzles = document.querySelectorAll('.puzzle');
            let crypticHasTag = false;
            let logicHasTag = false;
            for (let puzzle of puzzles) {{
                const text = puzzle.innerText;
                const icons = puzzle.querySelectorAll('.puzzle-icon');
                const noteTagsIcon = icons[4];
                if (noteTagsIcon) {{
                    const title = noteTagsIcon.title;
                    if (text.includes('CrypticPuzzle') && title.includes('{tag_name1}')) crypticHasTag = true;
                    if (text.includes('LogicPuzzle') && title.includes('{tag_name2}')) logicHasTag = true;
                }}
            }}
            return crypticHasTag && logicHasTag;
        }}""",
            timeout=REFRESH_TIMEOUT,
        )

        # Verify tags via tooltips
        for pname, tag in [("CrypticPuzzle", tag_name1), ("LogicPuzzle", tag_name2)]:
            icons = get_puzzle_icons(find_puzzle(page, pname))
            title = icons[4].get_attribute("title")
            assert tag in title, f"Tag {tag} not found in {pname} tooltip"

        browser.close()
        print("✓ Tag management completed successfully")


# ──────────────────────────────────────────────────────────
# Test 5: Solver Reassignment
# ──────────────────────────────────────────────────────────


def test_solver_reassignment():
    """Test that solver is auto-unassigned from old puzzle when assigned to new puzzle."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Solver Test Round")["name"]
        create_puzzle_via_ui(page, "Puzzle A", round_name)
        create_puzzle_via_ui(page, "Puzzle B", round_name)
        solver_name = "testuser"

        goto_main(page)
        page.wait_for_selector("text=PuzzleA", timeout=PAGE_LOAD_TIMEOUT)

        # Assign to Puzzle A
        print("  Assigning testuser to Puzzle A via UI...")
        claim_puzzle(page, find_puzzle(page, "PuzzleA"))

        print("  Waiting for auto-refresh to show solver on Puzzle A...")
        wait_for_solver_on_puzzle(page, "PuzzleA", solver_name)

        workstate_title = get_puzzle_icons(find_puzzle(page, "PuzzleA"))[
            1
        ].get_attribute("title")
        assert (
            solver_name in workstate_title
        ), f"Solver not shown in Puzzle A tooltip (found: {workstate_title})"
        print(f"  ✓ Verified {solver_name} assigned to Puzzle A")

        # Reassign to Puzzle B
        print("  Assigning testuser to Puzzle B via UI...")
        claim_puzzle(page, find_puzzle(page, "PuzzleB"))

        print("  Waiting for auto-refresh to show solver reassignment from A to B...")
        MainPage(page).wait_for_solver_reassignment("PuzzleA", "PuzzleB", solver_name)

        # Verify reassignment
        a_title = get_puzzle_icons(find_puzzle(page, "PuzzleA"))[1].get_attribute(
            "title"
        )
        b_title = get_puzzle_icons(find_puzzle(page, "PuzzleB"))[1].get_attribute(
            "title"
        )
        assert (
            solver_name not in a_title
        ), f"Solver still in Puzzle A after reassignment (found: {a_title})"
        assert solver_name in b_title, f"Solver not in Puzzle B (found: {b_title})"
        print(f"  ✓ Verified {solver_name} removed from Puzzle A, assigned to Puzzle B")

        browser.close()
        print("✓ Solver reassignment working correctly")


# ──────────────────────────────────────────────────────────
# Test 6: Settings Persistence
# ──────────────────────────────────────────────────────────


def test_settings_persistence():
    """Test that UI settings persist across page reloads."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        goto_main(page)
        page.wait_for_load_state("networkidle")

        page.evaluate("localStorage.setItem('testSetting', 'testValue')")
        page.reload()
        page.wait_for_load_state("networkidle")

        persisted_value = page.evaluate("localStorage.getItem('testSetting')")
        assert persisted_value == "testValue", "localStorage settings did not persist"

        browser.close()
        print("✓ Settings persistence working correctly")


# ──────────────────────────────────────────────────────────
# Test 7: Round Visibility and Collapse
# ──────────────────────────────────────────────────────────


def test_round_visibility_and_collapse():
    """Test round collapse/expand functionality and 'Solved rounds' toggle."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.on(
            "console",
            lambda msg: msg.type == "error"
            and print(f"Browser console [ERROR]: {msg.text}"),
        )

        # Create unsolved and solved rounds
        unsolved_round_name = create_round_via_ui(page, "Unsolved Round Test")["name"]
        create_puzzle_via_ui(page, "Test Puzzle 1", unsolved_round_name)
        create_puzzle_via_ui(page, "Test Puzzle 2", unsolved_round_name)

        solved_round_name = create_round_via_ui(page, "Solved Round Test")["name"]
        sp1 = create_puzzle_via_ui(
            page, "Solved Meta 1", solved_round_name, is_meta=True
        )
        sp2 = create_puzzle_via_ui(
            page, "Solved Meta 2", solved_round_name, is_meta=True
        )

        # Solve both metas to mark round as solved
        goto_main(page)
        page.wait_for_selector(".round", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(1)

        for sp_name, answer in [(sp1["name"], "ANSWER1"), (sp2["name"], "ANSWER2")]:
            solve_puzzle(page, find_puzzle(page, sp_name), answer)
            time.sleep(0.5)

        print("\nWaiting for round to be marked as solved...")
        wait_for_round_solved(page, solved_round_name, timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(0.5)

        # Test 7a: Default visibility
        print("\nTest 7a: Default round visibility")
        goto_main(page)
        page.wait_for_selector(".round", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(6)  # Wait for auto-refresh

        # Find both rounds
        unsolved_round_elem = find_round_header(page, unsolved_round_name).locator(
            "xpath=.."
        )
        solved_round_elem = find_round_header(page, solved_round_name).locator(
            "xpath=.."
        )

        unsolved_body = unsolved_round_elem.locator(".round-body")
        assert "hiding" not in unsolved_body.get_attribute(
            "class"
        ), "Unsolved round should be expanded by default"
        print(f"  ✓ Unsolved round is expanded by default")

        solved_body = solved_round_elem.locator(".round-body")
        assert "hiding" in solved_body.get_attribute(
            "class"
        ), "Solved round should be collapsed by default"
        print(f"  ✓ Solved round is collapsed by default")

        # Test 7b: Manual collapse/expand
        print("\nTest 7b: Manual round collapse/expand")
        page.evaluate(f"""
            () => {{
                const rounds = document.querySelectorAll('.round');
                for (let round of rounds) {{
                    const header = round.querySelector('.round-header');
                    if (header && header.innerText.includes('{unsolved_round_name}')) {{ header.click(); return true; }}
                }}
                return false;
            }}
        """)

        mp = MainPage(page)
        mp.wait_for_round_collapsed(unsolved_round_name, timeout=3000)

        # Verify collapsed
        for round_elem in page.locator(".round").all():
            header = round_elem.locator(".round-header")
            if header.count() > 0 and unsolved_round_name in header.inner_text():
                assert "hiding" in round_elem.locator(".round-body").get_attribute(
                    "class"
                )
                assert "collapsed" in header.locator(".collapse-icon").get_attribute(
                    "class"
                )
                break
        print(f"  ✓ Clicking header collapsed unsolved round")

        # Click again to expand
        mp.click_round_header(unsolved_round_name)
        time.sleep(0.5)

        for round_elem in page.locator(".round").all():
            header = round_elem.locator(".round-header")
            if header.count() > 0 and unsolved_round_name in header.inner_text():
                assert "hiding" not in round_elem.locator(".round-body").get_attribute(
                    "class"
                )
                assert "collapsed" not in header.locator(
                    ".collapse-icon"
                ).get_attribute("class")
                break
        print(f"  ✓ Clicking header again expanded unsolved round")

        # Test 7c: Solved rounds pill toggle
        print("\nTest 7c: Show solved rounds pill toggle")
        solved_rounds_label = page.locator(
            ".toggle-row.pills label:has-text('Solved rounds')"
        )
        assert (
            solved_rounds_label.count() > 0
        ), "Could not find 'Solved rounds' pill toggle"

        label_classes = solved_rounds_label.get_attribute("class") or ""
        assert (
            "on" not in label_classes
        ), "Solved rounds toggle should be off by default"
        print(f"  ✓ 'Solved rounds' pill toggle is off by default")

        # Enable
        solved_rounds_label.click()
        mp.wait_for_round_expanded(solved_round_name, timeout=3000)

        for round_elem in page.locator(".round").all():
            header = round_elem.locator(".round-header")
            if header.count() > 0 and solved_round_name in header.inner_text():
                assert "hiding" not in round_elem.locator(".round-body").get_attribute(
                    "class"
                )
                break
        print(f"  ✓ Enabling 'Solved rounds' expanded the solved round")

        # Disable
        page.locator(".toggle-row.pills label:has-text('Solved rounds')").click()
        mp.wait_for_round_collapsed(solved_round_name, timeout=3000)

        for round_elem in page.locator(".round").all():
            header = round_elem.locator(".round-header")
            if header.count() > 0 and solved_round_name in header.inner_text():
                assert "hiding" in round_elem.locator(".round-body").get_attribute(
                    "class"
                )
                break
        print(f"  ✓ Disabling 'Solved rounds' collapsed the solved round")

        browser.close()
        print("✓ Round visibility and collapse functionality working correctly")


# ──────────────────────────────────────────────────────────
# Test 8: Form Validation
# ──────────────────────────────────────────────────────────


def test_form_validation():
    """Test form validation on addpuzzle.php."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Validation Test Round")["name"]

        page.goto(f"{BASE_URL}/addpuzzle.php?assumedid=testuser")
        page.wait_for_selector("input[name='name']", timeout=PAGE_LOAD_TIMEOUT)
        page.fill("input[name='name']", "")
        page.fill("input[name='puzzle_uri']", "https://example.com/test")
        page.select_option("select[name='round_id']", label=round_name)
        page.click("input[type='submit'][value='Add New Puzzle']")

        # HTML5 validation should prevent submission
        time.sleep(1)
        assert "addpuzzle.php" in page.url, "Form allowed empty name submission"

        browser.close()
        print("✓ Form validation working correctly")


# ──────────────────────────────────────────────────────────
# Test 9: Unicode Handling
# ──────────────────────────────────────────────────────────


def test_unicode_handling():
    """Test that the system handles unicode characters correctly."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Unicode Test Round 🎯")["name"]
        create_puzzle_via_ui(page, "Test Puzzle 日本語 🧩", round_name)

        goto_main(page)
        page.wait_for_load_state("networkidle")

        browser.close()
        print("✓ Unicode handling working correctly")


# ──────────────────────────────────────────────────────────
# Test 10: Moving Puzzle Between Rounds (Concurrency Test)
# ──────────────────────────────────────────────────────────


def test_move_puzzle_between_rounds():
    """Test moving a puzzle from one round to another with concurrent verification."""
    with sync_playwright() as p:
        browser1 = p.chromium.launch(headless=True)
        browser2 = p.chromium.launch(headless=True)
        page1 = browser1.new_page()
        page2 = browser2.new_page()

        round1_name = create_round_via_ui(page1, "Original Round")["name"]
        round2_name = create_round_via_ui(page1, "Destination Round")["name"]
        puzzle_name = create_puzzle_via_ui(page1, "Mobile Puzzle", round1_name)["name"]

        # Browser 2: Verify puzzle in round 1
        print("  [Browser 2] Waiting for puzzle to appear in original round...")
        goto_main(page2)
        page2.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        MainPage(page2).wait_for_puzzle_in_round(puzzle_name, round1_name)
        print(f"  [Browser 2] ✓ Verified puzzle in {round1_name}")

        # Browser 1: Move puzzle via settings modal
        print("  [Browser 1] Moving puzzle to different round...")
        goto_main(page1)
        page1.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        puzzle_elem = find_puzzle(page1, puzzle_name)
        icons = get_puzzle_icons(puzzle_elem)
        icons[-1].click()  # Settings icon (last)

        page1.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        time.sleep(0.5)
        page1.select_option("dialog select#puzzle-round", label=round2_name)
        save_settings_dialog(page1)
        print("  [Browser 1] ✓ Puzzle moved")

        # Browser 2: Verify move via auto-refresh
        print("  [Browser 2] Waiting for auto-refresh to show puzzle in new round...")
        MainPage(page2).wait_for_puzzle_moved(puzzle_name, round1_name, round2_name)
        print(f"  [Browser 2] ✓ Verified puzzle moved to {round2_name}")

        browser1.close()
        browser2.close()
        print("✓ Puzzle move between rounds completed successfully")


# ──────────────────────────────────────────────────────────
# Test 11: Renaming Puzzle (Concurrency Test)
# ──────────────────────────────────────────────────────────


def test_rename_puzzle():
    """Test renaming a puzzle with concurrent verification."""
    with sync_playwright() as p:
        browser1 = p.chromium.launch(headless=True)
        browser2 = p.chromium.launch(headless=True)
        page1 = browser1.new_page()
        page2 = browser2.new_page()

        round_name = create_round_via_ui(page1, "Rename Test Round")["name"]
        old_name = create_puzzle_via_ui(page1, "Original Name", round_name)["name"]
        new_name = "RenamedPuzzle"

        # Browser 2: Verify original name
        print("  [Browser 2] Waiting for puzzle with original name...")
        goto_main(page2)
        page2.wait_for_selector(f"text={old_name}", timeout=PAGE_LOAD_TIMEOUT)
        print(f"  [Browser 2] ✓ Verified original name: {old_name}")

        # Browser 1: Rename via settings modal
        print("  [Browser 1] Renaming puzzle...")
        goto_main(page1)
        page1.wait_for_selector(f"text={old_name}", timeout=PAGE_LOAD_TIMEOUT)

        puzzle_elem = find_puzzle(page1, old_name)
        get_puzzle_icons(puzzle_elem)[-1].click()  # Settings icon

        page1.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        time.sleep(0.5)
        page1.locator("dialog input#puzzle-name").fill(new_name)
        save_settings_dialog(page1)
        print("  [Browser 1] ✓ Puzzle renamed")

        # Browser 2: Verify via auto-refresh
        print("  [Browser 2] Waiting for auto-refresh to show new name...")
        MainPage(page2).wait_for_puzzle_name(new_name)
        print(f"  [Browser 2] ✓ Verified new name: {new_name}")

        browser1.close()
        browser2.close()
        print("✓ Puzzle rename completed successfully")


def test_edit_puzzle_link():
    """editpuzzle.php shows the puzzle's link and can change it (a puzzle
    added with a wrong link used to need a curl against the API)."""
    import time as _time

    puzzle_name = f"LinkEdit{int(_time.time()) % 100000}"
    new_link = "https://example.com/fixed-link"
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "LinkTestRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    requests.post(
        f"{API_URL}/puzzles",
        json={
            "puzzle": {
                "name": puzzle_name,
                "round_id": rounds[0]["id"],
                "puzzle_uri": "https://example.com/wrong-link",
            }
        },
    )
    puzzle_id = next(
        (
            pz["id"]
            for pz in requests.get(f"{API_URL}/puzzles").json().get("puzzles", [])
            if pz["name"] == puzzle_name
        ),
        None,
    )
    assert puzzle_id, "test puzzle was not created"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(
            f"{BASE_URL}/editpuzzle.php?pid={puzzle_id}&assumedid=testuser",
            wait_until="networkidle",
        )
        assert (
            page.locator("a[href='https://example.com/wrong-link']").count() == 1
        ), "current link not shown"
        form = page.locator("form:has(input[name='part'][value='puzzle_uri'])")
        form.locator("input[name='value']").fill(new_link)
        form.locator("input[type='submit']").click()
        page.wait_for_load_state("networkidle")
        assert "Updated" in page.content(), "no confirmation after updating the link"
        browser.close()

    stored = requests.get(f"{API_URL}/puzzles/{puzzle_id}").json()["puzzle"][
        "puzzle_uri"
    ]
    assert stored == new_link, f"link not updated: {stored}"
    print(f"  ✓ Link changed on editpuzzle.php and stored: {stored}")


def test_hint_queue_roles():
    """Answering, demoting and deleting a hint is for the puzzleboss role or
    puzztech; a solver with neither is refused. It used to need puzztech, so
    someone running the board with only the puzzleboss role could not work
    the queue."""
    import time as _time

    ts = int(_time.time()) % 100000
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "HintRoleRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    names = [f"HintRole{ts}a", f"HintRole{ts}b"]
    for n in names:
        requests.post(
            f"{API_URL}/puzzles",
            json={
                "puzzle": {
                    "name": n,
                    "round_id": rounds[0]["id"],
                    "puzzle_uri": "https://example.com/hintrole",
                }
            },
        )
    ids = {
        pz["name"]: pz["id"]
        for pz in requests.get(f"{API_URL}/puzzles").json().get("puzzles", [])
    }
    hint_ids = []
    for n in names:
        r = requests.post(
            f"{API_URL}/hints",
            json={
                "puzzle_id": ids[n],
                "solver": "testsolver2",
                "request_text": f"role test {n}",
            },
        )
        assert r.ok, f"could not create hint: {r.text}"
    for h in requests.get(f"{API_URL}/hints").json().get("hints", []):
        if h["puzzle_id"] in (ids[names[0]], ids[names[1]]):
            hint_ids.append(h["id"])
    assert len(hint_ids) == 2, f"expected two test hints, found {hint_ids}"

    solver_id = requests.get(f"{API_URL}/solvers/byname/testsolver2").json()["solver"][
        "id"
    ]
    for priv in ("puzzleboss", "puzztech"):
        requests.post(f"{API_URL}/rbac/{priv}/{solver_id}", json={"allowed": "NO"})

    csrf = {"cookies": {"pb_csrf": "roletest"}, "headers": {"X-PB-CSRF": "roletest"}}

    def call(method, hint_id, part=""):
        url = f"{BASE_URL}/apicall.php?apicall=hint&apiparam1={hint_id}&assumedid=testsolver2"
        if part:
            url += f"&apiparam2={part}"
        return requests.request(method, url, json={}, **csrf)

    try:
        print("  A solver with neither role is refused...")
        for method, part in (("POST", "answer"), ("POST", "demote"), ("DELETE", "")):
            r = call(method, hint_ids[0], part)
            assert (
                r.status_code == 403
            ), f"{method} {part or 'hint'} should 403 without a role, got {r.status_code}"
        print("    ✓ answer, demote and delete all 403")

        print("  The puzzleboss role alone can work the queue...")
        grant = requests.post(
            f"{API_URL}/rbac/puzzleboss/{solver_id}", json={"allowed": "YES"}
        )
        assert grant.ok, f"could not grant puzzleboss: {grant.text}"
        r = call("POST", hint_ids[0], "demote")
        assert (
            r.status_code == 200
        ), f"puzzleboss demote failed: {r.status_code} {r.text}"
        r = call("POST", hint_ids[0], "answer")
        assert (
            r.status_code == 200
        ), f"puzzleboss answer failed: {r.status_code} {r.text}"
        r = call("DELETE", hint_ids[1])
        assert (
            r.status_code == 200
        ), f"puzzleboss delete failed: {r.status_code} {r.text}"
        left = [
            h["id"] for h in requests.get(f"{API_URL}/hints").json().get("hints", [])
        ]
        assert not set(hint_ids) & set(left), f"hints still queued: {left}"
        print("    ✓ demote, answer and delete all succeed")

        print("  The puzzleboss role still cannot reach puzztech-only calls...")
        r = requests.get(f"{BASE_URL}/apicall.php?apicall=config&assumedid=testsolver2")
        assert (
            r.status_code == 403
        ), f"puzzleboss role should not read config, got {r.status_code}"
        print("    ✓ config read still 403")
    finally:
        requests.post(f"{API_URL}/rbac/puzzleboss/{solver_id}", json={"allowed": "NO"})

    print("✓ Hint queue roles test completed successfully")


def test_puzzleboss_team_self_managed():
    """The puzzleboss role manages itself: a puzzleboss can give the role to,
    or take it from, another solver on the tools page and through the proxy,
    but cannot grant puzztech. A solver with no role can do neither."""

    def sid(name):
        return requests.get(f"{API_URL}/solvers/byname/{name}").json()["solver"]["id"]

    boss, other = "testsolver2", "testsolver3"
    boss_id, other_id = sid(boss), sid(other)

    def set_priv(priv, uid, allowed):
        requests.post(
            f"{API_URL}/rbac/{priv}/{uid}", json={"allowed": allowed}
        ).raise_for_status()

    def has(priv, uid):
        return (
            requests.get(f"{API_URL}/rbac/{priv}/{uid}").json().get("allowed") is True
        )

    for uid in (boss_id, other_id):
        for priv in ("puzzleboss", "puzztech"):
            set_priv(priv, uid, "NO")
    csrf = {"cookies": {"pb_csrf": "teamtest"}, "headers": {"X-PB-CSRF": "teamtest"}}

    def proxy_grant(priv, uid, allowed="YES"):
        return requests.post(
            f"{BASE_URL}/apicall.php?apicall=rbac&apiparam1={priv}&apiparam2={uid}&assumedid={boss}",
            json={"allowed": allowed},
            **csrf,
        )

    try:
        print("  A solver with no role cannot grant puzzleboss...")
        r = proxy_grant("puzzleboss", other_id)
        assert r.status_code == 403, f"expected 403 without a role, got {r.status_code}"
        assert not has("puzzleboss", other_id)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(
                f"{BASE_URL}/pbtools.php?assumedid={boss}", wait_until="networkidle"
            )
            assert page.locator("#puzzleboss-team").count() == 1, "team box missing"
            assert (
                page.locator("#puzzleboss-team input[name=pbteam_add]").count() == 0
            ), "a solver with no role must not see the add form"
            browser.close()
        print("    ✓ proxy 403, no add form on the tools page")

        print("  A puzzleboss can grant puzzleboss but not puzztech...")
        set_priv("puzzleboss", boss_id, "YES")
        r = proxy_grant("puzztech", other_id)
        assert (
            r.status_code == 403
        ), f"puzzleboss must not grant puzztech, got {r.status_code}"
        assert not has("puzztech", other_id)
        r = proxy_grant("puzzleboss", other_id)
        assert (
            r.status_code == 200
        ), f"puzzleboss grant failed: {r.status_code} {r.text}"
        assert has("puzzleboss", other_id)
        r = proxy_grant("puzzleboss", other_id, "NO")
        assert r.status_code == 200 and not has("puzzleboss", other_id)
        print(
            "    ✓ puzztech refused; puzzleboss granted and revoked through the proxy"
        )

        print("  Adding and removing on the tools page...")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(
                f"{BASE_URL}/pbtools.php?assumedid={boss}", wait_until="networkidle"
            )
            page.fill("#puzzleboss-team input[name=pbteam_name][type=text]", other)
            page.click("#puzzleboss-team input[name=pbteam_add]")
            page.wait_for_load_state("networkidle")
            assert has(
                "puzzleboss", other_id
            ), "add on the tools page did not grant the role"
            assert (
                f"assumedid={boss}" in page.url
            ), f"form post lost the page's query string: {page.url}"
            row = page.locator("#pbteam-table tr", has_text=other)
            assert row.count() == 1, "new puzzleboss not listed"
            own = page.locator("#pbteam-table tr", has_text=boss)
            assert (
                own.locator("input[name=pbteam_remove]").count() == 0
            ), "must not offer to remove yourself"
            row.locator("input[name=pbteam_remove]").click()
            page.wait_for_load_state("networkidle")
            assert not has(
                "puzzleboss", other_id
            ), "remove on the tools page did not revoke the role"
            assert page.locator("#pbteam-table tr", has_text=other).count() == 0
            browser.close()
        print("    ✓ added and removed on the page")
    finally:
        for uid in (boss_id, other_id):
            for priv in ("puzzleboss", "puzztech"):
                set_priv(priv, uid, "NO")

    print("✓ Puzzleboss team self-management test completed successfully")


def test_activity_attribution():
    """A status change and a note made on the board as testuser show testuser
    on the activity page; a change made with no user still shows system.

    They used to be logged against the system solver whoever made them."""
    import time as _time

    puzzle_name = f"WhoDidIt{int(_time.time()) % 100000}"
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "WhoDidItRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    requests.post(
        f"{API_URL}/puzzles",
        json={
            "puzzle": {
                "name": puzzle_name,
                "round_id": rounds[0]["id"],
                "puzzle_uri": "https://example.com/whodidit",
            }
        },
    )
    puzzle_id = next(
        (
            pz["id"]
            for pz in requests.get(f"{API_URL}/puzzles").json().get("puzzles", [])
            if pz["name"] == puzzle_name
        ),
        None,
    )
    assert puzzle_id, "test puzzle was not created"
    testuser_id = requests.get(f"{API_URL}/solvers/byname/testuser").json()["solver"][
        "id"
    ]

    # Straight to the API with no user, the way puzzcord does: stays system.
    r = requests.post(
        f"{API_URL}/puzzles/{puzzle_id}/xyzloc",
        json={"xyzloc": "Nowhere", "source": "discord"},
    )
    assert r.ok, f"xyzloc write failed: {r.status_code} {r.text[:120]}"

    def rows_of(activity_type):
        return (
            requests.get(
                f"{API_URL}/activitysearch",
                params={"puzzle_id": puzzle_id, "types": activity_type},
            )
            .json()
            .get("activity", [])
        )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        goto_main(page)
        page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        print("  Changing the status on the board as testuser...")
        change_puzzle_status(page, find_puzzle(page, puzzle_name), "Needs eyes")
        save_and_close_dialog(page)
        deadline = _time.time() + 10
        while _time.time() < deadline and not rows_of("status"):
            page.wait_for_timeout(200)
        status_rows = rows_of("status")
        assert status_rows, "the status change wrote no activity row"
        assert (
            status_rows[0]["solver_id"] == testuser_id
        ), f"status row is attributed to solver {status_rows[0]['solver_id']}, expected testuser ({testuser_id})"
        print("    ✓ Status row attributed to testuser")

        print("  Writing a note on the board as testuser...")
        goto_main(page)
        page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)
        get_puzzle_icons(find_puzzle(page, puzzle_name))[4].click()
        page.wait_for_selector("dialog textarea", timeout=DIALOG_TIMEOUT)
        page.locator("dialog textarea").fill("check the third clue")
        save_and_close_dialog(page)
        deadline = _time.time() + 10
        while _time.time() < deadline and not rows_of("comment"):
            page.wait_for_timeout(200)
        comment_rows = rows_of("comment")
        assert comment_rows, "the note wrote no activity row"
        assert (
            comment_rows[0]["solver_id"] == testuser_id
        ), f"comment row is attributed to solver {comment_rows[0]['solver_id']}, expected testuser ({testuser_id})"
        print("    ✓ Comment row attributed to testuser")

        print("  Reading the activity page...")
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testuser&puzzle_id={puzzle_id}",
            wait_until="networkidle",
        )
        solver_box = page.locator("input[list='solverlist']")
        solver_box.fill("")
        solver_box.dispatch_event("change")
        for i in range(page.locator(".filter-action:has-text('Select All')").count()):
            page.locator(".filter-action:has-text('Select All')").nth(i).click()
        page.locator("button:has-text('Search')").click()

        def row(activity_type):
            return page.locator(
                f"table.data-table tbody tr:has-text('{puzzle_name}')"
            ).filter(has=page.locator(f"td:text-is('{activity_type}')"))

        try:
            row("status").first.wait_for(timeout=DIALOG_TIMEOUT)
        except PlaywrightTimeout:
            rows = page.locator("table.data-table tbody tr")
            shown = [
                rows.nth(i).inner_text().replace("\n", " | ")[:100]
                for i in range(min(rows.count(), 8))
            ]
            raise AssertionError(
                f"no status row for {puzzle_name}; {rows.count()} rows shown, first: {shown}"
            )
        for activity_type in ("status", "comment"):
            text = row(activity_type).first.inner_text()
            assert (
                "testuser" in text and "system" not in text
            ), f"{activity_type} row should name testuser, shows: {text!r}"
        print("    ✓ Activity page names testuser on the status and comment rows")
        assert (
            row("change").first.locator(".system-solver").count() == 1
        ), f"the row written with no user should still say system: {row('change').first.inner_text()!r}"
        print("    ✓ A change made with no user still shows system")
        browser.close()


# ──────────────────────────────────────────────────────────
# Test 12: Tag Filtering
# ──────────────────────────────────────────────────────────


def test_tag_filtering():
    """Test filtering puzzles by tags."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Tag Filter Round")["name"]
        create_puzzle_via_ui(page, "Crypto Puzzle", round_name)
        create_puzzle_via_ui(page, "Word Puzzle", round_name)
        create_puzzle_via_ui(page, "Math Puzzle", round_name)

        goto_main(page)
        page.wait_for_selector("text=CryptoPuzzle", timeout=PAGE_LOAD_TIMEOUT)

        timestamp = str(int(time.time()))
        crypto_tag = f"crypto{timestamp}"
        word_tag = f"wordplay{timestamp}"

        print(f"  Adding tag '{crypto_tag}' to CryptoPuzzle...")
        add_tag_to_puzzle(page, find_puzzle(page, "CryptoPuzzle"), crypto_tag)

        print(f"  Adding tag '{word_tag}' to WordPuzzle...")
        time.sleep(1)
        add_tag_to_puzzle(page, find_puzzle(page, "WordPuzzle"), word_tag)

        # Wait for tags to appear
        time.sleep(6)

        # Filter by crypto tag
        print(f"  Filtering by tag '{crypto_tag}'...")
        tag_select_input = page.locator("input[list='taglist']")
        if tag_select_input.count() == 0:
            tag_select_input = page.locator("#links input[type='text']")
        assert tag_select_input.count() > 0, "Tag select input not found"
        tag_select_input.fill(crypto_tag)
        tag_select_input.press("Enter")
        time.sleep(0.5)

        # Verify only CryptoPuzzle is visible
        puzzles = page.locator(".puzzle").all()
        has_crypto = any("CryptoPuzzle" in p.inner_text() for p in puzzles)
        assert has_crypto, "CryptoPuzzle not visible when filtering by its tag"
        print(f"  ✓ Tag filtering working correctly")

        browser.close()
        print("✓ Tag filtering completed successfully")


# ──────────────────────────────────────────────────────────
# Test 13: Status Filtering
# ──────────────────────────────────────────────────────────


def test_status_filtering():
    """Test filtering puzzles by status."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        round_name = create_round_via_ui(page, "Status Filter Round")["name"]
        create_puzzle_via_ui(page, "New Puzzle One", round_name)
        create_puzzle_via_ui(page, "New Puzzle Two", round_name)

        goto_main(page)
        page.wait_for_selector("text=NewPuzzleOne", timeout=PAGE_LOAD_TIMEOUT)

        # Solve one puzzle
        print("  Changing NewPuzzleOne to Solved...")
        solve_puzzle(page, find_puzzle(page, "NewPuzzleOne"), "ANSWER")

        wait_for_puzzle_status(page, "NewPuzzleOne", "Solved")

        # Disable "New" status filter
        print("  Disabling 'New' status filter...")
        page.evaluate("""() => {
            const settings = JSON.parse(localStorage.getItem('settings') || '{}');
            if (settings.puzzleFilter) { settings.puzzleFilter['New'] = false; }
            localStorage.setItem('settings', JSON.stringify(settings));
            location.reload();
        }""")

        page.wait_for_selector("text=NewPuzzleOne", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(1)

        # Verify solved puzzle is still visible
        found_solved = any(
            "NewPuzzleOne" in p.inner_text() for p in page.locator(".puzzle").all()
        )
        assert found_solved, "Solved puzzle (NewPuzzleOne) should be visible"
        print("  ✓ Status filtering working correctly")

        browser.close()
        print("✓ Status filtering completed successfully")


# ──────────────────────────────────────────────────────────
# Test 14: Status Change and Last Activity (Concurrency Test)
# ──────────────────────────────────────────────────────────


def test_status_change_last_activity():
    """Test that changing puzzle status updates last activity info."""
    with sync_playwright() as p:
        browser1 = p.chromium.launch(headless=True)
        browser2 = p.chromium.launch(headless=True)
        page1 = browser1.new_page()
        page2 = browser2.new_page()

        round_name = create_round_via_ui(page1, "Activity Test Round")["name"]
        puzzle_name = create_puzzle_via_ui(page1, "Activity Puzzle", round_name)["name"]

        goto_main(page2)
        page2.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        # Browser 1: Change status
        print("  [Browser 1] Changing status to 'Being worked'...")
        goto_main(page1)
        page1.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        change_puzzle_status(page1, find_puzzle(page1, puzzle_name), "Being worked")
        save_and_close_dialog(page1)
        print("  [Browser 1] ✓ Status changed")

        # Browser 2: Verify via auto-refresh and check last activity in modal
        print("  [Browser 2] Waiting for auto-refresh and checking last activity...")
        wait_for_puzzle_status(page2, puzzle_name, "Being worked")

        get_puzzle_icons(find_puzzle(page2, puzzle_name))[0].click()
        page2.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        time.sleep(0.5)

        modal_content = page2.locator("dialog").inner_text()
        assert (
            "Last activity:" in modal_content
        ), f"'Last activity:' label missing from status modal: {modal_content}"
        assert (
            "ago" in modal_content
        ), f"'ago' timestamp missing from last activity display: {modal_content}"
        print(f"  [Browser 2] ✓ Last activity displayed in status modal with timestamp")

        close_dialog(page2)

        browser1.close()
        browser2.close()
        print("✓ Status change and last activity update completed successfully")


# ──────────────────────────────────────────────────────────
# Test 15: Unassigning Solver and Historic Solvers (Concurrency Test)
# ──────────────────────────────────────────────────────────


def test_unassign_solver_historic():
    """Test unassigning a solver (via reassignment) and verifying they move to historic solvers."""
    with sync_playwright() as p:
        browser1 = p.chromium.launch(headless=True)
        browser2 = p.chromium.launch(headless=True)
        page1 = browser1.new_page()
        page2 = browser2.new_page()

        round_name = create_round_via_ui(page1, "Historic Test Round")["name"]
        puzzle1_name = create_puzzle_via_ui(page1, "First Puzzle", round_name)["name"]
        puzzle2_name = create_puzzle_via_ui(page1, "Second Puzzle", round_name)["name"]
        solver_name = "testuser"

        # Browser 1: Assign solver to first puzzle
        print("  [Browser 1] Assigning solver to first puzzle...")
        goto_main(page1)
        page1.wait_for_selector(f"text={puzzle1_name}", timeout=PAGE_LOAD_TIMEOUT)
        claim_puzzle(page1, find_puzzle(page1, puzzle1_name))
        print("  [Browser 1] ✓ Solver assigned to first puzzle")

        # Browser 2: Verify solver on first puzzle
        print("  [Browser 2] Waiting for solver to appear on first puzzle...")
        goto_main(page2)
        page2.wait_for_selector(f"text={puzzle1_name}", timeout=PAGE_LOAD_TIMEOUT)
        wait_for_solver_on_puzzle(page2, puzzle1_name, solver_name)
        print("  [Browser 2] ✓ Verified solver on first puzzle")

        # Browser 1: Reassign to second puzzle
        print("  [Browser 1] Reassigning solver to second puzzle via UI...")
        claim_puzzle(page1, find_puzzle(page1, puzzle2_name))
        print("  [Browser 1] ✓ Solver reassigned to second puzzle via UI")

        # Browser 2: Verify removal from first puzzle
        print(
            "  [Browser 2] Waiting for auto-refresh to show solver removed from first puzzle..."
        )
        wait_for_solver_removed(page2, puzzle1_name, solver_name)
        print("  [Browser 2] ✓ Solver removed from first puzzle's current solvers")

        # Browser 2: Check historic solvers on first puzzle
        print("  [Browser 2] Checking historic solvers on first puzzle...")
        get_puzzle_icons(find_puzzle(page2, puzzle1_name))[1].click()
        page2.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        time.sleep(0.5)

        modal_content = page2.locator("dialog").inner_text()
        assert (
            "All solvers:" in modal_content and solver_name in modal_content
        ), f"Solver not in historic solvers list: {modal_content}"
        print(f"  [Browser 2] ✓ Verified solver in historic solvers")

        close_dialog(page2)

        # Browser 2: Verify solver now on second puzzle
        print("  [Browser 2] Verifying solver is on second puzzle...")
        wait_for_solver_on_puzzle(page2, puzzle2_name, solver_name)
        print("  [Browser 2] ✓ Verified solver now on second puzzle")

        browser1.close()
        browser2.close()
        print(
            "✓ Solver reassignment and historic solvers tracking completed successfully"
        )


# ──────────────────────────────────────────────────────────
# Test 16: Basic Page Load
# ──────────────────────────────────────────────────────────


def test_basic_page_load():
    """Test that the main page loads and displays expected elements."""
    with sync_playwright() as p:
        print("Starting basic page load test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to main page...")
        page.goto(f"{BASE_URL}?assumedid=testuser", wait_until="networkidle")

        print("  Checking page title...")
        assert "Puzzboss 2000" in page.title(), f"Unexpected title: {page.title()}"

        print("  Waiting for Vue app to mount...")
        page.wait_for_selector("#main", timeout=DIALOG_TIMEOUT)

        print("  Checking for username display...")
        page.wait_for_selector("text=Hello, testuser", timeout=DIALOG_TIMEOUT)

        print("  Checking for status indicator...")
        page.wait_for_selector(".circle", timeout=DIALOG_TIMEOUT)

        # The solve sound stores its file with localForage, which used to load
        # from the defunct cdn.rawgit.com. It is served from www/ now.
        print("  Checking localForage loaded from the app...")
        assert page.evaluate("typeof localforage") == "object", "localforage not loaded"
        script_srcs = page.evaluate(
            "Array.from(document.scripts).map(s => s.src).filter(Boolean)"
        )
        assert not any(
            "rawgit" in s for s in script_srcs
        ), f"rawgit still used: {script_srcs}"

        browser.close()
        print("✓ Basic page load test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 17: Advanced Controls
# ──────────────────────────────────────────────────────────


def test_advanced_controls():
    """Test that advanced controls render with status filters."""
    with sync_playwright() as p:
        print("Starting advanced controls test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to main page...")
        page.goto(f"{BASE_URL}?assumedid=testuser", wait_until="networkidle")

        print("  Waiting for settings component to render...")
        page.wait_for_selector(
            ".toggle-row.pills label:has-text('Advanced')", timeout=PAGE_LOAD_TIMEOUT
        )

        print("  Clicking 'Advanced' pill toggle...")
        page.click(".toggle-row.pills label:has-text('Advanced')")

        print("  Checking for status filters...")
        page.wait_for_selector("#detailed-controls", timeout=DIALOG_TIMEOUT)

        filters = page.locator(".filter").count()
        print(f"  Found {filters} status filters")
        assert filters > 0, "No status filters found!"

        browser.close()
        print("✓ Advanced controls test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 18: Navbar Functionality
# ──────────────────────────────────────────────────────────


def test_navbar_functionality():
    """Test that navbar renders correctly with proper links and states."""
    with sync_playwright() as p:
        print("Starting navbar functionality test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to main page...")
        page.goto(f"{BASE_URL}?assumedid=testuser", wait_until="networkidle")

        print("  Checking for navbar...")
        page.wait_for_selector(".nav-links", timeout=DIALOG_TIMEOUT)

        print("  Verifying navbar links...")
        for link_text in [
            "Main Dashboard",
            "Status Overview",
            "PuzzBot",
            "PB Tools",
            "Wiki",
            "Old UI",
            "Admin",
        ]:
            assert (
                page.locator(f".nav-links a:has-text('{link_text}')").count() > 0
            ), f"Missing navbar link: {link_text}"
            print(f"    ✓ Found link: {link_text}")

        print("  Checking that current page is highlighted...")
        assert (
            page.locator(".nav-links a.current:has-text('Main Dashboard')").count() > 0
        ), "Main Dashboard not marked as current!"
        print("    ✓ Main Dashboard is current page")

        print("  Checking Wiki link opens in new tab...")
        target = page.locator(".nav-links a:has-text('Wiki')").get_attribute("target")
        assert target == "_blank", f"Wiki link target is '{target}', expected '_blank'"
        print("    ✓ Wiki link opens in new tab")

        print("  Testing navigation to Status Overview...")
        page.click(".nav-links a:has-text('Status Overview')")
        page.wait_for_url("**/status.php**", timeout=DIALOG_TIMEOUT)

        print("  Verifying Status Overview is now current page...")
        page.wait_for_selector(
            ".nav-links a.current:has-text('Status Overview')", timeout=DIALOG_TIMEOUT
        )
        print("    ✓ Status Overview is current after navigation")

        browser.close()
        print("✓ Navbar functionality test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 19: Status Page
# ──────────────────────────────────────────────────────────


def test_status_page():
    """Test that status.php displays correctly with all sections and column visibility controls."""
    with sync_playwright() as p:
        print("Starting status page test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to status page...")
        for attempt in range(3):
            try:
                page.goto(
                    f"{BASE_URL}/status.php?assumedid=testuser", timeout=NAV_TIMEOUT
                )
                page.wait_for_selector("h1", timeout=PAGE_LOAD_TIMEOUT)
                break
            except Exception:
                if attempt == 2:
                    raise
                print(f"    Retry {attempt + 1}...")
                time.sleep(2)

        print("  Checking page title...")
        assert "Hunt Status Overview" in page.locator("h1").inner_text()

        print("  Waiting for Vue app to mount...")
        page.wait_for_selector(".status-header", timeout=PAGE_LOAD_TIMEOUT)

        for section in ["Hunt Progress", "Status Breakdown", "Column Visibility"]:
            page.wait_for_selector(f"text={section}", timeout=DIALOG_TIMEOUT)
            print(f"    ✓ Found section: {section}")

        # Expand Column Visibility if collapsed
        content = page.locator(".column-visibility .info-box-content")
        if not content.is_visible():
            print("  Expanding Column Visibility...")
            page.evaluate(
                "() => { const h = document.querySelector('.column-visibility .info-box-header'); if (h) h.click(); }"
            )
            page.wait_for_selector(
                ".column-visibility .info-box-content",
                state="visible",
                timeout=DIALOG_TIMEOUT,
            )
            time.sleep(0.5)

        print("  Verifying all column toggle pills...")
        expected_columns = [
            "Round",
            "Status",
            "Doc (📊)",
            "Sheet #",
            "Chat (🗣️)",
            "Solvers (cur)",
            "Solvers (all)",
            "Location",
            "Tags",
            "Comment",
        ]

        page.wait_for_selector(".controls-section .filter", timeout=DIALOG_TIMEOUT)
        for col in expected_columns:
            assert (
                page.locator(f".controls-section .filter:text-is('{col}')").count() > 0
            ), f"Missing filter pill for column: {col}"
            print(f"    ✓ Found checkbox: {col}")

        print("  Testing column visibility toggle for each column...")
        for col in expected_columns:
            pill = page.locator(f".controls-section .filter:text-is('{col}')")

            # Ensure pill is ON (column visible) before testing toggle
            if not pill.evaluate("el => el.classList.contains('active')"):
                pill.click()
                time.sleep(0.3)

            hidden_before = page.locator("th.hidden-column").count()
            pill.click()
            time.sleep(0.3)
            hidden_after_hide = page.locator("th.hidden-column").count()
            assert hidden_after_hide > hidden_before, f"{col} column should be hidden"
            print(
                f"      ✓ {col} column hidden ({hidden_before} → {hidden_after_hide})"
            )

            pill.click()
            time.sleep(0.3)
            hidden_after_show = page.locator("th.hidden-column").count()
            assert (
                hidden_after_show == hidden_before
            ), f"{col} column should be visible again"
            print(
                f"      ✓ {col} column shown ({hidden_after_hide} → {hidden_after_show})"
            )

        # Test Show All
        print("  Testing 'Show All' pill...")
        for col in ["Round", "Location", "Tags"]:
            pill = page.locator(f".controls-section .filter:text-is('{col}')")
            if pill.evaluate("el => el.classList.contains('active')"):
                pill.click()
        time.sleep(0.3)

        page.locator(".controls-section .filter:text-is('Show All')").click()
        time.sleep(0.5)

        for col in expected_columns:
            assert page.locator(f".controls-section .filter:text-is('{col}')").evaluate(
                "el => el.classList.contains('active')"
            ), f"{col} pill should be active after 'Show All'"
        print("    ✓ All columns visible after 'Show All'")

        browser.close()
        print("✓ Status page test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 20: Solved Puzzles Excluded from Status Page
# ──────────────────────────────────────────────────────────


def test_solved_puzzles_excluded():
    """Test that solved puzzles don't appear in status.php tables."""
    with sync_playwright() as p:
        print("Starting solved puzzle exclusion test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to status page...")
        page.goto(
            f"{BASE_URL}/status.php?assumedid=testuser", wait_until="domcontentloaded"
        )
        page.wait_for_selector(".status-header", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(1)

        # Expand all sections
        print("  Ensuring all sections are expanded...")
        sections = page.locator(".section-header")
        for i in range(sections.count()):
            section = sections.nth(i)
            collapse_icon = section.locator(".collapse-icon")
            if collapse_icon.get_attribute(
                "class"
            ) and "collapsed" in collapse_icon.get_attribute("class"):
                section.click()
                time.sleep(0.5)

        # Find a puzzle to solve
        print("  Looking for a puzzle to solve...")
        puzzle_row = None
        overview_table = page.locator(".puzzle-table").nth(2)
        if overview_table.locator("table tr").count() > 1:
            puzzle_row = overview_table.locator("table tr").nth(1)
            print(f"    Found puzzle in Total Hunt Overview")
        else:
            noloc_table = page.locator(".puzzle-table").nth(0)
            if noloc_table.locator("table tr").count() > 1:
                puzzle_row = noloc_table.locator("table tr").nth(1)
                print(f"    Found puzzle in No Location")

        assert puzzle_row is not None, "No puzzles found in any table to test with"

        puzzle_name = puzzle_row.locator("td:nth-child(3) a").inner_text()
        puzzle_id = puzzle_row.get_attribute("id").split("-")[-1]
        print(f"    Puzzle: {puzzle_name} (ID: {puzzle_id})")

        total_before = page.locator("table tr[id^='puzzle-']").count()
        print(f"  Counting puzzles before solving: {total_before}")

        # Solve via API
        print(f"  Solving puzzle via API...")
        solve_result = page.evaluate(f"""
            async () => {{
                try {{
                    const csrf = (document.cookie.match(/(?:^|;\\s*)pb_csrf=([^;]*)/) || [])[1] || '';
                    const response = await fetch('./apicall.php?apicall=puzzle&apiparam1={puzzle_id}&apiparam2=answer', {{
                        method: 'POST',
                        headers: {{ 'Content-Type': 'application/json', 'X-PB-CSRF': csrf }},
                        body: JSON.stringify({{ answer: 'TESTANSWER' }})
                    }});
                    const data = await response.json();
                    return {{ success: response.ok, data: data }};
                }} catch (e) {{
                    return {{ success: false, error: e.toString() }};
                }}
            }}
        """)
        assert solve_result.get("success"), f"Failed to solve puzzle: {solve_result}"
        print(f"    ✓ Puzzle solved successfully")

        print("  Reloading page...")
        page.reload(wait_until="networkidle")
        time.sleep(1)

        total_after = page.locator("table tr[id^='puzzle-']").count()
        print(f"  Counting puzzles after solving: {total_after}")

        assert (
            total_after < total_before
        ), f"Puzzle count did not decrease ({total_before} → {total_after})"
        print(
            f"    ✓ Total visible puzzle count decreased by {total_before - total_after}"
        )

        remaining = page.locator(
            f"tr#puzzle-noloc-{puzzle_id}, tr#puzzle-overview-{puzzle_id}, tr#puzzle-sheet-{puzzle_id}"
        ).count()
        assert remaining == 0, f"Solved puzzle still appears in {remaining} table(s)"
        print(f"    ✓ Puzzle '{puzzle_name}' successfully removed from all tables")

        browser.close()
        print("✓ Solved puzzle exclusion test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 21: Accounts Management Page
# ──────────────────────────────────────────────────────────


def test_accounts_page():
    """Test that accounts.php renders correctly with expected sections and elements."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to accounts page as admin...")
        page.goto(
            f"{BASE_URL}/accounts.php?assumedid=testuser", wait_until="networkidle"
        )

        # Verify page loaded (not access denied)
        page.wait_for_selector("h1", timeout=DIALOG_TIMEOUT)
        title = page.locator("h1").inner_text()
        assert "Accounts Management" in title, f"Unexpected title: {title}"
        print(f"    ✓ Page title: {title}")

        # Verify navbar is rendered
        page.wait_for_selector(".nav-links", timeout=DIALOG_TIMEOUT)
        print("    ✓ Navbar rendered")

        # Verify accounts table is populated
        print("  Checking accounts table...")
        page.wait_for_selector("#accounts-table", timeout=DIALOG_TIMEOUT)
        solver_rows = page.locator("#accounts-table tbody tr").count()
        assert solver_rows > 0, "Accounts table has no data rows"
        print(f"    ✓ Accounts table has {solver_rows} solver row(s)")

        # Verify table headers include key columns
        print("  Checking table columns...")
        for col in ["Username", "Full Name", "PT", "PB"]:
            assert (
                page.locator(f"#accounts-table th:has-text('{col}')").count() > 0
            ), f"Missing column: {col}"
            print(f"    ✓ Found column: {col}")

        # Verify filter input exists
        filter_input = page.locator("#filter")
        assert filter_input.count() > 0, "Filter input not found"
        print("    ✓ Filter input present")

        # Verify delete modal exists (hidden)
        assert (
            page.locator("#delete-modal").count() > 0
        ), "Delete confirmation modal not found"
        print("    ✓ Delete confirmation modal present")

        # Test access denied for non-admin user
        print("  Testing access restriction for non-admin user...")
        page.goto(
            f"{BASE_URL}/accounts.php?assumedid=testsolver1", wait_until="networkidle"
        )
        denied_text = page.locator("body").inner_text()
        assert "ACCESS DENIED" in denied_text, "Non-admin user should see ACCESS DENIED"
        print("    ✓ Non-admin access correctly denied")

        browser.close()
        print("✓ Accounts management page test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 22: Config Page
# ──────────────────────────────────────────────────────────


def test_config_page():
    """Test that config.php renders correctly with warning modal, categories, and editing controls."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to config page as admin...")
        page.goto(f"{BASE_URL}/config.php?assumedid=testuser", wait_until="networkidle")

        # Verify warning modal appears on load
        print("  Checking for warning modal...")
        modal = page.locator("#warn-modal")
        assert modal.is_visible(), "Warning modal should be visible on page load"
        print("    ✓ Warning modal displayed")

        # Verify config content is hidden behind modal
        content = page.locator("#config-content")
        assert (
            not content.is_visible()
        ), "Config content should be hidden until modal dismissed"
        print("    ✓ Config content hidden behind modal")

        # Dismiss the warning modal
        print("  Dismissing warning modal...")
        page.click("#warn-modal button:has-text('I understand')")
        page.wait_for_selector("#config-content", state="visible", timeout=3000)
        print("    ✓ Modal dismissed, config content revealed")

        # Verify categories are rendered
        print("  Checking for config categories...")
        page_text = page.locator("#config-content").inner_text()

        for category in [
            "Current Hunt Adjustments",
            "General",
            "BigJimmy Bot",
            "Google Sheets & Drive",
            "Discord (Puzzcord)",
            "LLM & AI",
        ]:
            assert category in page_text, f"Missing category: {category}"
            print(f"    ✓ Found category: {category}")

        # Cross-reference: fetch all config keys from the API and verify each one
        # appears on the page (accounting for hidden/deprecated keys)
        print("  Cross-referencing config keys from API against rendered page...")
        api_config = requests.get(f"{API_URL}/config").json().get("config", {})
        api_keys = set(api_config.keys())

        # Get rendered config keys from the page's data-key attributes
        rendered_keys = set(page.evaluate("""
            () => Array.from(document.querySelectorAll('#config-content .config-row[data-key]'))
                        .map(row => row.dataset.key)
        """))

        # Known hidden keys (deprecated, intentionally not shown)
        hidden_keys = {
            "LDAP_ADMINDN",
            "LDAP_ADMINPW",
            "LDAP_DOMAIN",
            "LDAP_HOST",
            "LDAP_LDAP0",
            "SHEETS_ADDON_REFRESH_HEADERS",
            "SHEETS_ADDON_COOKIES",
            "SHEETS_ADDON_INVOKE_PARAMS",
            "BIGJIMMY_PUZZLEPAUSETIME",
        }

        missing_from_page = api_keys - rendered_keys - hidden_keys
        extra_on_page = rendered_keys - api_keys

        print(
            f"    API has {len(api_keys)} keys, page renders {len(rendered_keys)} rows, {len(hidden_keys)} intentionally hidden"
        )
        assert (
            len(missing_from_page) == 0
        ), f"Config keys in API but NOT on page: {missing_from_page}"
        print(
            f"    ✓ All {len(api_keys - hidden_keys)} visible config keys accounted for on the page"
        )

        if extra_on_page:
            print(
                f"    ⚠ Page has keys not in API (may be added via UI): {extra_on_page}"
            )

        # Verify config rows exist
        config_rows = page.locator("#config-content .config-row").count()
        print(f"    ✓ Found {config_rows} config rows")
        assert config_rows > 5, f"Expected more than 5 config rows, found {config_rows}"

        # Verify Save/Revert buttons exist
        save_buttons = page.locator("#config-content button:has-text('Save')").count()
        revert_buttons = page.locator(
            "#config-content button:has-text('Revert')"
        ).count()
        assert save_buttons > 0, "No Save buttons found"
        assert revert_buttons > 0, "No Revert buttons found"
        print(f"    ✓ Found {save_buttons} Save and {revert_buttons} Revert buttons")

        # Verify structured editors exist
        print("  Checking for structured editors...")
        assert (
            page.locator("text=STATUS_METADATA").count() > 0
        ), "Missing STATUS_METADATA editor"
        assert (
            page.locator("text=METRICS_METADATA").count() > 0
        ), "Missing METRICS_METADATA editor"
        print("    ✓ Structured editors present")

        # Test access denied for non-admin user
        print("  Testing access restriction for non-admin user...")
        page.goto(
            f"{BASE_URL}/config.php?assumedid=testsolver1", wait_until="networkidle"
        )
        denied_text = page.locator("body").inner_text()
        assert "ACCESS DENIED" in denied_text, "Non-admin user should see ACCESS DENIED"
        print("    ✓ Non-admin access correctly denied")

        browser.close()
        print("✓ Config page test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 30: Config Secret Display and Redaction Chain
# ──────────────────────────────────────────────────────────


def test_config_secret_display():
    """Verify the config-secret trust chain end-to-end:

    - admin config.php shows REAL secret values (via the internal token)
    - the huntinfo payload shipped to every browser is redacted
    - apicall.php?apicall=config is puzztech-gated and, even for admins,
      returns redacted values (the proxy never attaches the token on GET)
    """
    SENTINEL = "********"
    token = get_internal_token()
    assert (
        token
    ), "INTERNAL_TOKEN missing (env or puzzleboss.yaml) — cannot run secret display test"

    # Plant a secret-pattern key (heuristic-classified) and an innocuously
    # named key protected only by the secret flag
    secret_key = "TEST_UI_SECRET_TOKEN"
    secret_val = f"ui-secret-{int(time.time()) % 100000}"
    flag_key = "TEST_UI_FLAGGED_PLAIN"
    flag_val = f"ui-flagged-{int(time.time()) % 100000}"
    print(f"  Planting {secret_key} (heuristic) and {flag_key} (flag-only) via API...")
    requests.post(
        f"{API_URL}/config", json={"cfgkey": secret_key, "cfgval": secret_val}
    ).raise_for_status()
    requests.post(
        f"{API_URL}/config",
        json={"cfgkey": flag_key, "cfgval": flag_val, "secret": True},
    ).raise_for_status()
    long_key = "TEST_UI_LONG_SECRET_TOKEN"
    long_val = (
        "{" + ", ".join(f'"k{i}": "long-secret-value-{i}"' for i in range(12)) + "}"
    )
    requests.post(
        f"{API_URL}/config", json={"cfgkey": long_key, "cfgval": long_val}
    ).raise_for_status()

    # 1. Admin page must display the REAL values (readapi_internal chain),
    #    with masking and the secret toggle driven by the server's secret_keys
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Loading config.php as puzztech admin...")
        page.goto(f"{BASE_URL}/config.php?assumedid=testuser", wait_until="networkidle")
        page.click("#warn-modal button:has-text('I understand')")
        page.wait_for_selector("#config-content", state="visible", timeout=3000)

        for key, val, kind in (
            (secret_key, secret_val, "heuristic"),
            (flag_key, flag_val, "flag-only"),
        ):
            field = page.locator(f'.config-input[data-key="{key}"]')
            assert field.count() > 0, f"{key} not rendered on config page"
            displayed = field.input_value()
            assert displayed == val, (
                f"Admin page shows {displayed!r} for {key} ({kind}), expected the real "
                f"value {val!r} — readapi_internal token chain is broken"
            )
            # Both are secret (one by name, one by flag) → masked password input
            input_type = field.get_attribute("type")
            assert (
                input_type == "password"
            ), f"{key} ({kind}) should render click-to-reveal (type=password), got {input_type!r}"
        print("    ✓ Admin page displays real values, masked per server classification")

        # A long secret (like SERVICE_ACCOUNT_JSON) needs a textarea, which
        # cannot be a password field: it must stay hidden until asked for.
        long_field = page.locator(f'.config-input[data-key="{long_key}"]')
        assert long_field.count() > 0, f"{long_key} not rendered on config page"
        assert (
            not long_field.is_visible()
        ), "a long secret value is shown on the page without being asked for"
        assert (
            long_field.input_value() == long_val
        ), "long secret value not carried by the page"
        page.locator(f'.config-input[data-key="{long_key}"]').locator(
            "xpath=preceding-sibling::button[1]"
        ).click()
        assert long_field.is_visible(), "Show to edit did not reveal the long secret"
        page.locator(f'.config-input[data-key="{long_key}"]').locator(
            "xpath=preceding-sibling::button[1]"
        ).click()
        assert not long_field.is_visible(), "Hide did not hide the long secret again"
        print("    ✓ Long secret hidden until asked for, reveals and hides")

        # Secret toggle state: heuristic key locked (disabled), flagged key editable
        heuristic_toggle = page.locator(f'.secret-flag-input[data-key="{secret_key}"]')
        assert heuristic_toggle.is_checked(), f"{secret_key} toggle should be checked"
        assert (
            heuristic_toggle.is_disabled()
        ), f"{secret_key} toggle should be locked — name pattern enforces redaction"
        flag_toggle = page.locator(f'.secret-flag-input[data-key="{flag_key}"]')
        assert flag_toggle.is_checked(), f"{flag_key} toggle should be checked"
        assert (
            flag_toggle.is_enabled()
        ), f"{flag_key} toggle should be operator-editable"
        print("    ✓ Secret toggles: pattern-enforced locked, flag-only editable")
        browser.close()

    # 1b. Flag-only key must be redacted for unauthenticated API readers
    plain = requests.get(f"{API_URL}/config").json()["config"]
    assert (
        plain.get(flag_key) == SENTINEL
    ), f"Flag-only key {flag_key} leaked through unauthenticated /config: {plain.get(flag_key)!r}"
    print("    ✓ Flag-only key redacted on the public API surface")

    # 2. huntinfo (what every solver's browser receives) must be redacted
    print("  Checking huntinfo payload is redacted...")
    hi = requests.get(
        f"{BASE_URL}/apicall.php?apicall=huntinfo&assumedid=testsolver1"
    ).json()
    hi_val = hi.get("config", {}).get(secret_key)
    assert hi_val == SENTINEL, f"huntinfo leaked secret to browser: {hi_val!r}"
    print("    ✓ huntinfo config is redacted for solvers")

    # 3. apicall config proxy: 403 for non-puzztech
    print("  Checking apicall config gate for non-admin...")
    r = requests.get(f"{BASE_URL}/apicall.php?apicall=config&assumedid=testsolver1")
    assert (
        r.status_code == 403
    ), f"Non-puzztech GET apicall=config should 403, got {r.status_code}"
    print("    ✓ Non-admin proxy config read denied (403)")

    # 4. apicall config proxy for admins: allowed but STILL redacted
    #    (the proxy never attaches the internal token — only server-rendered
    #    pages that need secrets do)
    print("  Checking apicall config is redacted even for admins...")
    r = requests.get(f"{BASE_URL}/apicall.php?apicall=config&assumedid=testuser")
    assert r.status_code == 200, f"Admin GET apicall=config failed: {r.status_code}"
    proxy_val = r.json().get("config", {}).get(secret_key)
    assert proxy_val == SENTINEL, (
        f"apicall proxy returned unredacted secret {proxy_val!r} — "
        f"the browser must never receive real secret values"
    )
    print(
        "    ✓ Admin proxy read is redacted (secrets never reach the browser via JSON)"
    )

    print("✓ Config secret display and redaction chain test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 23: Privilege Assignment and Gear Visibility
# ──────────────────────────────────────────────────────────


def test_admin_hunt_archives_box():
    """admin.php's Hunt Archives box collapses like the rest of the UI and
    starts closed.

    Docker has no AWS credentials, so the API cannot reach S3 and the box
    renders its unavailable state. That is the point worth testing here: the
    box must still appear, stay collapsed, and open on click rather than
    breaking the page when the archive store is unreachable.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        print("  Navigating to admin page...")
        page.goto(f"{BASE_URL}/admin.php?assumedid=testuser", wait_until="networkidle")

        header = page.locator(
            ".info-box-header", has=page.locator("h3:text('Hunt Archives')")
        )
        assert header.count() == 1, "Hunt Archives box not found on admin.php"
        print("    ✓ Hunt Archives box present")

        icon = header.locator(".collapse-icon")
        assert icon.count() == 1, "Hunt Archives header has no collapse icon"
        body = page.locator(".info-box-content").filter(
            has_text="Each hunt reset writes a snapshot"
        )
        assert body.count() == 1, "Hunt Archives content container not found"

        # Collapsed by default.
        assert not body.is_visible(), "Hunt Archives should start collapsed"
        assert "collapsed" in (
            icon.get_attribute("class") or ""
        ), "Collapse icon should carry the collapsed class while closed"
        print("    ✓ Starts collapsed, icon rotated")

        header.click()
        page.wait_for_timeout(300)
        assert body.is_visible(), "Hunt Archives should open when the header is clicked"
        assert "collapsed" not in (
            icon.get_attribute("class") or ""
        ), "Collapse icon should lose the collapsed class when open"
        print("    ✓ Expands on click")

        # Without AWS credentials the API cannot list; the box must say so
        # rather than rendering an empty or broken table.
        text = body.inner_text()
        assert (
            "Archives unavailable" in text
            or "No archives yet" in text
            or "Download" in text
        ), f"Unexpected archive box content: {text[:200]}"
        print("    ✓ Reports archive availability cleanly")

        header.click()
        page.wait_for_timeout(300)
        assert (
            not body.is_visible()
        ), "Hunt Archives should close again on a second click"
        print("    ✓ Collapses again")

        browser.close()


def test_status_location_immediate():
    """Setting a location on status.php shows up immediately and survives
    the next poll.

    xyzloc deliberately does not invalidate the /all cache (15s TTL). The
    page used to refetch right after saving and read the OLD value back, so
    the edit looked lost for up to 15 seconds. It now applies the edit
    locally and keeps it on top of fetched data until the cache catches up.
    Docker runs with Redis on, so this genuinely exercises the stale path.
    """
    import time as _time

    puzzle_name = f"LocImmediate{int(_time.time()) % 100000}"
    location = "Room 4-231"
    puzzle_id = None

    print("  Creating a puzzle with no location...")
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "LocTestRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    requests.post(
        f"{API_URL}/puzzles",
        json={
            "puzzle": {
                "name": puzzle_name,
                "round_id": rounds[0]["id"],
                "puzzle_uri": "https://example.com/locimmediate",
            }
        },
    )
    for pz in requests.get(f"{API_URL}/puzzles").json().get("puzzles", []):
        if pz["name"] == puzzle_name:
            puzzle_id = pz["id"]
    assert puzzle_id, "test puzzle was not created"
    print(f"    ✓ Puzzle {puzzle_id} created")

    try:
        # Make sure the /all blob exists and contains the empty location, so a
        # naive refetch after saving would return stale data.
        requests.get(f"{API_URL}/all")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(
                f"{BASE_URL}/status.php?assumedid=testuser", wait_until="networkidle"
            )
            page.wait_for_selector(".status-header", timeout=PAGE_LOAD_TIMEOUT)

            noloc_row = page.locator(f"#puzzle-noloc-{puzzle_id}")
            if noloc_row.count() == 0 or not noloc_row.is_visible():
                header = page.locator(
                    ".puzzle-table .info-box-header", has_text="Missing Location"
                )
                header.click()
            page.wait_for_selector(
                f"#puzzle-noloc-{puzzle_id}", state="visible", timeout=DIALOG_TIMEOUT
            )
            print("    ✓ Puzzle listed under Missing Location")

            print("  Setting the location...")
            noloc_row.locator(".col-location input").fill(location)
            noloc_row.locator(".col-location input").press("Enter")

            # Immediately (well under the 15s cache TTL): gone from the
            # missing-location table, shown with its location in the overview.
            page.wait_for_selector(
                f"#puzzle-noloc-{puzzle_id}", state="detached", timeout=1500
            )
            overview_row = page.locator(f"#puzzle-overview-{puzzle_id}")
            page.wait_for_selector(
                f"#puzzle-overview-{puzzle_id} .col-location .cell-display",
                timeout=1500,
            )
            shown = (
                overview_row.locator(".col-location .cell-display").inner_text().strip()
            )
            assert (
                shown == location
            ), f"Expected {location!r} shown right away, got {shown!r}"
            print(
                "    ✓ Location visible immediately, puzzle left the missing-location table"
            )

            # The server really has it (this endpoint reads the DB, not the cache).
            server = requests.get(f"{API_URL}/puzzles/{puzzle_id}").json()
            server_loc = (server.get("puzzle") or server).get("xyzloc")
            assert server_loc == location, f"Server has {server_loc!r}"
            print("    ✓ Write reached the database")

            # The page polls /all every 5s. Within the TTL that poll returns the
            # stale blob; the local edit must not be clobbered by it.
            page.wait_for_timeout(6000)
            still = overview_row.locator(".col-location .cell-display")
            assert (
                still.count() == 1 and still.inner_text().strip() == location
            ), "Location was clobbered by a poll that read the stale cache"
            assert (
                page.locator(f"#puzzle-noloc-{puzzle_id}").count() == 0
            ), "Puzzle reappeared in the missing-location table after a poll"
            print("    ✓ Survives the next poll against the stale cache")

            # Width: the page itself never scrolls sideways; each table box
            # contains its own overflow like every other info box.
            no_hscroll = page.evaluate(
                "() => document.documentElement.scrollWidth <= document.documentElement.clientWidth"
            )
            assert no_hscroll, "status.php has a horizontal page scrollbar"
            boxes = page.locator(".puzzle-table")
            assert boxes.count() >= 2, "expected the puzzle tables on the page"
            for i in range(boxes.count()):
                cs = boxes.nth(i).evaluate(
                    "el => ({ox: getComputedStyle(el).overflowX, box: el.classList.contains('info-box')})"
                )
                assert cs["box"], "puzzle table is not styled as an info-box"
                assert (
                    cs["ox"] == "auto"
                ), f"puzzle table overflow-x is {cs['ox']}, not auto"
            print("    ✓ Tables are contained boxes; no page-level horizontal scroll")

            browser.close()
    finally:
        try:
            r = requests.delete(f"{API_URL}/deletepuzzle/{puzzle_name}")
            print(
                "    ✓ Test puzzle removed"
                if r.ok
                else f"    Warning: cleanup returned {r.status_code}"
            )
        except Exception as e:
            print(f"    Warning: cleanup failed: {e}")


def test_dashboard_edits_immediate():
    """Comments and solver assignment made on index.php show up immediately
    and survive the next poll.

    Neither write invalidates the /all cache (15s TTL). The card modals
    used to trigger a refetch that read the OLD value back, so the edit
    looked lost. The card now reports the edit to the dashboard, which keeps
    it on top of fetched data until the cache catches up. Docker runs with
    Redis on, so this genuinely exercises the stale path.
    """
    import time as _time

    puzzle_name = f"DashEdit{int(_time.time()) % 100000}"
    comment = "optimistic comment check"
    solver_name = "testuser"
    puzzle_id = None

    print("  Creating a puzzle...")
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "DashEditRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    requests.post(
        f"{API_URL}/puzzles",
        json={
            "puzzle": {
                "name": puzzle_name,
                "round_id": rounds[0]["id"],
                "puzzle_uri": "https://example.com/dashedit",
            }
        },
    )
    for pz in requests.get(f"{API_URL}/puzzles").json().get("puzzles", []):
        if pz["name"] == puzzle_name:
            puzzle_id = pz["id"]
    assert puzzle_id, "test puzzle was not created"
    print(f"    ✓ Puzzle {puzzle_id} created")

    def icon_title(page, index):
        return (
            get_puzzle_icons(find_puzzle(page, puzzle_name))[index].get_attribute(
                "title"
            )
            or ""
        )

    def wait_title_contains(page, index, needle, seconds):
        deadline = _time.time() + seconds
        last = ""
        while _time.time() < deadline:
            last = icon_title(page, index)
            if needle in last:
                return last
            page.wait_for_timeout(100)
        raise AssertionError(
            f"expected {needle!r} in icon {index} title within {seconds}s, got {last!r}"
        )

    try:
        # Warm the /all blob with the pre-edit state.
        requests.get(f"{API_URL}/all")

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            goto_main(page)
            page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

            # --- Comment via the note-tags modal (icon 4) ---
            print("  Adding a comment via the card modal...")
            get_puzzle_icons(find_puzzle(page, puzzle_name))[4].click()
            page.wait_for_selector("dialog textarea", timeout=DIALOG_TIMEOUT)
            page.locator("dialog textarea").fill(comment)
            save_and_close_dialog(page)

            wait_title_contains(page, 4, comment, 1.5)
            print("    ✓ Comment visible on the card immediately")
            server = requests.get(f"{API_URL}/puzzles/{puzzle_id}").json()
            assert (server.get("puzzle") or server).get(
                "comments"
            ) == comment, "comment did not reach the database"
            print("    ✓ Write reached the database")

            # --- Assignment via the workstate modal (icon 1) ---
            print("  Claiming the puzzle via the card modal...")
            claim_puzzle(page, find_puzzle(page, puzzle_name))
            wait_title_contains(page, 1, solver_name, 1.5)
            print("    ✓ Solver shown on the card immediately")

            # A poll happens every 5s and, inside the TTL, returns the stale
            # blob. Neither edit may be clobbered by it.
            page.wait_for_timeout(6000)
            assert comment in icon_title(
                page, 4
            ), "comment was clobbered by a poll that read the stale cache"
            assert solver_name in icon_title(
                page, 1
            ), "assignment was clobbered by a poll that read the stale cache"
            print("    ✓ Both survive the next poll against the stale cache")

            browser.close()
    finally:
        try:
            r = requests.delete(f"{API_URL}/deletepuzzle/{puzzle_name}")
            print(
                "    ✓ Test puzzle removed"
                if r.ok
                else f"    Warning: cleanup returned {r.status_code}"
            )
        except Exception as e:
            print(f"    Warning: cleanup failed: {e}")


def test_activity_deleted_label():
    """Activity rows whose puzzle was deleted say DELETED, not just a dash.

    Activity deliberately outlives its puzzle (no cascade). The API returns
    the orphan's puzzle_id with a null name, and the page must show that as
    a deleted puzzle rather than as an event with no puzzle at all.
    """
    import time as _time

    puzzle_name = f"Orphan{int(_time.time()) % 100000}"
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "OrphanRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    requests.post(
        f"{API_URL}/puzzles",
        json={
            "puzzle": {
                "name": puzzle_name,
                "round_id": rounds[0]["id"],
                "puzzle_uri": "https://example.com/orphan",
            }
        },
    )
    puzzle_id = next(
        p["id"]
        for p in requests.get(f"{API_URL}/puzzles").json()["puzzles"]
        if p["name"] == puzzle_name
    )

    # A puzzle created straight through the API has no activity of its own
    # yet, so give it some; a comment logs a 'comment' row against this id.
    # source must be one the page's source filter knows, or the row is hidden.
    r = requests.post(
        f"{API_URL}/puzzles/{puzzle_id}/comments",
        json={"comments": "about to be orphaned", "source": "puzzleboss"},
    )
    assert r.ok, f"comment write failed: {r.status_code} {r.text[:120]}"
    before = (
        requests.get(f"{API_URL}/activitysearch", params={"puzzle_id": puzzle_id})
        .json()
        .get("activity", [])
    )
    assert before, f"puzzle {puzzle_id} has no activity rows to orphan"

    print(
        f"  Created puzzle {puzzle_id} with {len(before)} activity rows; deleting it..."
    )
    r = requests.delete(f"{API_URL}/deletepuzzle/{puzzle_name}")
    assert r.ok, f"deletepuzzle failed: {r.status_code} {r.text[:120]}"
    after = (
        requests.get(f"{API_URL}/activitysearch", params={"puzzle_id": puzzle_id})
        .json()
        .get("activity", [])
    )
    assert after and all(
        row["puzzle_name"] is None for row in after
    ), "activity must outlive the puzzle with a null name (that is what the label renders)"
    print(f"    orphan rows: {[(row['type'], row['source']) for row in after]}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testuser", wait_until="networkidle"
        )
        page.wait_for_selector(".activity-table tbody tr", timeout=PAGE_LOAD_TIMEOUT)

        # On load the page filters to the viewer's own activity. The orphan's
        # comment row belongs to the system solver, so clear the solver filter
        # (and widen types/sources) the way anyone hunting for an old row would.
        solver_box = page.locator("input[list='solverlist']")
        solver_box.fill("")
        solver_box.dispatch_event("change")
        for i in range(page.locator(".filter-action:has-text('Select All')").count()):
            page.locator(".filter-action:has-text('Select All')").nth(i).click()
        page.locator("button:has-text('Search')").click()

        # Wait for THIS puzzle's label, not just for rows.
        mine = f".deleted-puzzle[title*='Puzzle ID {puzzle_id} ']"
        try:
            page.wait_for_selector(mine, timeout=DIALOG_TIMEOUT)
        except PlaywrightTimeout:
            rows = page.locator(".activity-table tbody tr")
            shown = [
                rows.nth(i).inner_text().replace("\n", " | ")[:100]
                for i in range(min(rows.count(), 5))
            ]
            raise AssertionError(
                f"no DELETED label for puzzle {puzzle_id}; {rows.count()} rows shown, first: {shown}"
            )
        labels = page.locator(".deleted-puzzle")
        assert page.locator(mine).first.inner_text().strip() == "DELETED"
        assert all(
            labels.nth(i).inner_text().strip() == "DELETED"
            for i in range(labels.count())
        )
        print(
            f"    ✓ Orphaned activity for puzzle {puzzle_id} shows DELETED with the id on hover"
        )
        browser.close()


def test_csrf_rejection():
    """Mutating requests without the CSRF token are refused.

    Every mutating call through apicall.php, and every classic form POST,
    depends on the pb_csrf double-submit cookie. Nothing showed that the
    check actually rejects anything — a removed check would have passed CI
    silently. These requests go through the browser context (so the session
    and the cookie are real) but deliberately omit or corrupt the token.
    """
    puzzle_name = f"CsrfTest{int(time.time()) % 100000}"
    rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    if not rounds:
        requests.post(f"{API_URL}/rounds", json={"name": "CsrfTestRound"})
        rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
    requests.post(
        f"{API_URL}/puzzles",
        json={
            "puzzle": {
                "name": puzzle_name,
                "round_id": rounds[0]["id"],
                "puzzle_uri": "https://example.com/csrf",
            }
        },
    )
    puzzle_id = next(
        p["id"]
        for p in requests.get(f"{API_URL}/puzzles").json()["puzzles"]
        if p["name"] == puzzle_name
    )

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            # Load a page so the pb_csrf cookie is set for this context.
            page.goto(
                f"{BASE_URL}/index.php?assumedid=testuser", wait_until="networkidle"
            )
            cookies = {c["name"]: c["value"] for c in page.context.cookies()}
            token = cookies.get("pb_csrf", "")
            assert token, "pb_csrf cookie was not set on page load"
            print("    ✓ pb_csrf cookie present")

            url = (
                f"{BASE_URL}/apicall.php?apicall=puzzle&apiparam1={puzzle_id}"
                f"&apiparam2=comments"
            )
            body = {"comments": "csrf probe"}

            # 1. No header at all.
            r = page.request.post(url, data=body)
            assert r.status == 403, f"missing CSRF header should be 403, got {r.status}"
            assert "CSRF" in r.text(), f"unexpected body: {r.text()[:120]}"
            print("    ✓ Missing X-PB-CSRF header rejected (403)")

            # 2. Header present but wrong.
            r = page.request.post(
                url, data=body, headers={"X-PB-CSRF": "not-the-token"}
            )
            assert r.status == 403, f"wrong CSRF header should be 403, got {r.status}"
            print("    ✓ Wrong X-PB-CSRF header rejected (403)")

            # 3. The correct token is accepted, so the check is not simply
            #    refusing everything.
            r = page.request.post(url, data=body, headers={"X-PB-CSRF": token})
            assert (
                r.status == 200
            ), f"correct CSRF header should succeed, got {r.status}"
            print("    ✓ Correct token accepted")

            # 4. DELETE is mutating too.
            r = page.request.delete(
                f"{BASE_URL}/apicall.php?apicall=deletepuzzle&apiparam1={puzzle_name}"
            )
            assert r.status == 403, f"DELETE without CSRF should be 403, got {r.status}"
            print("    ✓ DELETE without the token rejected (403)")

            # 5. A pure read stays exempt.
            r = page.request.get(f"{BASE_URL}/apicall.php?apicall=all")
            assert r.status == 200, f"GET should not require CSRF, got {r.status}"
            print("    ✓ Reads remain exempt")

            # 6. Classic form POST: pb_verify_csrf() guards the form pages.
            #    The page only reaches that check when the submit field is
            #    present, so send the real field names, minus the csrf one.
            round_name = f"CsrfRound{int(time.time()) % 10000}"
            r = page.request.post(
                f"{BASE_URL}/addround.php",
                form={"submit": "Add Round", "name": round_name},
            )
            assert (
                r.status == 403
            ), f"form POST without a csrf field should be 403, got {r.status}"
            assert (
                "CSRF" in r.text()
            ), f"form rejection should name CSRF; got {r.text()[:160]}"
            rounds_after = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
            assert not any(
                rd["name"] == round_name for rd in rounds_after
            ), "the rejected form POST must not have created a round"
            print(
                "    ✓ Form POST without the hidden csrf field rejected (403), no round created"
            )

            # The comment write in step 3 really happened.
            server = requests.get(f"{API_URL}/puzzles/{puzzle_id}").json()
            assert (server.get("puzzle") or server).get(
                "comments"
            ) == "csrf probe", "the accepted request should have taken effect"
            print("    ✓ The accepted request did take effect")

            browser.close()
    finally:
        r = requests.delete(f"{API_URL}/deletepuzzle/{puzzle_name}")
        print(
            "    ✓ Test puzzle removed"
            if r.ok
            else f"    Warning: cleanup returned {r.status_code}"
        )


def test_backup_download_gates():
    """www/backupdownload.php is the outermost gate on the hunt archives.

    The same S3 prefix holds the SQL dumps, whose config table contains
    SERVICE_ACCOUNT_JSON — the Workspace service account key with
    Domain-Wide Delegation. Three layers keep those out of the web tier:
    the ECS task role is scoped to *.csv.gz, pbrest allowlists two
    filenames, and this page allowlists them again after a puzztech check.
    Only this page's layer is reachable from a browser, and it had no test.

    Docker has no AWS credentials, so a permitted request fails at the API
    rather than returning a CSV. That is fine: what matters is that a
    refused request is refused before the API is ever called, and that the
    refusal is never a 200.
    """
    denied_msg = "restricted to the puzztech role"

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        # --- not puzztech: refused regardless of what is asked for ---
        page = browser.new_page()
        page.goto(
            f"{BASE_URL}/index.php?assumedid=testsolver1", wait_until="networkidle"
        )
        r = page.request.get(
            f"{BASE_URL}/backupdownload.php?assumedid=testsolver1"
            f"&ts=20260101_000000&file=activity.csv"
        )
        assert r.status == 403, f"non-puzztech should get 403, got {r.status}"
        assert denied_msg in r.text(), f"unexpected body: {r.text()[:120]}"
        print("    ✓ Non-puzztech refused (403)")

        # A non-puzztech user must not even be able to name a SQL dump.
        r = page.request.get(
            f"{BASE_URL}/backupdownload.php?assumedid=testsolver1"
            f"&ts=20260101_000000&file=full_database_backup.sql"
        )
        assert r.status == 403, f"privilege check must come first, got {r.status}"
        print("    ✓ Privilege checked before the filename allowlist")
        page.close()

        # --- puzztech: allowlist still applies ---
        page = browser.new_page()
        page.goto(f"{BASE_URL}/admin.php?assumedid=testuser", wait_until="networkidle")
        base = f"{BASE_URL}/backupdownload.php?assumedid=testuser"

        for bad_file in [
            "full_database_backup.sql",
            "full_database_backup.sql.gz",
            "config.sql",
            "solver.sql",
            "activity.csv.gz",
            "../../etc/passwd",
            "activity.csv%00.sql",
        ]:
            r = page.request.get(f"{base}&ts=20260101_000000&file={bad_file}")
            assert r.status == 400, f"{bad_file!r} should be 400, got {r.status}"
            assert (
                "Invalid archive request" in r.text()
            ), f"unexpected body for {bad_file!r}"
        print("    ✓ Every SQL dump and traversal attempt rejected (400)")

        for bad_ts in ["../..", "2026 0101", "ts/with/slash", "a" * 65, ""]:
            r = page.request.get(f"{base}&ts={bad_ts}&file=activity.csv")
            assert (
                r.status == 400
            ), f"timestamp {bad_ts!r} should be 400, got {r.status}"
        print("    ✓ Malformed timestamps rejected (400)")

        # A permitted request passes the page's own gates and reaches the API.
        # Without AWS credentials that fails upstream — but it must never be a
        # 200, and must never be the page's own 400/403.
        r = page.request.get(f"{base}&ts=20260101_000000&file=activity.csv")
        assert (
            r.status != 200
        ), "no archive exists in Docker; a 200 would mean something leaked"
        assert r.status not in (
            400,
            403,
        ), f"a permitted request should pass this page's gates, got {r.status}"
        body = r.text()
        assert (
            "SERVICE_ACCOUNT_JSON" not in body and "BEGIN PRIVATE KEY" not in body
        ), "response must never carry dump contents"
        print(
            f"    ✓ Permitted request passed the page's gates and failed upstream ({r.status})"
        )

        browser.close()


def test_privilege_and_gear_visibility():
    """Test assigning and revoking privileges, and verify that gear icon
    visibility and admin page access are correctly gated on those privileges."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Create test data: a round and a puzzle so we can check gear visibility
        round_name = create_round_via_ui(page, "Priv Test Round")["name"]
        puzzle_name = create_puzzle_via_ui(page, "Priv Test Puzzle", round_name)["name"]

        # Step 1: Verify non-admin user has NO gear icon
        print("  Step 1: Non-admin user should NOT see gear icon...")
        page.goto(
            f"{BASE_URL}/index.php?assumedid=testsolver1", wait_until="networkidle"
        )
        page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        puzzle_elem = find_puzzle(page, puzzle_name)
        icons = get_puzzle_icons(puzzle_elem)
        has_settings = any(
            icon.get_attribute("title")
            and "settings" in icon.get_attribute("title").lower()
            for icon in icons
        )
        # Also check if any icon opens a puzzle-settings dialog
        gear_icon_count = page.locator(
            f".puzzle:has-text('{puzzle_name}') dialog select#puzzle-round"
        ).count()
        # Simpler: just check for the ⚙️ icon in puzzle icons
        puzzle_html = puzzle_elem.inner_html()
        has_gear = "⚙️" in puzzle_html or "puzzle-settings" in puzzle_html
        assert not has_gear, "Non-admin user should NOT see gear (⚙️) icon"
        print("    ✓ Non-admin user: no gear icon")

        # Step 2: Verify non-admin user is blocked from admin pages
        print("  Step 2: Non-admin user should be blocked from admin pages...")
        page.goto(
            f"{BASE_URL}/admin.php?assumedid=testsolver1", wait_until="networkidle"
        )
        assert (
            "ACCESS DENIED" in page.locator("body").inner_text()
        ), "Non-admin should be denied admin.php"
        print("    ✓ admin.php: ACCESS DENIED")

        page.goto(
            f"{BASE_URL}/accounts.php?assumedid=testsolver1", wait_until="networkidle"
        )
        assert (
            "ACCESS DENIED" in page.locator("body").inner_text()
        ), "Non-admin should be denied accounts.php"
        print("    ✓ accounts.php: ACCESS DENIED")

        page.goto(
            f"{BASE_URL}/config.php?assumedid=testsolver1", wait_until="networkidle"
        )
        assert (
            "ACCESS DENIED" in page.locator("body").inner_text()
        ), "Non-admin should be denied config.php"
        print("    ✓ config.php: ACCESS DENIED")

        # Step 3: Grant puzztech privilege via API
        print("  Step 3: Granting puzztech privilege to testsolver1...")
        # Look up solver ID
        solver_data = requests.get(f"{API_URL}/solvers/byname/testsolver1").json()
        solver_id = solver_data["solver"]["id"]

        grant_result = requests.post(
            f"{API_URL}/rbac/puzztech/{solver_id}", json={"allowed": "YES"}
        )
        assert grant_result.ok, f"Failed to grant puzztech: {grant_result.text}"
        print(f"    ✓ puzztech granted to testsolver1 (id={solver_id})")

        # Step 4: Verify admin user NOW sees gear icon
        print("  Step 4: Newly privileged user should see gear icon...")
        page.goto(
            f"{BASE_URL}/index.php?assumedid=testsolver1", wait_until="networkidle"
        )
        page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        puzzle_elem = find_puzzle(page, puzzle_name)
        puzzle_html = puzzle_elem.inner_html()
        has_gear = "⚙️" in puzzle_html
        assert has_gear, "Newly privileged user SHOULD see gear (⚙️) icon"
        print("    ✓ Privileged user: gear icon visible")

        # Step 5: Verify admin pages now accessible
        print("  Step 5: Privileged user should access admin pages...")
        page.goto(
            f"{BASE_URL}/admin.php?assumedid=testsolver1", wait_until="networkidle"
        )
        admin_text = page.locator("body").inner_text()
        assert (
            "ACCESS DENIED" not in admin_text
        ), "Privileged user should access admin.php"
        assert "Super Admin" in admin_text, "admin.php should show Super Admin content"
        print("    ✓ admin.php: accessible")

        page.goto(
            f"{BASE_URL}/accounts.php?assumedid=testsolver1", wait_until="networkidle"
        )
        assert (
            "ACCESS DENIED" not in page.locator("body").inner_text()
        ), "Privileged user should access accounts.php"
        print("    ✓ accounts.php: accessible")

        page.goto(
            f"{BASE_URL}/config.php?assumedid=testsolver1", wait_until="networkidle"
        )
        assert (
            "ACCESS DENIED" not in page.locator("body").inner_text()
        ), "Privileged user should access config.php"
        print("    ✓ config.php: accessible")

        # Step 6: Revoke privilege and verify gear icon disappears
        print("  Step 6: Revoking puzztech privilege...")
        revoke_result = requests.post(
            f"{API_URL}/rbac/puzztech/{solver_id}", json={"allowed": "NO"}
        )
        assert revoke_result.ok, f"Failed to revoke puzztech: {revoke_result.text}"
        print("    ✓ puzztech revoked")

        print("  Verifying gear icon removed after privilege revocation...")
        page.goto(
            f"{BASE_URL}/index.php?assumedid=testsolver1", wait_until="networkidle"
        )
        page.wait_for_selector(f"text={puzzle_name}", timeout=PAGE_LOAD_TIMEOUT)

        puzzle_elem = find_puzzle(page, puzzle_name)
        puzzle_html = puzzle_elem.inner_html()
        has_gear = "⚙️" in puzzle_html
        assert (
            not has_gear
        ), "User without privileges should NOT see gear icon after revocation"
        print("    ✓ Gear icon removed after privilege revocation")

        # Step 7: Verify admin pages blocked again
        print("  Step 7: Verifying admin pages blocked after revocation...")
        page.goto(
            f"{BASE_URL}/admin.php?assumedid=testsolver1", wait_until="networkidle"
        )
        assert (
            "ACCESS DENIED" in page.locator("body").inner_text()
        ), "Unprivileged user should be denied admin.php"
        print("    ✓ admin.php: ACCESS DENIED after revocation")

        browser.close()
        print("✓ Privilege assignment and gear visibility test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 24: Account Registration Auth Gate
# ──────────────────────────────────────────────────────────


def test_account_registration_gate():
    """Test the account registration page auth gate using DB-managed credentials."""

    # Read current credentials from the API — use whatever is in the database.
    # Needs the internal token: ACCT_PASSWORD is redacted on plain GET /config.
    config = get_full_config()
    acct_username = config.get("ACCT_USERNAME", "")
    acct_password = config.get("ACCT_PASSWORD", "")

    if not acct_username or not acct_password:
        print("  ⚠ ACCT_USERNAME and/or ACCT_PASSWORD not set — skipping test")
        print("  Set these config values in the database to enable this test")
        print(
            "✓ Account registration auth gate test skipped (no credentials configured)"
        )
        return

    print(
        f"  Using credentials from config: {acct_username} / {'*' * len(acct_password)}"
    )

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        # Step 1: Unauthenticated visit shows gate form
        print("  Step 1: Unauthenticated access shows gate form...")
        page = browser.new_page()
        page.goto(f"{BASE_URL}/account/", wait_until="networkidle")
        body_text = page.locator("body").inner_text()
        assert (
            "Enter the team credentials" in body_text
        ), f"Expected gate form, got: {body_text[:200]}"
        assert (
            page.locator("input[name='gate_username']").count() > 0
        ), "Missing gate_username input"
        assert (
            page.locator("input[name='gate_password']").count() > 0
        ), "Missing gate_password input"
        print("    ✓ Gate form displayed with username and password fields")

        # Step 2: Wrong credentials show error
        print("  Step 2: Wrong credentials show error...")
        page.fill("input[name='gate_username']", "wronguser")
        page.fill("input[name='gate_password']", "wrongpass")
        page.click("input[type='submit']")
        page.wait_for_load_state("networkidle")
        assert (
            "Incorrect username or password" in page.locator("body").inner_text()
        ), "Expected error message for wrong credentials"
        print("    ✓ Error message displayed for wrong credentials")

        # Step 3: Correct credentials grant access to registration form
        print("  Step 3: Correct credentials grant access...")
        page.fill("input[name='gate_username']", acct_username)
        page.fill("input[name='gate_password']", acct_password)
        page.click("input[type='submit']")
        page.wait_for_load_state("networkidle")
        body_text = page.locator("body").inner_text()
        assert (
            "Account Registration" in body_text
        ), f"Expected registration form, got: {body_text[:200]}"
        assert (
            page.locator("input[name='username']").count() > 0
        ), "Missing registration username field"
        assert (
            page.locator("input[name='fullname']").count() > 0
        ), "Missing registration fullname field"
        assert (
            page.locator("input[name='email']").count() > 0
        ), "Missing registration email field"
        # Passwordless signup: the Google account gets a random one-time
        # password, emailed after verification -- the form must not ask for one.
        assert (
            page.locator("input[name='password']").count() == 0
        ), "Registration form should not have a password field"
        # When reCAPTCHA is configured the form is submitted from JS via
        # form.submit(). A form control named "submit" shadows that method and
        # silently breaks the button. Docker has no site key so the JS path
        # isn't rendered here -- assert the invariant it depends on instead.
        assert page.evaluate(
            "() => typeof document.getElementById('reg-form').submit === 'function'"
        ), "A form control is shadowing reg-form.submit() -- the Submit button will not work with reCAPTCHA enabled"
        print("    ✓ Registration form displayed after correct credentials")

        # Step 4: Session persists — navigating back still shows registration form
        print("  Step 4: Session persistence...")
        page.goto(f"{BASE_URL}/account/", wait_until="networkidle")
        body_text = page.locator("body").inner_text()
        assert (
            "Account Registration" in body_text
        ), "Session should persist — registration form should still be shown"
        assert (
            "Enter the team credentials" not in body_text
        ), "Gate form should NOT appear with active session"
        print(
            "    ✓ Session persists, registration form shown without re-authentication"
        )

        # Step 5: New browser context (no cookies) shows gate form again
        print("  Step 5: New browser context requires re-authentication...")
        page2 = browser.new_page()
        page2.goto(f"{BASE_URL}/account/", wait_until="networkidle")
        assert (
            "Enter the team credentials" in page2.locator("body").inner_text()
        ), "New browser context should show gate form"
        page2.close()
        print("    ✓ New browser context shows gate form (no session leakage)")

        page.close()
        browser.close()
        print("✓ Account registration auth gate test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 25: Account Create and Delete Lifecycle
# ──────────────────────────────────────────────────────────


def test_account_create_delete():
    """Test creating an account via registration UI and deleting it via accounts.php."""

    # Read gate credentials from config (internal token — ACCT_PASSWORD is
    # redacted on plain GET /config)
    config = get_full_config()
    acct_username = config.get("ACCT_USERNAME", "")
    acct_password = config.get("ACCT_PASSWORD", "")

    if not acct_username or not acct_password:
        print("  ⚠ ACCT_USERNAME and/or ACCT_PASSWORD not set — skipping test")
        print("✓ Account create/delete test skipped (no credentials configured)")
        return

    # Use a unique username with timestamp to avoid collisions
    test_username = f"uitest{int(time.time()) % 100000}"
    test_fullname = "Ui Testuser"
    test_email = "uitest@example.com"

    print(f"  Test account: {test_username}")

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)

        # ── Step 1: Navigate to registration and pass gate ──
        print("  Step 1: Passing auth gate...")
        page = browser.new_page()
        page.goto(f"{BASE_URL}/account/", wait_until="load")
        page.wait_for_selector("input[name='gate_username']", timeout=DIALOG_TIMEOUT)
        page.fill("input[name='gate_username']", acct_username)
        page.fill("input[name='gate_password']", acct_password)
        page.click("input[type='submit']")
        page.wait_for_load_state("load")
        assert (
            "Account Registration" in page.locator("body").inner_text()
        ), "Failed to pass auth gate"
        print("    ✓ Auth gate passed")

        # ── Step 2: Fill registration form ──
        print("  Step 2: Filling registration form...")
        page.fill("input[name='username']", test_username)
        page.fill("input[name='fullname']", test_fullname)
        page.fill("input[name='email']", test_email)
        page.click("input[type='submit']")
        page.wait_for_load_state("load")

        # Should see confirmation page
        body_text = page.locator("body").inner_text()
        assert (
            "Confirm account creation" in body_text
        ), f"Expected confirmation page, got: {body_text[:200]}"
        assert test_username in body_text, "Username not shown on confirmation page"
        assert (
            "one-time password" in body_text
        ), "Confirmation page should explain the emailed one-time password"
        print("    ✓ Confirmation page displayed")

        # ── Step 3: Confirm and capture verification code ──
        print("  Step 3: Confirming and capturing verification code...")
        page.click("input[value='Confirm']")
        page.wait_for_load_state("load")

        # Check outcome — email may or may not work depending on environment
        body_text = page.locator("body").inner_text()
        if "email delivery failed" in body_text:
            print("    ⚠ Email delivery failed (expected in environments without SMTP)")
        else:
            assert (
                "Check your email" in body_text
            ), f"Unexpected post-confirm page: {body_text[:200]}"
            print("    ✓ Email sent successfully")

        # The page must not reveal the code (it would let anyone verify an
        # email they don't control); stand in for the mailbox via the DB.
        assert (
            page.locator("#verification-code").count() == 0
        ), "Verification code must not be embedded in the page"
        verification_code = get_signup_code(test_username)
        assert (
            verification_code and len(verification_code) == 8
        ), f"Invalid verification code: {verification_code}"
        print(f"    ✓ Captured verification code: {verification_code}")

        # ── Step 4: Complete verification via code URL ──
        print("  Step 4: Completing account verification...")
        page.goto(f"{BASE_URL}/account/?code={verification_code}", wait_until="load")

        # Wait for all steps to complete (each step makes an API call)
        # The success container appears when all 4 steps finish
        try:
            page.wait_for_selector(
                "#success-container:not([style*='display: none'])", timeout=NAV_TIMEOUT
            )
            print("    ✓ All verification steps completed")
        except PlaywrightTimeout:
            # Check which step failed
            for i in range(1, 5):
                step_el = page.locator(f"#step{i}")
                classes = step_el.get_attribute("class") or ""
                label = step_el.locator(".label").inner_text()
                status = step_el.locator(".status").inner_text()
                print(f"    Step {i}: {status} {label} ({classes})")
            error_el = page.locator("#error-container")
            if error_el.is_visible():
                error_msg = page.locator("#error-message").inner_text()
                assert False, f"Verification failed: {error_msg}"
            assert False, "Verification timed out without success or error"

        # Check for skipped steps (e.g. Google account when SKIP_GOOGLE_API=true)
        for i in range(1, 5):
            step_el = page.locator(f"#step{i}")
            classes = step_el.get_attribute("class") or ""
            if "skipped" in classes:
                label = step_el.locator(".label").inner_text()
                print(f"    ⏭ Step {i} skipped: {label}")

        # ── Step 5: Verify solver was created ──
        print("  Step 5: Verifying solver exists in database...")
        resp = requests.get(f"{API_URL}/solvers/byname/{test_username}")
        data = resp.json()
        assert "solver" in data, f"Solver not found after registration: {data}"
        assert data["solver"]["name"] == test_username
        assert data["solver"]["fullname"] == test_fullname
        print(f"    ✓ Solver '{test_username}' exists (id={data['solver']['id']})")

        # ── Step 6: Delete via accounts.php UI ──
        print("  Step 6: Deleting account via accounts.php...")
        page.goto(f"{BASE_URL}/accounts.php?assumedid=testuser", wait_until="load")
        page.wait_for_selector("#accounts-table", timeout=DIALOG_TIMEOUT)

        # Find the row for our test user
        row = page.locator(f"tr[data-username='{test_username}']")
        assert (
            row.count() > 0
        ), f"Test user '{test_username}' not found in accounts table"
        print(f"    ✓ Found '{test_username}' in accounts table")

        # Click Delete button on that row
        row.locator(".btn-delete").click()

        # Wait for delete modal
        page.wait_for_selector("#delete-modal.active", timeout=3000)
        print("    ✓ Delete confirmation modal opened")

        # Type username to confirm
        page.fill("#confirm-input", test_username)
        page.wait_for_selector("#btn-confirm-delete:not([disabled])", timeout=2000)
        print("    ✓ Username confirmed, delete button enabled")

        # Click delete
        page.click("#btn-confirm-delete")
        time.sleep(2)  # Wait for API call and DOM update

        # Verify the row was removed from the table
        remaining = page.locator(f"tr[data-username='{test_username}']").count()
        assert remaining == 0, f"Row for '{test_username}' still present after deletion"
        print(f"    ✓ Row removed from accounts table")

        # ── Step 7: Verify solver was deleted from database ──
        print("  Step 7: Verifying solver deleted from database...")
        resp = requests.get(f"{API_URL}/solvers/byname/{test_username}")
        data = resp.json()
        assert (
            "error" in data or "solver" not in data
        ), f"Solver should not exist after deletion: {data}"
        print(f"    ✓ Solver '{test_username}' no longer exists")

        page.close()
        browser.close()
        print("✓ Account create and delete lifecycle test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 26: Hint Queue
# ──────────────────────────────────────────────────────────


def test_hint_queue():
    """Test hint queue UI: submit hint via puzzle row button, view queue, answer, demote, delete."""
    with sync_playwright() as p:
        print("Starting hint queue test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # ── Setup: create round and puzzles via UI ──
        print("  Step 1: Creating test round and puzzles...")
        ts = str(int(time.time()))
        round_info = create_round_via_ui(page, f"HintQRound{ts}")
        round_name = round_info["name"]
        print(f"    ✓ Created round: {round_name}")

        puz1_info = create_puzzle_via_ui(page, f"HintQPuz1{ts}", round_name)
        puz1_name = puz1_info["name"]
        print(f"    ✓ Created puzzle: {puz1_name}")

        puz2_info = create_puzzle_via_ui(page, f"HintQPuz2{ts}", round_name)
        puz2_name = puz2_info["name"]
        print(f"    ✓ Created puzzle: {puz2_name}")

        # Find puzzle IDs from API
        resp = requests.get(f"{API_URL}/puzzles")
        puzzles = resp.json().get("puzzles", [])
        puz1_id = None
        puz2_id = None
        for pz in puzzles:
            if pz["name"] == puz1_name:
                puz1_id = pz["id"]
            elif pz["name"] == puz2_name:
                puz2_id = pz["id"]
        assert (
            puz1_id and puz2_id
        ), f"Could not find puzzle IDs for {puz1_name}, {puz2_name}"
        print(f"    ✓ Puzzle IDs: {puz1_name}={puz1_id}, {puz2_name}={puz2_id}")

        # ── Step 2: Navigate to status page ──
        print("  Step 2: Navigating to status page...")
        page.goto(f"{BASE_URL}/status.php?assumedid=testuser", timeout=NAV_TIMEOUT)
        page.wait_for_selector("h1", timeout=PAGE_LOAD_TIMEOUT)
        page.wait_for_selector(".status-header", timeout=PAGE_LOAD_TIMEOUT)
        print("    ✓ Status page loaded")

        # ── Step 3: The hint queue box is there even with no hints ──
        print("  Step 3: Verifying hint queue box shows when empty...")
        page.wait_for_selector(".hint-queue-section", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(2)  # Let Vue mount and fetch data
        hint_section = page.locator(".hint-queue-section")
        assert hint_section.is_visible(), "Hint queue box should always be shown"
        assert (
            "No hints are waiting." in hint_section.inner_text()
        ), "Empty hint queue should say so"
        assert (
            hint_section.locator(".hint-table").count() == 0
        ), "No queue table when there are no hints"
        print("    ✓ Hint queue box visible and says no hints are waiting")

        # ── Step 4: Verify hint button exists on puzzle rows ──
        print("  Step 4: Checking for hint buttons on puzzle rows...")
        hint_buttons = page.locator("button.btn-hint-request")
        btn_count = hint_buttons.count()
        assert btn_count >= 2, f"Expected at least 2 hint buttons, found {btn_count}"
        print(f"    ✓ Found {btn_count} hint buttons on puzzle rows")

        # ── Step 5: Click hint button to open submit modal ──
        print("  Step 5: Testing hint submit modal...")
        # Find the hint button for our first puzzle
        first_btn = hint_buttons.first
        first_btn.click()
        time.sleep(0.5)

        # Verify the submit dialog appeared
        submit_dialog = page.locator(".hint-submit-dialog")
        assert (
            submit_dialog.is_visible()
        ), "Hint submit dialog should be visible after clicking hint button"
        print("    ✓ Submit dialog opened")

        # Verify it has a textarea and submit button
        textarea = submit_dialog.locator("textarea")
        assert textarea.is_visible(), "Submit dialog should have a textarea"
        submit_btn = submit_dialog.locator("button:has-text('Add to Queue')")
        assert (
            submit_btn.count() > 0
        ), "Submit dialog should have an 'Add to Queue' button"
        print("    ✓ Dialog has textarea and 'Add to Queue' button")

        # ── Step 6: Submit a hint via the modal ──
        print("  Step 6: Submitting a hint via modal...")
        hint_text_1 = f"Need help with extraction {ts}"
        textarea.fill(hint_text_1)
        submit_btn.click()
        time.sleep(2)  # Wait for API call and data refresh

        # The box is always there now, so wait for the queue table itself
        page.wait_for_selector(".hint-table", timeout=PAGE_LOAD_TIMEOUT)
        assert page.locator(
            ".hint-queue-section"
        ).is_visible(), "Hint queue should be visible after submitting a hint"
        print("    ✓ Hint queue section appeared after submission")

        # Verify the hint appears in the table (use v-for rows, skip header)
        hint_table = page.locator(".hint-table")
        assert hint_table.is_visible(), "Hint table should be visible"
        hint_data_rows = hint_table.locator(
            "tr[class]"
        )  # v-for rows have :class binding
        # Also count via hint-preview which only exist on data rows
        preview_count = hint_table.locator(".hint-preview").count()
        assert (
            preview_count >= 1
        ), f"Expected at least 1 hint row, found {preview_count}"
        print(f"    ✓ Hint table has {preview_count} data row(s)")

        # ── Step 6b: Verify top hint shows "Ready" status ──
        print("  Step 6b: Verifying top hint has 'Ready' status...")
        ready_status = page.locator(".hint-status-ready")
        assert ready_status.count() >= 1, "Top hint should show 'Ready' status"
        ready_text = ready_status.first.text_content()
        assert "Ready" in ready_text, f"Expected 'Ready' in status, got: {ready_text}"
        # Verify the row has hint-ready class
        ready_row = hint_table.locator("tr.hint-ready")
        assert ready_row.count() >= 1, "Top hint row should have hint-ready class"
        print("    ✓ Top hint shows '🔔 Ready' status with hint-ready styling")

        # ── Step 6c: Verify 'Submit to HQ' button exists for ready hint ──
        print("  Step 6c: Checking for 'Submit to HQ' button...")
        submit_hq_btn = page.locator("button:has-text('Submit to HQ')")
        assert (
            submit_hq_btn.count() > 0
        ), "Expected 'Submit to HQ' button for ready hint"
        print("    ✓ 'Submit to HQ' button found for ready hint")

        # ── Step 7: Submit a second hint via API for demote/answer testing ──
        print("  Step 7: Creating second hint via API...")
        hint_text_2 = f"Stuck on the cipher {ts}"
        resp = requests.post(
            f"{API_URL}/hints",
            json={
                "puzzle_id": puz2_id,
                "solver": "testuser",
                "request_text": hint_text_2,
            },
        )
        assert resp.ok, f"Failed to create second hint: {resp.text}"
        hint2_data = resp.json()
        hint2_id = hint2_data.get("id") or hint2_data.get("hint", {}).get("id")
        print(f"    ✓ Created second hint via API (id={hint2_id})")

        # Refresh page to pick up new hint
        page.reload()
        page.wait_for_selector(".hint-table", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(2)

        hint_previews = page.locator(".hint-table .hint-preview")
        preview_count = hint_previews.count()
        assert (
            preview_count >= 2
        ), f"Expected at least 2 hint rows after second hint, found {preview_count}"
        print(f"    ✓ Hint table now has {preview_count} data rows")

        # ── Step 7b: Verify second hint shows "Queued" status ──
        print("  Step 7b: Verifying second hint has 'Queued' status...")
        queued_labels = page.locator("text=Queued")
        assert queued_labels.count() >= 1, "Second hint should show 'Queued' status"
        print("    ✓ Second hint shows '⏳ Queued' status")

        # ── Step 8: Verify hint preview is clickable (shows detail modal) ──
        print("  Step 8: Testing hint detail modal...")
        preview = page.locator(".hint-preview").first
        if preview.count() > 0:
            preview.click()
            time.sleep(0.5)
            # Check if detail dialog appeared
            detail_dialog = page.locator("dialog")
            # There may be multiple dialogs; find the one that's open
            open_dialogs = page.locator("dialog[open]")
            if open_dialogs.count() > 0:
                print("    ✓ Hint detail modal opened on preview click")
                # Close it
                close_btn = open_dialogs.locator("button:has-text('Close')")
                if close_btn.count() > 0:
                    close_btn.click()
                    time.sleep(0.3)
                else:
                    page.keyboard.press("Escape")
                    time.sleep(0.3)
            else:
                print("    ⚠ Detail modal did not open (non-critical)")
        else:
            print("    ⚠ No hint preview elements found (non-critical)")

        # ── Step 8b: Test 'Submit to HQ' button (ready → submitted) ──
        print("  Step 8b: Testing 'Submit to HQ' button...")
        submit_hq_btn = page.locator("button:has-text('Submit to HQ')")
        assert submit_hq_btn.count() > 0, "Expected 'Submit to HQ' button"
        submit_hq_btn.first.click()
        time.sleep(2)

        # Verify the hint now shows "Submitted" status
        submitted_status = page.locator(".hint-status-submitted")
        assert (
            submitted_status.count() >= 1
        ), "Hint should now show 'Submitted' status after Submit to HQ"
        submitted_text = submitted_status.first.text_content()
        assert (
            "Submitted" in submitted_text
        ), f"Expected 'Submitted' in status, got: {submitted_text}"
        # Verify row has hint-submitted class
        submitted_row = hint_table.locator("tr.hint-submitted")
        assert (
            submitted_row.count() >= 1
        ), "Submitted hint row should have hint-submitted class"
        # Verify 'Submit to HQ' button is gone for submitted hint
        submit_hq_btn_after = page.locator("button:has-text('Submit to HQ')")
        assert (
            submit_hq_btn_after.count() == 0
        ), "'Submit to HQ' button should disappear after submission"
        # Verify delete button is hidden for submitted hint (only Answered should remain)
        submitted_row_actions = submitted_row.first.locator(".hint-actions")
        delete_btn_in_submitted = submitted_row_actions.locator("button:has-text('✕')")
        assert (
            delete_btn_in_submitted.count() == 0
        ), "Delete button should be hidden for submitted hints"
        print(
            "    ✓ Hint status changed to '📨 Submitted' — only 'Answered' button visible"
        )

        # ── Step 9: Test demote button ──
        # First, answer the submitted hint so we can test demote on a ready hint
        # We need at least 2 hints with the top one being ready.
        # Let's answer the submitted hint, which should auto-promote hint2 to ready,
        # then create a third hint to have 2 hints for demote testing.
        print("  Step 9: Setting up for demote test...")
        page.on("dialog", lambda dialog: dialog.accept())
        answer_btns = page.locator("button:has-text('Answered')")
        assert answer_btns.count() > 0, "Expected Answered button for submitted hint"
        answer_btns.first.click()
        time.sleep(2)

        # Verify second hint auto-promoted to ready
        page.reload()
        page.wait_for_selector(".hint-table", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(2)
        ready_status = page.locator(".hint-status-ready")
        assert (
            ready_status.count() >= 1
        ), "After answering submitted hint, next hint should auto-promote to 'Ready'"
        print("    ✓ Hint2 auto-promoted to 'Ready' after answering submitted hint")

        # Create a third hint for demote testing
        hint_text_3 = f"Third hint for demote test {ts}"
        resp = requests.post(
            f"{API_URL}/hints",
            json={
                "puzzle_id": puz1_id,
                "solver": "testuser",
                "request_text": hint_text_3,
            },
        )
        assert resp.ok, f"Failed to create third hint: {resp.text}"
        print("    ✓ Created third hint for demote testing")

        page.reload()
        page.wait_for_selector(".hint-table", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(2)

        # Now demote the ready hint
        print("  Step 9b: Testing demote on ready hint...")
        demote_btns = page.locator("button:has-text('Demote')")
        assert demote_btns.count() > 0, "Expected Demote button for ready hint"
        demote_btns.first.click()
        time.sleep(2)

        # After demote, the demoted hint should be 'queued' and new top should be 'ready'
        ready_status = page.locator(".hint-status-ready")
        assert ready_status.count() >= 1, "New top hint should be 'Ready' after demote"
        print(
            "    ✓ Demote succeeded — new top hint is 'Ready', demoted hint reset to 'Queued'"
        )

        # ── Step 10: Test answer button on ready hint ──
        print("  Step 10: Testing answer on ready hint...")
        rows_before = page.locator(".hint-table .hint-preview").count()
        answer_btns = page.locator("button:has-text('Answered')")
        assert answer_btns.count() > 0, "Expected at least one answer button"
        print(f"    Rows before answer: {rows_before}")

        answer_btns.first.click()
        time.sleep(3)  # Wait for API call and Vue data refresh

        # Verify one fewer hint in queue
        rows_after = page.locator(".hint-table .hint-preview").count()
        assert (
            rows_after < rows_before
        ), f"Expected fewer rows after answering (before={rows_before}, after={rows_after})"
        print(f"    ✓ Answer removed hint from queue ({rows_before} → {rows_after})")

        # ── Step 11: Test delete button ──
        print("  Step 11: Testing delete button...")
        page.reload()
        page.wait_for_selector("h1", timeout=PAGE_LOAD_TIMEOUT)
        time.sleep(2)

        remaining_count = page.locator(".hint-table .hint-preview").count()
        if remaining_count > 0:
            delete_btns = page.locator("button:has-text('✕')")
            assert delete_btns.count() > 0, "Expected delete buttons on remaining hints"
            delete_btns.first.click()
            time.sleep(3)

            new_count = page.locator(".hint-table .hint-preview").count()
            assert (
                new_count < remaining_count
            ), f"Expected fewer rows after delete (before={remaining_count}, after={new_count})"
            print(
                f"    ✓ Delete removed hint from queue ({remaining_count} → {new_count})"
            )
        else:
            print("    ✓ No remaining hints to delete (all cleared)")

        # ── Step 12: Clean up remaining hints via API ──
        print("  Step 12: Cleaning up remaining hints...")
        resp = requests.get(f"{API_URL}/hints")
        remaining = resp.json().get("hints", [])
        for h in remaining:
            requests.delete(f"{API_URL}/hints/{h['id']}")
        print(f"    ✓ Cleaned up {len(remaining)} remaining hints")

        page.close()
        browser.close()
        print("✓ Hint queue test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 27: Dashboard Hint Dialog
# ──────────────────────────────────────────────────────────


def test_dashboard_hint_dialog():
    """Test hint request UI in the main dashboard status modal and verify status icons load without clown fallback."""
    with sync_playwright() as p:
        print("Starting dashboard hint dialog test...")
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # ── Setup: create round and puzzle ──
        print("  Step 1: Creating test round and puzzle...")
        ts = str(int(time.time()))
        round_info = create_round_via_ui(page, f"DashHintRound{ts}")
        round_name = round_info["name"]

        puz_info = create_puzzle_via_ui(page, f"DashHintPuz{ts}", round_name)
        puz_name = puz_info["name"]
        print(f"    ✓ Created round '{round_name}' with puzzle '{puz_name}'")

        # Get puzzle ID
        resp = requests.get(f"{API_URL}/puzzles")
        puzzles = resp.json().get("puzzles", [])
        puz_id = None
        for pz in puzzles:
            if pz["name"] == puz_name:
                puz_id = pz["id"]
                break
        assert puz_id, f"Could not find puzzle ID for {puz_name}"

        # ── Step 2: Navigate to main dashboard ──
        print("  Step 2: Loading main dashboard...")
        goto_main(page)
        page.wait_for_selector(".puzzle", timeout=NAV_TIMEOUT)
        time.sleep(2)  # Let Vue fully render

        # ── Step 3: Verify status icons are NOT clowns ──
        # This validates the Consts.ready fix — icons should show correct emoji
        # immediately, not 🤡 (which indicates statusData was empty at render time).
        print("  Step 3: Checking status icons are not clown fallback...")
        # Run this check multiple times since the bug is intermittent
        for attempt in range(3):
            if attempt > 0:
                page.reload()
                page.wait_for_selector(".puzzle", timeout=NAV_TIMEOUT)
                time.sleep(1)

            clown_icons = page.evaluate("""() => {
                const icons = document.querySelectorAll('.puzzle .puzzle-icon');
                let clowns = 0;
                for (const icon of icons) {
                    if (icon.textContent.trim() === '🤡') clowns++;
                }
                return clowns;
            }""")
            assert (
                clown_icons == 0
            ), f"Found {clown_icons} clown icon(s) on attempt {attempt+1} — statusData may not be loaded before mount"
            print(f"    ✓ Attempt {attempt+1}: No clown icons found")

        # ── Step 4: Open status modal on the puzzle ──
        print("  Step 4: Opening status modal from dashboard...")
        puzzle_elem = find_puzzle(page, puz_name)
        icons = get_puzzle_icons(puzzle_elem)
        assert len(icons) > 0, "No puzzle icons found"
        icons[0].click()  # Status icon

        page.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        dialog = page.locator("dialog[open]")
        assert dialog.is_visible(), "Status dialog should be open"
        print("    ✓ Status modal opened")

        # ── Step 5: Verify hint request button exists ──
        print("  Step 5: Checking for 'Request Hint' button in status modal...")
        hint_btn = dialog.locator("button.btn-hint-request")
        assert hint_btn.count() > 0, "Expected 'Request Hint' button in status modal"
        assert hint_btn.is_visible(), "'Request Hint' button should be visible"
        hint_btn_text = hint_btn.text_content()
        assert (
            "Request Hint" in hint_btn_text
        ), f"Button text should contain 'Request Hint', got: {hint_btn_text}"
        print(f"    ✓ Found hint button: '{hint_btn_text.strip()}'")

        # ── Step 6: Verify no pending hints displayed initially ──
        print("  Step 6: Verifying no pending hints shown initially...")
        pending_hints = dialog.locator("text=Pending hints")
        assert (
            pending_hints.count() == 0
        ), "Should not show 'Pending hints' when there are none"
        print("    ✓ No pending hints displayed (correct)")

        # ── Step 7: Click Request Hint and verify submit form appears ──
        print("  Step 7: Opening hint submit form...")
        hint_btn.click()
        time.sleep(0.5)

        # The hint-submit component should now be visible inline
        hint_textarea = dialog.locator("textarea")
        assert (
            hint_textarea.is_visible()
        ), "Hint textarea should be visible after clicking Request Hint"

        add_btn = dialog.locator("button:has-text('Add to Queue')")
        assert add_btn.count() > 0, "Expected 'Add to Queue' button in hint submit form"

        cancel_btn = dialog.locator("button:has-text('Cancel')")
        assert cancel_btn.count() > 0, "Expected 'Cancel' button in hint submit form"

        # Verify queue position display
        queue_info = dialog.locator("text=hint #1 in the queue")
        assert (
            queue_info.count() > 0
        ), "Should show 'hint #1 in the queue' for first hint"
        print("    ✓ Hint submit form visible with queue position info")

        # ── Step 8: Cancel and verify form closes ──
        print("  Step 8: Testing cancel button...")
        cancel_btn.click()
        time.sleep(0.3)

        # Request Hint button should reappear
        hint_btn_again = dialog.locator("button.btn-hint-request")
        assert (
            hint_btn_again.is_visible()
        ), "Request Hint button should reappear after cancel"
        # Textarea should be gone
        assert not hint_textarea.is_visible(), "Textarea should be hidden after cancel"
        print("    ✓ Cancel works — form hidden, button restored")

        # ── Step 9: Submit a hint via the dashboard modal ──
        print("  Step 9: Submitting a hint from dashboard modal...")
        hint_btn_again.click()
        time.sleep(0.3)

        hint_textarea = dialog.locator("textarea")
        hint_text = f"Need help with {puz_name} - test hint {ts}"
        hint_textarea.fill(hint_text)

        add_btn = dialog.locator("button:has-text('Add to Queue')")
        add_btn.click()
        time.sleep(2)  # Wait for API call and please-fetch

        # After submission, the submit form should be hidden
        hint_textarea_after = dialog.locator("textarea")
        # The modal might have auto-refreshed; check if submit form is gone
        print("    ✓ Hint submitted from dashboard modal")

        # Close the modal
        close_btn = dialog.locator("button:has-text('Close')")
        close_btn.click()
        time.sleep(1)

        # ── Step 10: Verify hint exists via API ──
        print("  Step 10: Verifying hint was created via API...")
        resp = requests.get(f"{API_URL}/hints")
        hints = resp.json().get("hints", [])
        matching = [h for h in hints if h.get("puzzle_id") == puz_id]
        assert (
            len(matching) >= 1
        ), f"Expected at least 1 hint for puzzle {puz_id}, found {len(matching)}"
        print(f"    ✓ Found {len(matching)} hint(s) for puzzle via API")

        # ── Step 11: Re-open modal and verify pending hints display with [ready] label ──
        print(
            "  Step 11: Checking pending hints display with status labels in modal..."
        )
        # Re-find puzzle (may have re-rendered)
        time.sleep(3)  # Wait for data refresh
        puzzle_elem = find_puzzle(page, puz_name)
        icons = get_puzzle_icons(puzzle_elem)
        icons[0].click()

        page.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        dialog = page.locator("dialog[open]")
        time.sleep(1)

        pending = dialog.locator("text=Pending hints")
        assert (
            pending.count() > 0
        ), "Should show 'Pending hints' section now that a hint exists"
        print("    ✓ Pending hints section visible in status modal")

        # Verify [ready] label appears (top hint auto-promoted to ready)
        ready_label = dialog.locator("text=[ready]")
        assert (
            ready_label.count() > 0
        ), "Pending hint at position 1 should show '[ready]' label"
        print("    ✓ Pending hint shows '[ready]' status label")

        # Close modal
        close_btn = dialog.locator("button:has-text('Close')")
        close_btn.click()
        time.sleep(0.5)

        # ── Step 12: Verify hint button is disabled for solved puzzles ──
        print("  Step 12: Verifying hint button disabled when puzzle is solved...")
        # Solve the puzzle via API
        requests.post(
            f"{API_URL}/puzzles/{puz_id}/answer", json={"answer": "TESTANSWER"}
        )
        # Wait for auto-refresh to propagate the Solved status to the UI
        wait_for_puzzle_status(page, puz_name, "Solved", timeout=12000)

        puzzle_elem = find_puzzle(page, puz_name)
        icons = get_puzzle_icons(puzzle_elem)
        icons[0].click()

        page.wait_for_selector("dialog", timeout=DIALOG_TIMEOUT)
        dialog = page.locator("dialog[open]")
        time.sleep(0.5)

        hint_btn_solved = dialog.locator("button.btn-hint-request")
        if hint_btn_solved.count() > 0:
            is_disabled = hint_btn_solved.is_disabled()
            assert (
                is_disabled
            ), "Request Hint button should be disabled for solved puzzles"
            print("    ✓ Request Hint button is disabled for solved puzzle")
        else:
            print("    ✓ Request Hint button not shown for solved puzzle (acceptable)")

        close_btn = dialog.locator("button:has-text('Close')")
        close_btn.click()
        time.sleep(0.3)

        # ── Cleanup ──
        print("  Cleaning up hints...")
        resp = requests.get(f"{API_URL}/hints")
        remaining = resp.json().get("hints", [])
        for h in remaining:
            requests.delete(f"{API_URL}/hints/{h['id']}")
        print(f"    ✓ Cleaned up {len(remaining)} hint(s)")

        page.close()
        browser.close()
        print("✓ Dashboard hint dialog test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 28: Activity Log Page
# ──────────────────────────────────────────────────────────


def test_activity_page():
    """Test that activity.php renders correctly with filter controls, search, and results table."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # First ensure we have test data: create a round + puzzle + assign solver
        print("  Setting up test data for activity page...")
        try:
            rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
            if not rounds:
                requests.post(f"{API_URL}/rounds", json={"name": "ActivityTestRound"})
                rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
            round_id = rounds[0]["id"]

            puzzles = requests.get(f"{API_URL}/puzzles").json().get("puzzles", [])
            if not puzzles:
                requests.post(
                    f"{API_URL}/puzzles",
                    json={
                        "puzzle": {
                            "name": "ActivityTestPuzzle",
                            "round_id": round_id,
                            "puzzle_uri": "https://example.com/acttest",
                        }
                    },
                )
                puzzles = requests.get(f"{API_URL}/puzzles").json().get("puzzles", [])

            solvers = requests.get(f"{API_URL}/solvers").json().get("solvers", [])
            if solvers and puzzles:
                requests.post(
                    f"{API_URL}/solvers/{solvers[0]['id']}/puzz",
                    json={"puzz": puzzles[0]["id"]},
                )
            print("    ✓ Test data ready")
        except Exception as e:
            print(f"    Warning: Could not set up test data: {e}")

        # Navigate to activity page as admin
        print("  Navigating to activity page as admin...")
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testuser", wait_until="networkidle"
        )

        # Verify page loaded (not access denied)
        page.wait_for_selector("h1", timeout=DIALOG_TIMEOUT)
        title = page.locator("h1").first.inner_text()
        assert "Activity Log" in title, f"Unexpected title: {title}"
        print(f"    ✓ Page title: {title}")

        # Verify navbar is rendered
        page.wait_for_selector(".nav-links", timeout=DIALOG_TIMEOUT)
        print("    ✓ Navbar rendered")

        # Verify Search Filters section exists and is visible
        print("  Checking filter controls...")
        filters_header = page.locator("h3:has-text('Search Filters')")
        assert filters_header.count() > 0, "Search Filters header not found"
        print("    ✓ Search Filters section present")

        # Verify type filter pills exist
        type_pills = page.locator(".info-box-content .controls-section .filter")
        pill_count = type_pills.count()
        assert pill_count > 0, "No filter pills found"
        print(f"    ✓ Found {pill_count} filter pills")

        # Verify specific type pills exist
        for expected_type in ["create", "solve", "change", "status", "assignment"]:
            pill = page.locator(f".filter:has-text('{expected_type}')")
            assert pill.count() > 0, f"Missing type pill: {expected_type}"
        print("    ✓ All expected type pills present")

        # Verify source filter pills (loaded dynamically from config)
        for expected_source in ["puzzleboss", "bigjimmybot", "discord"]:
            pill = page.locator(f".filter:has-text('{expected_source}')")
            assert pill.count() > 0, f"Missing source pill: {expected_source}"
        print("    ✓ Source pills present (including discord)")

        # Verify Select All / Select None action pills exist
        select_all = page.locator(".filter-action:has-text('Select All')")
        assert select_all.count() > 0, "Select All pill not found"
        select_none = page.locator(".filter-action:has-text('Select None')")
        assert select_none.count() > 0, "Select None pill not found"
        print("    ✓ Select All / Select None pills present")

        # Verify Column Visibility section exists
        col_vis = page.locator("h3:has-text('Column Visibility')")
        assert col_vis.count() > 0, "Column Visibility section not found"
        print("    ✓ Column Visibility section present")

        # Verify Solver/Puzzle input fields
        solver_input = page.locator("input[list='solverlist']")
        assert solver_input.count() > 0, "Solver typeahead input not found"
        puzzle_input = page.locator("input[list='puzzlelist']")
        assert puzzle_input.count() > 0, "Puzzle typeahead input not found"
        print("    ✓ Solver and Puzzle typeahead inputs present")

        # Verify Search button
        search_btn = page.locator("button:has-text('Search')")
        assert search_btn.count() > 0, "Search button not found"
        print("    ✓ Search button present")

        # Verify auto-search on load: all types/sources selected, results shown
        print("  Checking auto-search on initial load...")
        page.wait_for_function(
            "document.querySelector('.activity-table table') || document.querySelector('.activity-table em')",
            timeout=10000,
        )
        time.sleep(0.5)

        # All type and source pills should be active on initial load
        active_pills = page.locator(".controls-section .filter.active")
        assert (
            active_pills.count() >= 11
        ), f"Expected 11+ active pills on load (8 types + 3 sources), got {active_pills.count()}"
        print(
            f"    ✓ All types and sources selected on load ({active_pills.count()} active pills)"
        )

        # Check for results table or no-results message
        table = page.locator(".activity-table table")
        no_results = page.locator("em:has-text('No activity found')")
        has_table = table.count() > 0
        has_no_results = no_results.count() > 0

        assert (
            has_table or has_no_results
        ), "Neither results table nor no-results message found after auto-search"

        if has_table:
            # Verify table structure
            headers = page.locator(".activity-table thead th")
            header_count = headers.count()
            assert header_count == 5, f"Expected 5 table headers, got {header_count}"
            print(f"    ✓ Results table rendered with {header_count} columns")

            rows = page.locator(".activity-table tbody tr")
            row_count = rows.count()
            assert row_count > 0, "Results table has no data rows"
            print(f"    ✓ Auto-search returned {row_count} result row(s)")

            # Verify result count message
            count_text = page.locator("small:has-text('result(s) returned')")
            assert count_text.count() > 0, "Result count message not found"
            print("    ✓ Result count message displayed")
        else:
            print("    ✓ No results found (empty database is ok for this test)")

        # Test filter interaction: click a type pill to deactivate it (all are active by default)
        print("  Testing filter pill interaction...")
        create_pill = page.locator(".filter:has-text('create')").first
        create_pill.click()
        time.sleep(0.2)
        # Check the pill no longer has 'active' class (it was active, click toggles it off)
        pill_classes = create_pill.get_attribute("class") or ""
        assert (
            "active" not in pill_classes
        ), "Pill should lose 'active' class after click (toggle off)"
        print("    ✓ Filter pill toggles off on click")

        # Test Select None for types
        page.locator(".filter-action:has-text('Select None')").first.click()
        time.sleep(0.2)
        print("    ✓ Select None clears type selections")

        # Test Select All for types
        page.locator(".filter-action:has-text('Select All')").first.click()
        time.sleep(0.2)
        # All type pills should now be active
        active_pills = page.locator(".controls-section .filter.active")
        assert (
            active_pills.count() >= 8
        ), f"Expected 8+ active pills after Select All, got {active_pills.count()}"
        print(f"    ✓ Select All activated {active_pills.count()} pills")

        # Test URL persistence: navigate with filter params and verify auto-search
        print("  Testing URL filter persistence...")
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testuser&types=create&sources=puzzleboss",
            wait_until="networkidle",
        )
        # Wait for auto-search to complete
        page.wait_for_function(
            "document.querySelector('.activity-table table') || document.querySelector('em')",
            timeout=PAGE_LOAD_TIMEOUT,
        )
        time.sleep(0.5)
        # Verify the type 'create' pill is active
        create_active = page.locator(".filter.active:has-text('create')")
        assert create_active.count() > 0, "URL param should activate 'create' type pill"
        # Verify the source 'puzzleboss' pill is active
        pb_active = page.locator(".filter.active:has-text('puzzleboss')")
        assert (
            pb_active.count() > 0
        ), "URL param should activate 'puzzleboss' source pill"
        # Verify search was auto-executed (no "Use the filters above" prompt)
        prompt = page.locator("em:has-text('Use the filters above')")
        assert (
            prompt.count() == 0
        ), "Auto-search should have executed (prompt should be gone)"
        print("    ✓ URL params restored filters and auto-executed search")

        # Test access denied for non-admin
        print("  Testing access restriction for non-admin user...")
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testsolver1", wait_until="networkidle"
        )
        denied_text = page.locator("body").inner_text()
        assert "ACCESS DENIED" in denied_text, "Non-admin user should see ACCESS DENIED"
        print("    ✓ Non-admin access correctly denied")

        browser.close()
        print("✓ Activity page test completed successfully")


# ──────────────────────────────────────────────────────────
# Test 29: Discord Source Activity Filter
# ──────────────────────────────────────────────────────────


def test_discord_source_activity():
    """Test that discord-sourced activity appears in the activity page and can be filtered."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()

        # Setup: create discord-sourced activity via API
        print("  Setting up discord-sourced activity via API...")
        try:
            rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
            if not rounds:
                requests.post(f"{API_URL}/rounds", json={"name": "DiscordTestRound"})
                rounds = requests.get(f"{API_URL}/rounds").json().get("rounds", [])
            round_id = rounds[0]["id"]

            # Create a puzzle, then update it with source=discord
            requests.post(
                f"{API_URL}/puzzles",
                json={
                    "puzzle": {
                        "name": "DiscordFilterTest",
                        "round_id": round_id,
                        "puzzle_uri": "https://example.com/discordfilter",
                    }
                },
            )
            puzzles = requests.get(f"{API_URL}/puzzles").json().get("puzzles", [])
            puz = next(
                (p for p in puzzles if p["name"] == "DiscordFilterTest"), puzzles[-1]
            )

            # Generate discord-sourced activity
            requests.post(
                f"{API_URL}/puzzles/{puz['id']}/xyzloc",
                json={"xyzloc": "Discord Voice 1", "source": "discord"},
            )
            requests.post(
                f"{API_URL}/puzzles/{puz['id']}/status",
                json={"status": "Needs eyes", "source": "discord"},
            )
            print("    ✓ Discord-sourced activity created")
        except Exception as e:
            print(f"    Warning: Could not set up discord test data: {e}")

        # Navigate to activity page
        print("  Navigating to activity page...")
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testuser", wait_until="networkidle"
        )
        page.wait_for_selector("h1", timeout=DIALOG_TIMEOUT)

        # Verify discord source pill exists (loaded from config)
        print("  Checking for discord source pill...")
        discord_pill = page.locator(".filter:has-text('discord')")
        assert (
            discord_pill.count() > 0
        ), "Discord source pill not found — config-driven sources may not be loading"
        print("    ✓ Discord source pill present")

        # Wait for initial auto-search to complete
        page.wait_for_function(
            "document.querySelector('.activity-table table') || document.querySelector('.activity-table em')",
            timeout=10000,
        )
        time.sleep(0.5)

        # Clear all source filters, then activate only discord
        print("  Testing discord-only source filter...")
        # Find the Sources section and click Select None
        source_sections = page.locator(".controls-section")
        # The second controls-section is the Sources section (first is Types)
        source_section = source_sections.nth(1)
        source_none_btn = source_section.locator(
            ".filter-action:has-text('Select None')"
        )
        if source_none_btn.count() > 0:
            source_none_btn.click()
            time.sleep(0.3)

        # Click the discord pill to activate it
        discord_pill.first.click()
        time.sleep(0.3)

        # Verify discord pill is active
        discord_classes = discord_pill.first.get_attribute("class") or ""
        assert (
            "active" in discord_classes
        ), "Discord pill should be active after clicking"
        print("    ✓ Discord pill activated")

        # Click Search
        search_btn = page.locator("button:has-text('Search')")
        search_btn.click()

        # Wait for results
        page.wait_for_function(
            "document.querySelector('.activity-table table') || document.querySelector('.activity-table em')",
            timeout=10000,
        )
        time.sleep(0.5)

        # Check results — we should have discord-sourced rows
        table = page.locator(".activity-table table")
        if table.count() > 0:
            rows = page.locator(".activity-table tbody tr")
            row_count = rows.count()
            print(f"    ✓ Discord-only filter returned {row_count} result(s)")
            assert row_count > 0, "Expected at least 1 discord-sourced activity row"
        else:
            # Might get no results if source column is hidden — check count text
            count_text = page.locator("small:has-text('result(s) returned')")
            if count_text.count() > 0:
                print(f"    ✓ Results returned (count text visible)")
            else:
                print("    ✓ No results (may need source column visible)")

        # Test URL-based filter: navigate with sources=discord
        print("  Testing URL param sources=discord...")
        page.goto(
            f"{BASE_URL}/activity.php?assumedid=testuser&sources=discord",
            wait_until="networkidle",
        )
        page.wait_for_function(
            "document.querySelector('.activity-table table') || document.querySelector('em')",
            timeout=10000,
        )
        time.sleep(0.5)

        # Verify discord pill is active from URL
        discord_active = page.locator(".filter.active:has-text('discord')")
        assert (
            discord_active.count() > 0
        ), "URL param sources=discord should activate discord pill"
        print("    ✓ URL param correctly activated discord filter")

        # Verify auto-search was executed
        prompt = page.locator("em:has-text('Use the filters above')")
        assert prompt.count() == 0, "Auto-search should have executed with URL params"
        print("    ✓ Auto-search executed from URL params")

        browser.close()
        print("✓ Discord source activity filter test completed successfully")


# ──────────────────────────────────────────────────────────
# Main Entry Point
# ──────────────────────────────────────────────────────────


def test_puzzbot_conversation():
    """PuzzBot sends earlier turns with each query, restores them on reload, and can start over.

    The query endpoint is stubbed in the browser, so no Gemini key is needed.
    """
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        page = browser.new_page()
        sent = []

        def answer(route):
            body = json.loads(route.request.post_data)
            sent.append(body)
            route.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "ok", "response": f"answer {len(sent)}"}),
            )

        page.route("**/apicall.php?apicall=query", answer)
        page.goto(
            f"{BASE_URL}/puzzbot.php?assumedid=testuser", wait_until="networkidle"
        )
        page.evaluate("sessionStorage.clear()")

        def ask(text):
            page.fill("#query-input", text)
            page.click("#btn-send")
            page.wait_for_function(
                "!document.getElementById('btn-send').disabled && !document.querySelector('.message.loading')"
            )

        print("  First question carries no history...")
        ask("first question")
        assert sent[0]["text"] == "first question" and sent[0]["history"] == [], sent[0]

        print("  Follow-up carries the first exchange...")
        ask("second question")
        assert sent[1]["history"] == [
            {"role": "user", "text": "first question"},
            {"role": "assistant", "text": "answer 1"},
        ], sent[1]

        print("  A failed query is not remembered...")
        page.unroute("**/apicall.php?apicall=query")
        page.route(
            "**/apicall.php?apicall=query",
            lambda r: r.fulfill(
                status=200,
                content_type="application/json",
                body=json.dumps({"status": "error", "error": "boom"}),
            ),
        )
        ask("this one fails")
        assert page.locator(".message.error").count() == 1
        page.unroute("**/apicall.php?apicall=query")
        page.route("**/apicall.php?apicall=query", answer)

        print("  Reload restores the conversation...")
        page.reload(wait_until="networkidle")
        assert (
            page.locator(".message.user").count() == 2
        ), "two answered questions should be restored"
        assert page.locator(".message.bot").count() == 2
        ask("third question")
        assert [m["text"] for m in sent[2]["history"]] == [
            "first question",
            "answer 1",
            "second question",
            "answer 2",
        ], sent[2]

        print("  New conversation clears the chat and the history...")
        page.click("#btn-new-chat")
        assert page.locator(".message").count() == 0
        ask("fresh start")
        assert sent[3]["history"] == [], sent[3]

        browser.close()
        print("✓ PuzzBot conversation test completed successfully")


def test_dark_mode():
    """Dark mode: the three-way setting, persistence across pages, and auto by sun position."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        # Auto mode places the browser by its time zone: US Eastern means Boston.
        context = browser.new_context(timezone_id="America/New_York")
        page = context.new_page()

        def theme():
            return page.evaluate("document.documentElement.getAttribute('data-theme')")

        def page_background():
            return page.evaluate("getComputedStyle(document.body).backgroundColor")

        def open_board():
            page.goto(
                f"{BASE_URL}/index.php?assumedid=testuser", wait_until="networkidle"
            )
            page.wait_for_selector("#control-bar", timeout=15000)
            if page.locator(".segmented").count() == 0:
                page.locator(
                    ".toggle-row.pills label", has_text="Advanced"
                ).first.click()
            page.wait_for_selector(".segmented button", timeout=5000)

        print("  The control sits with the display settings and defaults to Auto...")
        open_board()
        page.evaluate("localStorage.removeItem('theme')")
        open_board()
        labels = page.locator(".segmented button").all_inner_texts()
        assert labels == ["Auto", "On", "Off"], labels
        assert page.locator(".segmented button.on").inner_text() == "Auto"
        assert (
            page.locator(".toggle-row.pills .segmented").count() == 1
        ), "not in the settings row"

        print("  On: dark immediately, and the stylesheet follows...")
        light_bg = None
        page.locator(".segmented button", has_text="Off").click()
        assert theme() == "light"
        light_bg = page_background()
        page.locator(".segmented button", has_text="On").click()
        assert theme() == "dark"
        assert page.evaluate("localStorage.getItem('theme')") == "on"
        dark_bg = page_background()
        assert dark_bg != light_bg, f"background did not change: {dark_bg}"
        assert dark_bg == "rgb(17, 21, 27)", dark_bg

        print("  The choice survives a reload and applies on other pages...")
        open_board()
        assert theme() == "dark"
        assert page.locator(".segmented button.on").inner_text() == "On"
        for other in ("status.php", "puzzbot.php", "pbtools.php"):
            page.goto(
                f"{BASE_URL}/{other}?assumedid=testuser", wait_until="domcontentloaded"
            )
            assert theme() == "dark", f"{other} is not dark"
            assert (
                page_background() == dark_bg
            ), f"{other} background {page_background()}"

        print("  Off: light everywhere...")
        open_board()
        page.locator(".segmented button", has_text="Off").click()
        assert theme() == "light" and page_background() == light_bg
        page.goto(
            f"{BASE_URL}/status.php?assumedid=testuser", wait_until="domcontentloaded"
        )
        assert theme() == "light"

        print("  Auto: follows the sun in Boston for a US Eastern browser...")
        assert page.evaluate("PBTheme.location('America/New_York')") == [42.36, -71.06]
        assert page.evaluate("PBTheme.location('America/Los_Angeles')") == [
            37.77,
            -122.42,
        ]
        open_board()
        page.locator(".segmented button", has_text="Auto").click()
        # Boston, winter solstice: sunrise 12:11 UTC, sunset 21:15 UTC.
        for when, expected in (
            ("2026-12-21T17:00:00Z", "light"),  # noon
            ("2026-12-21T21:05:00Z", "light"),  # ten minutes before sunset
            ("2026-12-21T21:25:00Z", "dark"),  # ten minutes after
            ("2026-12-22T05:00:00Z", "dark"),  # midnight
            ("2026-12-22T12:00:00Z", "dark"),  # ten minutes before sunrise
            ("2026-12-22T12:25:00Z", "light"),  # after sunrise
        ):
            page.clock.set_fixed_time(when)
            page.goto(
                f"{BASE_URL}/status.php?assumedid=testuser",
                wait_until="domcontentloaded",
            )
            assert (
                theme() == expected
            ), f"auto at {when}: {theme()}, expected {expected}"

        context.close()
        browser.close()
        print("✓ Dark mode test completed successfully")


def main():
    """Run all tests."""
    parser = make_arg_parser("Comprehensive Puzzleboss UI Test Suite", [])
    args = parser.parse_args()

    all_tests = [
        ("1", "lifecycle", test_puzzle_lifecycle, "Puzzle Lifecycle"),
        (
            "2",
            "speculative",
            test_speculative_puzzle_promotion,
            "Speculative Puzzle Promotion",
        ),
        ("3", "meta", test_round_completion_meta, "Round Completion Meta"),
        ("4", "tags", test_tag_management, "Tag Management"),
        ("5", "reassign", test_solver_reassignment, "Solver Reassignment"),
        ("6", "persistence", test_settings_persistence, "Settings Persistence"),
        (
            "7",
            "visibility",
            test_round_visibility_and_collapse,
            "Round Visibility And Collapse",
        ),
        ("8", "validation", test_form_validation, "Form Validation"),
        ("9", "unicode", test_unicode_handling, "Unicode Handling"),
        ("10", "move", test_move_puzzle_between_rounds, "Move Puzzle Between Rounds"),
        ("11", "rename", test_rename_puzzle, "Rename Puzzle"),
        ("12", "tagfilter", test_tag_filtering, "Tag Filtering"),
        ("13", "statusfilter", test_status_filtering, "Status Filtering"),
        (
            "14",
            "activity",
            test_status_change_last_activity,
            "Status Change Last Activity",
        ),
        ("15", "historic", test_unassign_solver_historic, "Unassign Solver Historic"),
        ("16", "pageload", test_basic_page_load, "Basic Page Load"),
        ("17", "advanced", test_advanced_controls, "Advanced Controls"),
        ("18", "navbar", test_navbar_functionality, "Navbar Functionality"),
        ("19", "statuspage", test_status_page, "Status Page"),
        ("20", "solved", test_solved_puzzles_excluded, "Solved Puzzles Excluded"),
        ("21", "accounts", test_accounts_page, "Accounts Management Page"),
        ("22", "config", test_config_page, "Config Page"),
        (
            "23",
            "privs",
            test_privilege_and_gear_visibility,
            "Privilege And Gear Visibility",
        ),
        (
            "24",
            "acctgate",
            test_account_registration_gate,
            "Account Registration Auth Gate",
        ),
        (
            "25",
            "acctcrud",
            test_account_create_delete,
            "Account Create Delete Lifecycle",
        ),
        ("26", "hintqueue", test_hint_queue, "Hint Queue"),
        ("27", "dashhint", test_dashboard_hint_dialog, "Dashboard Hint Dialog"),
        ("28", "activitypage", test_activity_page, "Activity Log Page"),
        (
            "29",
            "discordsource",
            test_discord_source_activity,
            "Discord Source Activity Filter",
        ),
        (
            "30",
            "secretdisplay",
            test_config_secret_display,
            "Config Secret Display And Redaction Chain",
        ),
        ("31", "huntarchives", test_admin_hunt_archives_box, "Admin Hunt Archives Box"),
        (
            "32",
            "statusloc",
            test_status_location_immediate,
            "Status Page Location Immediate",
        ),
        (
            "33",
            "dashedits",
            test_dashboard_edits_immediate,
            "Dashboard Edits Immediate",
        ),
        ("34", "deletedlabel", test_activity_deleted_label, "Activity DELETED Label"),
        ("35", "csrf", test_csrf_rejection, "CSRF Rejection"),
        ("36", "backupdl", test_backup_download_gates, "Backup Download Gates"),
        (
            "37",
            "puzzbotchat",
            test_puzzbot_conversation,
            "PuzzBot Conversation History",
        ),
        ("38", "darkmode", test_dark_mode, "Dark Mode"),
        ("39", "linkedit", test_edit_puzzle_link, "Edit Puzzle Link"),
        ("40", "attribution", test_activity_attribution, "Activity Attribution"),
        ("41", "hintroles", test_hint_queue_roles, "Hint Queue Roles"),
        (
            "42",
            "bossteam",
            test_puzzleboss_team_self_managed,
            "Puzzleboss Team Self-Managed",
        ),
    ]

    handle_list_and_destructive(args, all_tests=all_tests)

    # Resolve which tests to run
    selected_indices = resolve_selected_tests(args, all_tests)
    if selected_indices:
        tests_to_run = [
            (f, dn) for num, _, f, dn in all_tests if int(num) in selected_indices
        ]
    else:
        tests_to_run = [(f, dn) for _, _, f, dn in all_tests]

    print("=" * 70)
    print("COMPREHENSIVE PUZZLEBOSS UI TEST SUITE")
    print("=" * 70)
    print()
    print(f"Running {len(tests_to_run)} test(s)")
    print()
    print("WARNING: About to reset hunt database (DESTRUCTIVE)")
    print("This will erase all puzzles, rounds, and activity data!")
    print("Solver accounts will be preserved.")
    print("=" * 70)
    print()

    reset_hunt()
    ensure_test_solvers_ui()

    runner = TestRunnerBase()
    for test_func, display_name in tests_to_run:
        runner.run_test(display_name, test_func)

    runner.print_summary()
    sys.exit(0 if runner.all_passed else 1)


if __name__ == "__main__":
    main()
