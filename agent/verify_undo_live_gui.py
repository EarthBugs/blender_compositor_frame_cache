# SPDX-License-Identifier: GPL-3.0-or-later

"""Check undo and redo when Live refresh runs after Blender records an edit."""

import os
from pathlib import Path
import shutil
import sys

import bpy

sys.dont_write_bytecode = True
agent_dir = Path(__file__).resolve().parent
sys.path[:0] = [str(agent_dir), str(agent_dir.parent)]
from verify_camera_cache_zoom_gui import capture, later, storage
from verify_cache import addon, direct_source, new_tree


source = os.environ.get("CACHE_UNDO_FIXTURE")
node_name = os.environ.get("CACHE_UNDO_NODE", "History cache")
fixture = Path(os.environ["CACHE_TEST_DIR"]) / "live-undo.blend"
rounds = 10
history_count = 0
replayed_steps = 0


def context():
    window = bpy.context.window_manager.windows[0]
    area = next(area for area in window.screen.areas if area.type == "VIEW_3D")
    region = next(region for region in area.regions if region.type == "WINDOW")
    return bpy.context.temp_override(window=window, area=area, region=region)


def start():
    if source:
        shutil.copyfile(source, fixture)
        bpy.ops.wm.open_mainfile(filepath=str(fixture))
    else:
        scene = bpy.context.scene
        scene.render.resolution_x = scene.render.resolution_y = 32
        scene.eevee.taa_render_samples = 1
        tree = scene.compositing_node_group = new_tree("Undo regression")
        render = direct_source(tree, scene, scene.view_layers[0].name)
        cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        cache.name = node_name
        cache.mode = "LIVE"
        tree.links.new(render.outputs["Image"], cache.inputs[0])
        tree.links.new(cache.outputs[0], tree.nodes["Group Output"].inputs[0])
        addon.sync_cache_channels(cache)
        assert bpy.ops.wm.save_as_mainfile(filepath=str(fixture)) == {"FINISHED"}
        assert bpy.ops.wm.open_mainfile(filepath=str(fixture), use_scripts=False) == {"FINISHED"}
    bpy.context.preferences.edit.use_global_undo = True
    bpy.app.handlers.undo_post.append(count_history)
    bpy.app.handlers.redo_post.append(count_history)
    later(0.4, first_edit)


def count_history(_scene):
    global history_count
    history_count += 1


def first_edit():
    with context():
        scene = bpy.context.scene
        cache = scene.compositing_node_group.nodes[node_name]
        assert capture.refresh(cache, scene=scene)
        assert bpy.ops.ed.undo_push(message="Live cache fixture") == {"FINISHED"}
    edit(0)


def edit(round_index):
    with context():
        assert bpy.context.object and bpy.context.object.mode == "OBJECT"
        assert bpy.ops.transform.translate(value=(0.05, 0, 0)) == {"FINISHED"}
    later(0.3, lambda: refresh(round_index))


def refresh(round_index):
    with context():
        scene = bpy.context.scene
        cache = scene.compositing_node_group.nodes[node_name]
        assert cache.mode == "LIVE"
        assert capture.refresh(cache, scene=scene)
    later(0.55, lambda: history_key(round_index, redo=False))


def history_key(round_index, *, redo):
    with context():
        area, window = bpy.context.area, bpy.context.window
        x, y = area.x + area.width // 2, area.y + area.height // 2
        window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        for value in ("PRESS", "RELEASE"):
            window.event_simulate(type="Z", value=value, x=x, y=y, ctrl=True, shift=redo)
    later(0.45, lambda: check_restored(round_index, redo=redo))


def check_restored(round_index, *, redo):
    global replayed_steps
    assert history_count == 2 * round_index + 1 + redo, history_count
    assert not storage.history_pending()
    with context():
        scene = bpy.context.scene
        cache = scene.compositing_node_group.nodes[node_name]
        images = storage.images_at(cache, scene, scene.frame_current)
        saved = storage.records(cache, scene).get(scene.frame_current)
        playing = False
        for playback in cache.playback_nodes():
            channel = playback["cache_input"]
            image = playback.image
            if images:
                assert image == images.get(channel), (round_index, redo, channel)
            if image is not None:
                # With automatic capture paused, a frame can become stale
                # after rebinding and stay visible while awaiting a refresh.
                assert saved and image == saved.images.get(channel), (round_index, redo, channel)
                assert image in bpy.data.images.values() and image.packed_file and all(image.size)
                playing = True
        replayed_steps += playing
    if not redo:
        history_key(round_index, redo=True)
    elif round_index + 1 < rounds:
        edit(round_index + 1)
    else:
        assert replayed_steps, "Expected at least one restored packed Live frame"
        print(f"LIVE_UNDO_REDO_PLAYBACK_OK {rounds} pairs, {replayed_steps} packed frames restored", flush=True)
        bpy.ops.wm.quit_blender()


later(0.7, start)
