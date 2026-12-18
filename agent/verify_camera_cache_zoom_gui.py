# SPDX-License-Identifier: GPL-3.0-or-later

"""Compare native external Fit with cached camera output after real wheel events."""

import os
from pathlib import Path
import sys
from time import monotonic
import traceback

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, file_output, new_tree, pixels


OUT = Path(os.environ["CACHE_TEST_DIR"])
capture, storage = addon.capture, addon.storage
bpy.context.preferences.view.show_splash = False
bpy.context.preferences.view.render_display_type = "NONE"
bpy.context.preferences.filepaths.use_auto_save_temporary_files = False


def stop():
    bpy.ops.wm.quit_blender()
    return None


def later(delay, action):
    def guarded():
        try:
            return action()
        except Exception:
            traceback.print_exc()
            sys.stderr.flush()
            os._exit(1)

    bpy.app.timers.register(guarded, first_interval=delay)


def gradient_scene(scene):
    scene.render.resolution_x, scene.render.resolution_y = 192, 108
    scene.render.resolution_percentage = 75
    scene.render.dither_intensity = 0
    scene.eevee.taa_render_samples = 1
    scene.eevee.taa_samples = 1
    scene.view_settings.view_transform = "Raw"
    scene.view_settings.look = "None"
    camera = scene.camera
    camera.location = (0, 0, 10)
    camera.rotation_euler = (0, 0, 0)
    camera.data.type = "ORTHO"
    camera.data.ortho_scale = 4
    camera.data.sensor_fit = "HORIZONTAL"
    cube = bpy.data.objects["Cube"]
    cube.hide_render = cube.hide_viewport = True

    mesh = bpy.data.meshes.new("Camera gradient")
    mesh.from_pydata([(-2, -1.125, 0), (2, -1.125, 0), (2, 1.125, 0), (-2, 1.125, 0)], [], [(0, 1, 2, 3)])
    mesh.update()
    uv = mesh.uv_layers.new()
    for item, value in zip(uv.uv, ((0, 0), (1, 0), (1, 1), (0, 1)), strict=True):
        item.vector = value
    plane = bpy.data.objects.new("Camera gradient", mesh)
    scene.collection.objects.link(plane)
    material = bpy.data.materials.new("Position colors")
    plane.data.materials.append(material)
    tree = material.node_tree
    position = tree.nodes.new("ShaderNodeTexCoord")
    color = tree.nodes.new("ShaderNodeEmission")
    tree.links.new(position.outputs["UV"], color.inputs[0])
    tree.links.new(color.outputs[0], next(node for node in tree.nodes if node.type == "OUTPUT_MATERIAL").inputs[0])


def image_pixels(path, *, screenshot=False):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        if not screenshot:
            return pixels(image)
        image.colorspace_settings.is_data = True
        width, height = image.size
        data = np.empty(width * height * 4, dtype=np.float32)
        image.pixels.foreach_get(data)
        data = data.reshape(height, width, 4)
        return data[height // 2 - 25:height // 2 + 25, width // 2 - 125:width // 2 + 125, :3].copy()
    finally:
        bpy.data.images.remove(image)


def compare(first, second):
    assert np.std(first[..., 0]) > 0.01
    difference = np.abs(first - second)
    return float(difference.max()), float(difference.mean())


def compare_screenshots(first, second):
    # Decoding screenshots through bpy adds temporary Image datablocks.
    # Keep those test-only updates out of the Live capture scheduler.
    with storage.internal():
        try:
            return compare(image_pixels(first, screenshot=True), image_pixels(second, screenshot=True))
        finally:
            bpy.context.view_layer.update()


def fit_enabled(cache):
    return any(
        node.inputs["Switch"].default_value
        for node in cache.node_tree.nodes if node.get("cache_viewport_switch")
    )


def camera_state(scene):
    return tuple(tuple(row) for row in scene.camera.matrix_world), scene.camera.data.ortho_scale


class Proof:
    def __init__(self):
        self.scene = scene = bpy.context.scene
        gradient_scene(scene)
        self.reference = reference = scene.view_layers.new("Cached reference")
        reference.use = False
        self.tree = tree = scene.compositing_node_group = new_tree("Camera Fit proof")
        self.target = tree.nodes["Group Output"].inputs[0]
        self.raw_port = direct_source(tree, scene, reference.name).outputs["Image"]
        invert = tree.nodes.new("CompositorNodeInvert")
        tree.links.new(self.raw_port, invert.inputs["Color"])
        tint = tree.nodes.new("CompositorNodeColorCorrection")
        tree.links.new(invert.outputs[0], tint.inputs["Image"])
        next(socket for socket in tint.inputs if socket.identifier == "Master Gain").default_value = 0.8
        self.processed_port = tint.outputs[0]
        tree.links.new(self.processed_port, self.target)
        self.cache = addon.insert_pass_cache(tree, ((self.processed_port, self.target),))
        self.cache.mode = "LIVE"
        self.fit = tree.nodes.new("CompositorNodeScale")
        self.fit.inputs["Type"].default_value = "Render Size"
        self.fit.inputs["Frame Type"].default_value = "Fit"
        tree.links.new(self.cache.outputs[0], self.fit.inputs["Image"])
        tree.links.new(self.fit.outputs[0], self.target)
        self.window = bpy.context.window
        self.area = next(item for item in self.window.screen.areas if item.type == "VIEW_3D")
        self.region = next(item for item in self.area.regions if item.type == "WINDOW")
        space = self.area.spaces.active
        self.view = space.region_3d
        self.view.view_perspective = "CAMERA"
        space.overlay.show_overlays = False
        space.shading.use_compositor = "ALWAYS"
        space.shading.type = "RENDERED"
        assert not space.lock_camera
        bpy.context.view_layer.update()
        self.original_camera = camera_state(scene)
        self.records = {}
        self.snapshots = {}
        self.zoom = {}
        self.samples = []
        original_render = capture._render_passes

        def read(scene, layer, directory, passes, **kwargs):
            self.samples.append((layer.name, scene.render.resolution_percentage, storage.render_output_size(scene)))
            return original_render(scene, layer, directory, passes, **kwargs)

        capture._render_passes = read

    def capture(self, percent):
        self.cache.resolution_percent = percent
        addon.refresh_pass_cache(self.cache)
        image, = storage.images_at(self.cache, self.scene, self.scene.frame_current).values()
        assert tuple(image.size) == storage.sample_size((144, 81), percent), tuple(image.size)
        assert tuple(image.get("cache_original_size", image.size)) == (144, 81)
        assert self.scene.render.resolution_percentage == 75 and not self.reference.use
        assert storage.has_valid_frame(self.cache, self.scene, self.scene.frame_current)
        self.records = storage.records(self.cache, self.scene)

    def shot(self, key):
        if self.cache.mode == "LIVE":
            assert storage.records(self.cache, self.scene) == self.records
            assert storage.has_valid_frame(self.cache, self.scene, self.scene.frame_current)
        assert camera_state(self.scene) == self.original_camera
        name = OUT / (key + ".png")
        with bpy.context.temp_override(window=self.window, area=self.area, region=self.region):
            assert bpy.ops.screen.screenshot_area(filepath=str(name)) == {"FINISHED"}
        self.snapshots[key] = name
        self.zoom[key] = self.view.view_camera_zoom

    def begin(self):
        self.view.view_camera_zoom = 38
        self.view.view_camera_offset = (0.047, -0.038)
        self.capture(50)
        assert not fit_enabled(self.cache)
        later(1.0, lambda: self.settle_shot("external-start", self.external_wheel))

    def settle_shot(self, key, advance):
        self.shot(key)
        advance()

    def wheel(self, kind):
        x, y = self.region.x + self.region.width // 2, self.region.y + self.region.height // 2
        self.window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        self.window.event_simulate(type="WHEELUPMOUSE", value="PRESS", x=x, y=y)
        if kind == "external":
            later(0.95, lambda: self.settle_shot("external-wheel", self.internal_start))
        else:
            later(0.95, lambda: self.settle_shot("internal-wheel", self.check_fit))

    def external_wheel(self):
        self.wheel("external")

    def internal_start(self):
        assert self.zoom["external-wheel"] != self.zoom["external-start"]
        assert self.samples == [("Cached reference", 50, (96, 54))], self.samples
        self.tree.links.new(self.cache.outputs[0], self.target)
        assert self.fit.inputs["Image"].is_linked and not self.fit.outputs[0].is_linked
        self.view.view_camera_zoom = 38
        self.view.view_camera_offset = (0.047, -0.038)
        later(1.0, self.internal_first)

    def internal_first(self):
        assert fit_enabled(self.cache)
        self.shot("internal-start")
        self.wheel("internal")

    def check_fit(self):
        for view in ("start", "wheel"):
            ext, inner = "external-" + view, "internal-" + view
            assert self.zoom[ext] == self.zoom[inner]
            maximum, average = compare_screenshots(self.snapshots[ext], self.snapshots[inner])
            assert maximum <= 2 / 255 + 1e-5, (view, maximum, average)
            print("CAMERA_EXTERNAL_INTERNAL_FIT_PIXEL_DIFF", view, self.zoom[inner], maximum, average, flush=True)
        assert len(self.samples) == 1, self.samples

        mix = self.tree.nodes.new("ShaderNodeMix")
        mix.data_type = "RGBA"
        value = next(socket for socket in mix.inputs if socket.identifier == "Factor_Float")
        a = next(socket for socket in mix.inputs if socket.identifier == "A_Color")
        b = next(socket for socket in mix.inputs if socket.identifier == "B_Color")
        out = next(socket for socket in mix.outputs if socket.identifier == "Result_Color")
        self.tree.links.new(self.cache.outputs[0], a)
        self.tree.links.new(self.fit.outputs[0], b)
        self.tree.links.new(out, self.target)
        value.default_value = 0
        later(0.8, lambda: self.mixed_direct(mix, value))

    def mixed_direct(self, mix, value):
        assert fit_enabled(self.cache)
        self.shot("mixed-direct")
        value.default_value = 1
        later(0.8, lambda: self.mixed_fit(mix))

    def mixed_fit(self, mix):
        self.shot("mixed-external")
        maximum, average = compare_screenshots(self.snapshots["mixed-direct"], self.snapshots["mixed-external"])
        print("CAMERA_MIXED_FANOUT_SECOND_FIT_DIFF", maximum, average, flush=True)
        self.tree.links.new(self.cache.outputs[0], self.target)
        self.tree.nodes.remove(mix)
        assert len(self.samples) == 1, self.samples

        # Change only the sampling control at the zoomed state. This is the
        # second deliberate capture in the test.
        self.capture(75)
        assert self.samples == [("Cached reference", 50, (96, 54)), ("Cached reference", 75, (144, 81))]
        later(0.85, self.check_legacy)

    def check_legacy(self):
        assert len(self.samples) == 2, self.samples
        self.shot("processed-full")
        scene = self.scene
        image, = storage.images_at(self.cache, scene, scene.frame_current).values()
        self.cache.mode = "MANUAL"
        self.tree.links.new(self.raw_port, self.target)
        self.legacy = addon.insert_pass_cache(self.tree, ((self.raw_port, self.target),))
        self.legacy.mode = "MANUAL"
        # Same packed image data, with the historical Volume snapshot marker.
        clone = image.copy()
        assert clone.packed_file and clone.packed_file.data == image.packed_file.data
        storage.import_volume_snapshot(self.legacy, (scene,), scene.frame_current, clone, 0)
        storage.apply(self.legacy, scene)
        assert fit_enabled(self.legacy)
        self.expected = pixels(clone)
        later(0.8, self.finish)

    def finish(self):
        # Prove that the migrated snapshot still reaches the same view pixels.
        self.shot("migrated-volume")
        maximum, average = compare_screenshots(self.snapshots["processed-full"], self.snapshots["migrated-volume"])
        assert maximum <= 2 / 255 + 1e-5, (maximum, average)
        print("CAMERA_MIGRATED_VOLUME_VIEWPORT_DIFF", maximum, average, flush=True)
        target = OUT / "final"
        target.mkdir()
        file_output(self.tree, self.legacy.outputs[0], target)
        final_switches = []

        def final(scene):
            if scene == self.scene and not capture._busy and not capture._preparing:
                final_switches.append(fit_enabled(self.legacy))

        bpy.app.handlers.render_pre.append(final)
        x, y = self.region.x + self.region.width // 2, self.region.y + self.region.height // 2
        self.window.event_simulate(type="F12", value="PRESS", x=x, y=y)
        self.window.event_simulate(type="F12", value="RELEASE", x=x, y=y)
        deadline = monotonic() + 15

        def verify():
            if not final_switches or capture.render_paused() or bpy.app.is_job_running("RENDER"):
                assert monotonic() < deadline
                return 0.1
            assert final_switches == [False], final_switches
            exr, = target.glob("*.exr")
            assert np.array_equal(self.expected, image_pixels(exr))
            assert fit_enabled(self.legacy) and len(self.samples) == 2
            print("REAL_WHEEL_LIVE_NO_RECAPTURE_PROCESSED_AND_MIGRATED_FIT_F12_OK", self.samples, flush=True)
            stop()
            return None

        later(0.2, verify)


def run():
    Proof().begin()


if __name__ == "__main__":
    later(0.45, run)
    bpy.app.timers.register(stop, first_interval=33.0)
