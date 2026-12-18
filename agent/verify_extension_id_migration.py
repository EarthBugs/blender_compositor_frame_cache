# SPDX-License-Identifier: GPL-3.0-or-later

"""Build with the genuine old extension, then reopen with only the renamed ID."""

import hashlib
import json
import os
from pathlib import Path
import sys

import addon_utils
import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from migrate_extension_id import OLD, NEW, check_working_copy


def fingerprint(image):
    assert image is not None and image.packed_file is not None
    return {"size": list(image.size), "sha256": hashlib.sha256(image.packed_file.data).hexdigest()}


def read_fixture(extension):
    scene = bpy.context.scene
    nested = bpy.data.node_groups["Nested"]
    volume = next(node for node in nested.nodes if node.bl_idname == extension.NODE_ID)
    generic = next(node for node in nested.nodes if node.bl_idname == extension.PASS_CACHE_NODE_ID)
    frames = extension.storage.records(generic, scene)
    assert list(frames) == [1, 2]
    assert volume.captured_frame == 1 and generic.mode == "MANUAL"
    assert volume.outputs[0].is_linked and generic.outputs[0].is_linked
    assert generic.inputs[0].is_linked and volume.inputs[0].is_linked
    assert generic.inputs[0].links[0].from_socket.identifier == "Image"
    assert volume.inputs[0].links[0].from_socket.identifier == "Volume Direct"
    return {
        "legacy": fingerprint(volume.playback_node().image),
        "generic": {
            str(frame): {channel_id: fingerprint(image) for channel_id, image in item.images.items()}
            for frame, item in frames.items()
        },
    }


def create(work):
    assert addon_utils.check(OLD) == (True, True)
    os.environ["VOLUME_CACHE_TEST_MODULE"] = OLD
    from verify_cache import addon, set_up_synthetic

    scene, _display, reference, nested, source, sink = set_up_synthetic()
    reference.use = False
    volume = addon.insert_cache(nested, source.outputs["Volume Direct"], sink.inputs[0])
    branch = nested.nodes.new("NodeReroute")
    nested.links.new(source.outputs["Image"], branch.inputs[0])
    generic = addon.insert_pass_cache(nested, ((source.outputs["Image"], branch.inputs[0]),))
    generic.mode = "MANUAL"
    addon.refresh_cache(volume)
    for frame in (1, 2):
        scene.frame_set(frame)
        addon.refresh_pass_cache(generic)

    report = read_fixture(addon)
    (work / "fixture.json").write_text(json.dumps(report), encoding="utf-8")
    assert bpy.ops.wm.save_as_mainfile(filepath=str(work / "old-compositor-cache.blend")) == {"FINISHED"}
    preferences = bpy.context.preferences
    prefs = preferences.addons[OLD].preferences
    prefs.cache_limit_mib = 917
    prefs.show_cache_overlay = False
    prefs.debug_log = False
    preferences.view.show_tooltips = False
    preferences.view.render_display_type = "NONE"
    assert bpy.ops.wm.save_userpref() == {"FINISHED"}
    print("OLD_ID_PACKED_FIXTURE_CREATED", report, flush=True)


def verify(work):
    assert addon_utils.check(NEW) == (True, True)
    assert not addon_utils.check(OLD)[1]
    addon = sys.modules[NEW]
    assert bpy.ops.wm.open_mainfile(filepath=str(work / "old-compositor-cache.blend")) == {"FINISHED"}
    expected = json.loads((work / "fixture.json").read_text(encoding="utf-8"))
    assert read_fixture(addon) == expected
    print("NEW_ID_LOADED_OLD_ENGINE_NODES_LINKS_AND_PACKED_EXR", expected, flush=True)


work = check_working_copy()
action = os.environ["CACHE_FIXTURE_ACTION"]
if action == "create":
    create(work)
elif action == "verify":
    verify(work)
else:
    raise ValueError(action)
