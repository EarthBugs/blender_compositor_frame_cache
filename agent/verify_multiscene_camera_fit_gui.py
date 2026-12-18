# SPDX-License-Identifier: GPL-3.0-or-later

"""Check camera alignment for same-scene and cross-scene mixes of full-frame passes."""

import os
from pathlib import Path
import sys
from time import monotonic

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import (
    OUT, addon, capture, compare_screenshots, fit_enabled, gradient_scene, image_pixels,
    later, stop, storage,
)
from verify_cache import direct_source, file_output, new_tree, pixels


def socket(sockets, identifier):
    return next(item for item in sockets if item.identifier == identifier)


class Proof:
    def __init__(self):
        self.scene = scene = bpy.context.scene
        gradient_scene(scene)
        same_scene = os.getenv("CACHE_TEST_SINGLE_SCENE") == "1"
        self.framing = "Stretch" if same_scene else "Fit"
        other = scene if same_scene else scene.copy()
        if not same_scene:
            other.name = "Other source canvas"
            other.render.resolution_x, other.render.resolution_y = 960, 540
            other.render.resolution_percentage = 100
        # Capture at the formal canvas sampling rate. F12 upgrades
        # lower-resolution snapshots even when auto-fill is disabled.
        for source in {scene, other}:
            capture.set_scene_resolution(source, other.render.resolution_percentage)
        second_layer = scene.view_layers.new("Second mask")
        self.tree = tree = scene.compositing_node_group = new_tree("Mixed camera sources")
        self.target = tree.nodes["Group Output"].inputs[0]
        a = direct_source(tree, scene, scene.view_layers[0].name)
        b = direct_source(tree, scene, second_layer.name)
        c = direct_source(tree, other, other.view_layers[0].name)
        math = tree.nodes.new("ShaderNodeMath")
        math.operation = "SUBTRACT"
        tree.links.new(a.outputs["Image"], math.inputs[0])
        tree.links.new(b.outputs["Image"], math.inputs[1])
        mix = tree.nodes.new("ShaderNodeMix")
        mix.data_type = "RGBA"
        tree.links.new(math.outputs[0], socket(mix.inputs, "Factor_Float"))
        tree.links.new(a.outputs["Image"], socket(mix.inputs, "A_Color"))
        tree.links.new(c.outputs["Image"], socket(mix.inputs, "B_Color"))
        self.mixed = socket(mix.outputs, "Result_Color")
        tree.links.new(self.mixed, self.target)
        self.cache = cache = addon.insert_pass_cache(tree, ((self.mixed, self.target),))
        if not same_scene:
            other.view_layers[0].compositor_cache_keep_resolution = True
        cache.mode = "MANUAL"
        cache.auto_fill_render_frames = False
        image, = addon.refresh_pass_cache(cache, scene=scene).values()
        assert tuple(image.size) == (144, 81)
        self.expected = pixels(image)
        assert np.std(self.expected[..., 0]) > 0.03
        self.saved = storage.records(cache, scene)
        assert self.saved[scene.frame_current].full_resolution

        # An explicit crop is not a full camera canvas, even if its size matches.
        crop = tree.nodes.new("CompositorNodeCrop")
        crop.inputs["Width"].default_value, crop.inputs["Height"].default_value = image.size
        tree.links.new(self.mixed, crop.inputs["Image"])
        tree.links.new(crop.outputs[0], cache.inputs[0])
        graph = capture.Graph(scene)
        assert not storage._camera_channel(graph, graph.path(cache), cache.inputs[0], image)
        tree.links.new(self.mixed, cache.inputs[0])
        tree.nodes.remove(crop)

        self.fit = tree.nodes.new("CompositorNodeScale")
        self.fit.inputs["Type"].default_value = "Render Size"
        self.fit.inputs["Frame Type"].default_value = self.framing
        tree.links.new(cache.outputs[0], self.fit.inputs["Image"])
        self.window = bpy.context.window
        self.area = next(item for item in self.window.screen.areas if item.type == "VIEW_3D")
        self.region = next(item for item in self.area.regions if item.type == "WINDOW")
        space = self.area.spaces.active
        self.view = space.region_3d
        self.view.view_perspective = "CAMERA"
        space.overlay.show_overlays = space.show_gizmo = False
        space.shading.use_compositor = "ALWAYS"
        space.shading.type = "RENDERED"
        self.policy = storage._camera_mixture
        self.cases = [(zoom, state) for zoom in (5, 32, 46) for state in ("external", "automatic", "legacy")]
        self.shots = {}

    def run_case(self, index=0):
        zoom, state = self.cases[index]
        self.view.view_camera_zoom = zoom
        self.view.view_camera_offset = (0.025, 0.0)
        storage._camera_mixture = (lambda *args: False) if state == "legacy" else self.policy
        output = self.fit.outputs[0] if state == "external" else self.cache.outputs[0]
        self.tree.links.new(output, self.target)
        storage.apply(self.cache, self.scene)
        assert fit_enabled(self.cache) == (state == "automatic"), (zoom, state)
        if state == "automatic":
            graph = capture.Graph(self.scene)
            image = self.cache.playback_nodes()[0].image
            assert storage._camera_channel(graph, graph.path(self.cache), self.cache.inputs[0], image) == self.framing
        self.area.tag_redraw()
        later(0.8, lambda: self.snapshot(index))

    def snapshot(self, index):
        zoom, state = self.cases[index]
        path = OUT / f"mixed-fit-{zoom}-{state}.png"
        with bpy.context.temp_override(window=self.window, area=self.area, region=self.region):
            assert bpy.ops.screen.screenshot_area(filepath=str(path)) == {"FINISHED"}
        self.shots[zoom, state] = path
        if index + 1 < len(self.cases):
            self.run_case(index + 1)
            return
        for zoom in (5, 32, 46):
            ext, auto, old = (self.shots[zoom, state] for state in ("external", "automatic", "legacy"))
            maximum, mean = compare_screenshots(ext, auto)
            _, old_mean = compare_screenshots(ext, old)
            assert maximum <= 2 / 255 + 1e-6 and old_mean > 0.001, (zoom, maximum, old_mean)
            print("MIXED_CAMERA_FIT", zoom, maximum, mean, old_mean, flush=True)
        storage._camera_mixture = self.policy
        self.verify_f12()

    def verify_f12(self):
        output = OUT / "mixed-final"
        output.mkdir()
        file_output(self.tree, self.cache.outputs[0], output)
        storage.apply(self.cache, self.scene)
        assert fit_enabled(self.cache)
        states = []

        def render_pre(scene):
            if scene == self.scene and not capture._busy and not capture._preparing:
                states.append((fit_enabled(self.cache), storage.render_output_size(scene)))

        bpy.app.handlers.render_pre.append(render_pre)
        x, y = self.region.x + self.region.width // 2, self.region.y + self.region.height // 2
        for value in ("PRESS", "RELEASE"):
            self.window.event_simulate(type="F12", value=value, x=x, y=y)
        deadline = monotonic() + 15

        def check():
            if not states or capture.render_paused() or bpy.app.is_job_running("RENDER"):
                assert monotonic() < deadline
                return 0.1
            assert states == [(False, (144, 81))], states
            exr, = output.glob("*.exr")
            actual = image_pixels(exr)
            assert np.array_equal(self.expected, actual), (
                float(np.max(np.abs(self.expected - actual))), np.count_nonzero(self.expected != actual),
            )
            assert fit_enabled(self.cache)
            saved = storage.records(self.cache, self.scene)
            assert saved.keys() == self.saved.keys()
            assert all(saved[frame].images == prior.images for frame, prior in self.saved.items())
            print("MIXED_CAMERA_VIEWPORT_THREE_ZOOMS_AND_F12_OK", self.framing, flush=True)
            return stop()

        later(0.2, check)


if __name__ == "__main__":
    later(0.5, lambda: Proof().run_case())
