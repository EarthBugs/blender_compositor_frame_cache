# SPDX-License-Identifier: GPL-3.0-or-later

"""Move an extension's enabled entry and preferences between repository IDs.

Run after installing both IDs in a disposable Blender config copy. This script
writes only that copy, and refuses to run against the regular user folder.
The caller separately verifies the result from a fresh Blender process before
replacing the real userpref.blend.
"""

import json
import os
from pathlib import Path
import sys

import addon_utils
import bpy


OLD = "bl_ext.user_default.compositor_volume_cache"
NEW = "bl_ext.user_default.compositor_frame_cache"
PREFERENCES = ("cache_limit_mib", "show_cache_overlay", "debug_log")


def snapshot(entry, preferences):
    return {
        "cache_enabled": entry is not None,
        "cache_settings": (
            {name: getattr(entry.preferences, name) for name in PREFERENCES}
            if entry is not None and entry.preferences is not None else {}
        ),
        "other_addons": [item.module for item in preferences.addons if item.module not in {OLD, NEW}],
        "language": preferences.view.language,
        "tooltips": preferences.view.show_tooltips,
        "render_display": preferences.view.render_display_type,
        "repositories": [
            [repo.module, bool(repo.enabled), repo.remote_url]
            for repo in preferences.extensions.repos
        ],
    }


def check_working_copy():
    work = Path(os.environ["CACHE_MIGRATION_WORK"]).resolve(strict=True)
    config = Path(bpy.utils.user_resource("CONFIG")).resolve(strict=True)
    prefs_file = config / "userpref.blend"
    real_config = (
        Path(os.environ["APPDATA"]) / "Blender Foundation" / "Blender" / "5.2" / "config"
    ).resolve()
    assert bpy.app.background and config.is_relative_to(work) and config != real_config, config
    assert prefs_file.is_file(), prefs_file
    return work


def main():
    work = check_working_copy()
    preferences = bpy.context.preferences
    old = preferences.addons.get(OLD)
    new = preferences.addons.get(NEW)
    action = os.environ["CACHE_MIGRATION_ACTION"]
    report = work / "preferences.json"
    if action == "migrate":
        assert new is None, "The staging config already contains the new preference entry"
        if old is not None:
            assert addon_utils.check(OLD) == (True, True), addon_utils.check(OLD)
            assert old.preferences is not None
        before = snapshot(old, preferences)
        if old is not None:
            addon_utils.disable(OLD, default_set=False)
            old.module = NEW
            assert addon_utils.enable(NEW, default_set=False) is not None
            assert addon_utils.check(NEW) == (True, True)
        assert OLD not in preferences.addons and not addon_utils.check(OLD)[1]
        after = snapshot(preferences.addons.get(NEW), preferences)
        assert after == before, (before, after)
        report.write_text(json.dumps(before, ensure_ascii=False), encoding="utf-8")
        assert bpy.ops.wm.save_userpref() == {"FINISHED"}
        print("EXTENSION_PREFS_MIGRATED", before["cache_enabled"], before["cache_settings"], flush=True)
    elif action == "verify":
        assert OLD not in preferences.addons and not addon_utils.check(OLD)[1]
        actual = snapshot(new, preferences)
        assert actual == json.loads(report.read_text(encoding="utf-8")), actual
        assert bool(addon_utils.check(NEW)[1]) == actual["cache_enabled"]
        print("EXTENSION_PREFS_FRESH_START_OK", actual["cache_enabled"], actual["cache_settings"], flush=True)
    else:
        raise ValueError(action)


if __name__ == "__main__":
    sys.dont_write_bytecode = True
    main()
