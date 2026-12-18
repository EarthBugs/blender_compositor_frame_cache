# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise ordinary link edits in a disposable Blender GUI process."""

from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from time import monotonic
import traceback

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree


def viewport_fit(cache):
    return any(
        node.inputs["Switch"].default_value
        for node in cache.node_tree.nodes if node.get("cache_viewport_switch")
    )


def run():
    scene = bpy.context.scene
    scene.render.resolution_x, scene.render.resolution_y = 160, 90
    scene.eevee.taa_render_samples = 1
    scene.eevee.taa_samples = 1
    root = new_tree("Rewire Root")
    tree = new_tree("Rewire Group")
    scene.compositing_node_group = root
    group = root.nodes.new("CompositorNodeGroup")
    group.node_tree = tree
    root.links.new(group.outputs[0], root.nodes.get("Group Output").inputs[0])
    destination = tree.nodes.get("Group Output").inputs[0]
    source = direct_source(tree, scene, scene.view_layers[0].name)
    tree.links.new(source.outputs[0], destination)
    cache = addon.insert_pass_cache(tree, ((source.outputs[0], destination),))
    scale = tree.nodes.new("CompositorNodeScale")
    scale.inputs["Type"].default_value = "Render Size"
    scale.inputs["Frame Type"].default_value = "Fit"
    tree.links.new(cache.outputs[0], scale.inputs["Image"])
    tree.links.new(scale.outputs[0], destination)
    cache.mode = "MANUAL"
    addon.refresh_pass_cache(cache)
    stored = addon.storage.records(cache, scene)
    area = next(item for item in bpy.context.screen.areas if item.type == "VIEW_3D")
    space = area.spaces.active
    space.region_3d.view_perspective = "CAMERA"
    space.shading.use_compositor = "ALWAYS"
    space.shading.type = "RENDERED"

    def begin():
        assert not viewport_fit(cache)
        tree.links.new(cache.outputs[0], destination)
        # Match the editor gesture: leave the obsolete Scale's input wired.
        assert scale.inputs["Image"].is_linked and not scale.outputs[0].is_linked
        space.region_3d.view_camera_zoom += 43
        deadline = monotonic() + 5

        def check_bypass():
            if not viewport_fit(cache):
                if monotonic() < deadline:
                    return 0.1
                raise AssertionError("Internal Fit did not turn on after reconnecting")
            tree.links.new(scale.outputs[0], destination)
            wait_for_external()
            return None

        bpy.app.timers.register(guard(check_bypass), first_interval=0.1)

    def wait_for_external():
        deadline = monotonic() + 5

        def check_external():
            if viewport_fit(cache):
                if monotonic() < deadline:
                    return 0.1
                raise AssertionError("Internal Fit did not turn off after reconnecting the external Fit")
            assert addon.storage.records(cache, scene) == stored
            print("VIEWPORT_REWIRE_AUTOMATIC_ROUTING_OK", flush=True)
            bpy.ops.wm.quit_blender()
            return None

        bpy.app.timers.register(guard(check_external), first_interval=0.1)

    bpy.app.timers.register(guard(begin), first_interval=1)


def guard(fn):
    def run_guarded():
        try:
            return fn()
        except Exception:
            traceback.print_exc()
            print("VIEWPORT_REWIRE_AUTOMATIC_ROUTING_FAILED", flush=True)
            bpy.ops.wm.quit_blender()
            return None

    return run_guarded


bpy.context.preferences.view.show_splash = False
bpy.context.preferences.filepaths.use_auto_save_temporary_files = False
session_temp = TemporaryDirectory(prefix="viewport-rewire-test-")
bpy.context.preferences.filepaths.temporary_directory = session_temp.name
bpy.app.timers.register(guard(run), first_interval=0.1)
