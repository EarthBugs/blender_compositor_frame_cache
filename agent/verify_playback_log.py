# SPDX-License-Identifier: GPL-3.0-or-later

"""Check replay diagnostics in an isolated background Blender process."""

import os
from pathlib import Path
import sys
from tempfile import gettempdir

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, new_tree


storage, ui = addon.storage, addon.ui
ui._LOG_PATH = Path(gettempdir()) / "playback-diagnostic-proof.log"


def make_cache(scene, group_name, mode, frame):
    scene.compositing_node_group = new_tree(f"{group_name} root")
    group = new_tree(group_name)
    scene.compositing_node_group.nodes.new("CompositorNodeGroup").node_tree = group
    with storage.internal():
        scene.frame_set(20)
        cache = group.nodes.new(storage.PASS_CACHE)
        cache.name = "Playback sample"
        cache.mode = mode
    image = bpy.data.images.new(f"{mode} fixture image", width=4, height=4, alpha=True)
    image.pixels.foreach_set([0.25, 0.5, 0.75, 1.0] * 16)
    image.pack()
    image["cache_domain_restored"] = True
    channel = cache.inputs[0].identifier
    storage.store(cache, scene, frame, {channel: image})
    return cache, image


def expect_line(contents, event, **fields):
    fragments = [f"{key}={value!r}" for key, value in fields.items()]
    assert any(f" {event} pid={os.getpid()} " in line and all(part in line for part in fragments)
               for line in contents.splitlines()), (event, fields, contents)


class RemovedImageReference:
    def as_pointer(self):
        return 1

    @property
    def name_full(self):
        raise AssertionError("Do not read data through an image outside Main")


def run():
    assert bpy.app.background and not ui.debug_log_enabled()
    ui._DEBUG_LOG_DEFAULT = True
    manual_scene = bpy.context.scene
    manual, manual_image = make_cache(manual_scene, "Manual nested group", "MANUAL", 7)
    live_scene = bpy.data.scenes.new("Other scene")
    live, live_image = make_cache(live_scene, "Live nested group", "LIVE", 20)
    refs = storage._log_image_references(RemovedImageReference(), manual_image, None)
    assert refs == (
        {"address": "0x1", "in_main": False, "name": None},
        {"address": hex(manual_image.as_pointer()), "in_main": True, "name": manual_image.name_full},
        None,
    ), refs

    manual.playback_nodes()[0].image = None
    if "--abort-before-write" in sys.argv:
        write_log = ui.log

        def stop_before_write(event, **fields):
            write_log(event, **fields)
            if event == "playback_image_write_begin" and fields.get("action") == "undo":
                os._exit(51)

        ui.log = stop_before_write

    log_start = ui._LOG_PATH.stat().st_size
    storage._after_undo(None)
    storage._after_redo(None)
    assert manual.playback_nodes()[0].image == manual_image
    assert live.playback_nodes()[0].image == live_image
    contents = ui._LOG_PATH.read_bytes()[log_start:].decode("utf-8")
    for action in ("undo", "redo"):
        expect_line(contents, "history_restore_begin", action=action)
        expect_line(contents, "history_restore_done", action=action)
    expect_line(contents, "playback_channel_begin", scene=manual_scene.name, group=manual.id_data.name,
                node=manual.name, mode="MANUAL", frame=20, source_frame=7,
                channel_id=manual.inputs[0].identifier, action="undo")
    expect_line(contents, "playback_image_write_begin", mode="MANUAL", previous=None, action="undo")
    expect_line(contents, "playback_image_write_done", mode="MANUAL", action="undo")
    expect_line(contents, "playback_image_reused", scene=live_scene.name, group=live.id_data.name, action="redo")
    expect_line(contents, "playback_channel_done", mode="MANUAL", action="redo")

    before = ui._LOG_PATH.read_bytes()
    ui._DEBUG_LOG_DEFAULT = False
    assert not ui.debug_log_enabled()
    manual.playback_nodes()[0].image = None
    storage._after_undo(None)
    assert manual.playback_nodes()[0].image == manual_image
    assert ui._LOG_PATH.read_bytes() == before
    print("CACHE_PLAYBACK_DIAGNOSTICS_OK", flush=True)

    # Deliberately leave an Image pointer in a frame property after removing
    # its datablock, matching the state observed after native undo.
    ui._DEBUG_LOG_DEFAULT = True
    storage._detach_playback_for_history(None)
    address = live_image.as_pointer()
    live_image.user_clear()
    bpy.data.images.remove(live_image, do_unlink=False)
    frame = storage._scene_bucket(live, live_scene)["20"]
    reference, = frame["images"].values()
    assert reference.as_pointer() == address and address not in {image.as_pointer() for image in bpy.data.images}
    storage._after_undo(None)
    assert 20 not in storage.frames(live, live_scene)
    assert live.playback_nodes()[0].image is None
    assert manual.playback_nodes()[0].image == manual_image
    expect_line(ui._LOG_PATH.read_text(encoding="utf-8"), "history_cache_frame_dropped",
                action="undo", node=live.name, frame="20", live=True)
    print("UNDO_DISCARDS_REMOVED_IMAGE_BEFORE_RNA_WRITE_OK", flush=True)


if __name__ == "__main__":
    run()
