# SPDX-License-Identifier: GPL-3.0-or-later
"""Run once after a local development install, outside the distributed extension."""
import bpy


def enable():
    entry = bpy.context.preferences.addons.get("bl_ext.user_default.compositor_frame_cache")
    if entry is None or entry.preferences is None:
        raise RuntimeError("Enable Compositor Frame Cache in the User Default repository first")
    prefs = entry.preferences
    if not prefs.is_property_set("debug_log") or not prefs.debug_log:
        prefs.debug_log = True
        if "FINISHED" not in bpy.ops.wm.save_userpref():
            raise RuntimeError("Could not save Blender preferences")
    assert prefs.debug_log and prefs.is_property_set("debug_log")
    print("LOCAL_COMPOSITOR_FRAME_CACHE_LOG_ENABLED", flush=True)


if __name__ == "__main__":
    enable()
