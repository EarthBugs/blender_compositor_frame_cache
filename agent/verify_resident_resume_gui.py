# SPDX-License-Identifier: GPL-3.0-or-later

"""Test the rendered-shading edge against Blender's real viewport state."""

import sys
from pathlib import Path
from time import monotonic

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import capture, later, stop, storage
from verify_cache import addon, direct_source, new_tree
from extension import resident


class Proof:
    def __init__(self):
        self.scene = scene = bpy.context.scene
        scene.render.engine = "CYCLES"
        scene.cycles.device = "CPU"
        scene.cycles.samples = scene.cycles.preview_samples = 1
        scene.cycles.use_preview_denoising = False
        scene.render.resolution_x = scene.render.resolution_y = 32
        self.space = next(area.spaces.active for area in bpy.context.screen.areas if area.type == "VIEW_3D")
        self.space.shading.type = "SOLID"
        self.space.shading.use_compositor = "CAMERA"
        self.space.region_3d.view_perspective = "PERSP"
        tree = scene.compositing_node_group = new_tree("Composite proof")
        source = direct_source(tree, scene, scene.view_layers[0].name)
        self.cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        tree.links.new(source.outputs["Image"], self.cache.inputs[0])
        tree.links.new(self.cache.outputs[0], tree.nodes.new("CompositorNodeViewer").inputs["Image"])
        self.cache.mode = "LIVE"
        self.cache.use_resident_renderer = True
        self.deadline = monotonic() + 50

    def modes(self):
        self.space.shading.type = "MATERIAL"
        later(.55, self.outside_camera)

    def outside_camera(self):
        assert not resident.active(self.cache)
        self.space.shading.type = "RENDERED"
        later(.55, self.enter_camera_without_switch)

    def enter_camera_without_switch(self):
        assert not resident.active(self.cache)
        self.space.region_3d.view_perspective = "CAMERA"
        later(.55, self.disabled)

    def disabled(self):
        assert not resident.active(self.cache)
        self.space.shading.type = "SOLID"
        self.space.shading.use_compositor = "DISABLED"
        later(.4, lambda: setattr(self.space.shading, "type", "RENDERED"))
        later(.9, self.camera_transition)

    def camera_transition(self):
        assert not resident.active(self.cache)
        self.space.shading.type = "SOLID"
        self.space.shading.use_compositor = "CAMERA"
        self.space.region_3d.view_perspective = "CAMERA"
        later(.4, lambda: setattr(self.space.shading, "type", "RENDERED"))
        later(.55, self.camera_finished)

    def camera_finished(self):
        assert monotonic() < self.deadline, resident.status(self.cache)
        if not storage.resident_record(self.cache, self.scene):
            return .1
        assert resident.active(self.cache)
        print("RENDERED_CAMERA_TRANSITION_RESUMES_RESIDENT_OK", flush=True)
        self.space.shading.type = "SOLID"
        self.space.shading.use_compositor = "ALWAYS"
        self.space.region_3d.view_perspective = "PERSP"
        resident.reset()
        storage.clear_viewport(self.cache)
        later(.5, lambda: setattr(self.space.shading, "type", "RENDERED"))
        later(.65, self.always_finished)

    def always_finished(self):
        assert monotonic() < self.deadline, resident.status(self.cache)
        if not storage.resident_record(self.cache, self.scene):
            return .1
        assert resident.active(self.cache)
        self.cache.use_resident_renderer = False
        self.space.shading.type = "SOLID"
        later(.45, lambda: setattr(self.space.shading, "type", "RENDERED"))
        later(.9, self.disabled_setting)

    def disabled_setting(self):
        assert not resident.active(self.cache) and not self.cache.use_resident_renderer
        print("RENDERED_ALWAYS_TRANSITION_AND_SETTING_OPT_OUT_OK", flush=True)
        stop()


later(.5, lambda: later(.5, Proof().modes))
