#!/usr/bin/env python3
"""A changed HUNT_FOLDER_NAME is picked up without restarting the API.

Background (December 2026 exercise): the hunt folder id was looked up once
per process, so after HUNT_FOLDER_NAME was changed on the config page the
first two rounds were still created in the previous hunt's folder, until a
deploy happened to restart the workers.

Google is never called: the Drive client is a MagicMock.

Run with: pytest tests/test_hunt_folder_follows_config.py -v
"""

from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture
def gl(pbrest):
    mod = pbrest.pbgooglelib
    cfg = {
        "SKIP_GOOGLE_API": "false",
        "HUNT_FOLDER_NAME": "OldHunt",
        "BIGJIMMY_QUOTAFAIL_MAX_RETRIES": "3",
        "BIGJIMMY_QUOTAFAIL_DELAY": "5",
    }
    folders = {
        "OldHunt": [{"id": "old-id", "name": "OldHunt"}],
        "NewHunt": [{"id": "new-id", "name": "NewHunt"}],
    }
    service = MagicMock()

    def _list(**kwargs):
        name = kwargs["q"].split("'")[1]
        result = MagicMock()
        result.execute.return_value = {"files": folders.get(name, [])}
        return result

    service.files.return_value.list.side_effect = _list
    service.files.return_value.create.return_value.execute.return_value = {
        "id": "created-id"
    }
    with (
        patch.object(mod, "configstruct", cfg),
        patch.object(mod, "debug_log", lambda sev, msg: None),
        patch.object(mod, "service", service),
        patch.object(mod, "_rate_limiter", MagicMock()),
        patch.object(mod, "initdrive", lambda: 0),
        patch.object(mod, "_hunt_folder_name", "OldHunt"),
        patch.object(mod.pblib, "huntfolderid", "old-id"),
    ):
        yield type("G", (), dict(mod=mod, cfg=cfg, service=service, folders=folders))


def _created_parents(service):
    return [
        c.kwargs["body"].get("parents")
        for c in service.files.return_value.create.call_args_list
    ]


def test_unchanged_name_does_not_look_the_folder_up_again(gl):
    gl.mod.create_round_folder("Round One")
    assert gl.service.files.return_value.list.call_count == 0
    assert _created_parents(gl.service) == [["old-id"]]


def test_round_after_a_name_change_goes_into_the_new_folder(gl):
    gl.cfg["HUNT_FOLDER_NAME"] = "NewHunt"
    gl.mod.create_round_folder("Round One")
    assert _created_parents(gl.service) == [["new-id"]]
    assert gl.mod.pblib.huntfolderid == "new-id"
    # Looked up once; the next round reuses the answer.
    gl.mod.create_round_folder("Round Two")
    assert gl.service.files.return_value.list.call_count == 1
    assert _created_parents(gl.service) == [["new-id"], ["new-id"]]


def test_a_new_name_with_no_folder_creates_it(gl):
    gl.cfg["HUNT_FOLDER_NAME"] = "BrandNew"
    gl.mod.create_round_folder("Round One")
    bodies = [
        c.kwargs["body"] for c in gl.service.files.return_value.create.call_args_list
    ]
    assert bodies[0]["name"] == "BrandNew" and "parents" not in bodies[0]
    assert bodies[1]["parents"] == ["created-id"]


def test_duplicate_folder_name_raises_instead_of_killing_the_worker(gl):
    gl.folders["Twice"] = [{"id": "a", "name": "Twice"}, {"id": "b", "name": "Twice"}]
    gl.cfg["HUNT_FOLDER_NAME"] = "Twice"
    with pytest.raises(Exception, match="Multiple folders"):
        gl.mod.create_round_folder("Round One")
    # Nothing was created in the wrong place, and the old folder is still current.
    assert _created_parents(gl.service) == []
    assert gl.mod.pblib.huntfolderid == "old-id"
