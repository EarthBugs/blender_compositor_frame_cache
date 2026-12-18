# SPDX-License-Identifier: GPL-3.0-or-later

"""Compare external Fit, automatic Fit and legacy matte playback in a real camera viewport."""

from pathlib import Path
import sys
from time import monotonic

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import OUT, addon, capture, fit_enabled, later, stop, storage
from verify_cache import file_output, new_tree, pixels


bpy.context.preferences.view.show_splash = False


def image_pixels(path, *, screenshot=False):
    image = bpy.data.images.load(str(path), check_existing=False)
    try:
        if not screenshot:
            return pixels(image)
        image.colorspace_settings.is_data = True
        width, height = image.size
        data = np.empty(width * height * 4, dtype=np.float32)
        image.pixels.foreach_get(data)
        return data.reshape(height, width, 4)[45:-60, 65:-20, :3].copy()
    finally:
        bpy.data.images.remove(image)


def build_right_car(scene):
    # A single object carries the combined body, roof and wheels into one Crypto ID.
    car_rects = ((1.10, -0.08, 1.72, 0.19), (1.28, 0.19, 1.58, 0.29),
                 (1.17, -0.18, 1.25, -0.08), (1.57, -0.18, 1.65, -0.08))
    vertices = [(x, y, 0) for a, b, c, d in car_rects for x, y in ((a, b), (c, b), (c, d), (a, d))]
    mesh = bpy.data.meshes.new("Car shape")
    mesh.from_pydata(vertices, [], [tuple(range(i, i + 4)) for i in range(0, len(vertices), 4)])
    mesh.update()
    car = bpy.data.objects.new("Right white car", mesh)
    scene.collection.objects.link(car)
    return car


def add_matte(tree, scene, car):
    crypto = tree.nodes.new("CompositorNodeCryptomatteV2")
    crypto.source = "RENDER"
    crypto.scene = scene
    crypto.matte_id = car.name
    assert crypto.layer_name == "Source.Layer.CryptoObject"
    unrelated = tree.nodes.new("CompositorNodeImage")
    unrelated.image = bpy.data.images.new("Unrelated small image", width=3, height=2)
    tree.links.new(unrelated.outputs[0], crypto.inputs[0])
    return crypto.outputs["Matte"]


def neighboring_pixels(mask, radius=1):
    height, width = mask.shape
    padded = np.pad(mask, radius)
    offsets = range(radius * 2 + 1)
    neighbors = np.zeros_like(mask)
    for y in offsets:
        for x in offsets:
            np.logical_or(neighbors, padded[y:y + height, x:x + width], out=neighbors)
    return neighbors


class Proof:
    cases = tuple((zoom, state) for zoom in (0, 26, 38) for state in ("external", "automatic", "legacy"))

    def __init__(self):
        self.scene = scene = bpy.context.scene
        scene.render.resolution_x, scene.render.resolution_y = 1920, 1080
        scene.render.resolution_percentage = 200
        scene.render.compositor_precision = "FULL"
        scene.render.dither_intensity = 0
        scene.eevee.taa_samples = scene.eevee.taa_render_samples = 1
        scene.view_settings.view_transform = "Raw"
        scene.view_settings.look = "None"
        scene.camera.data.passepartout_alpha = 1
        scene.camera.rotation_euler = (0, 0, 0)
        scene.camera.location = (0, 0, 10)
        scene.camera.data.type = "ORTHO"
        scene.camera.data.ortho_scale = 4
        scene.objects["Cube"].hide_viewport = scene.objects["Cube"].hide_render = True
        self.car = build_right_car(scene)
        self.source_layer = bpy.context.view_layer
        self.source_layer.name = "Source.Layer"
        self.source_layer.use_pass_cryptomatte_object = True
        root = scene.compositing_node_group = new_tree("Native full-resolution reference")
        matte = add_matte(root, scene, self.car)
        root.links.new(matte, root.nodes["Group Output"].inputs[0])

        baseline = OUT / "native-full"
        baseline.mkdir()
        file_output(root, matte, baseline)
        assert bpy.ops.render.render(scene=scene.name, write_still=False) == {"FINISHED"}
        reference, = baseline.glob("*.exr")
        self.expected = image_pixels(reference)
        assert self.expected.shape == (2160, 3840, 4)
        ys, xs = np.where(self.expected[..., 0] > 0.9)
        assert len(ys) > 100_000 and xs.min() > 2800, (len(ys), xs.min() if len(xs) else None)

    def capture_source(self):
        if capture.render_paused():
            return 0.2
        scene = self.scene
        self.root = root = scene.compositing_node_group = new_tree("Camera Crypto Matte Fit")
        self.tree = tree = new_tree("Nested camera matte cache")
        group = root.nodes.new("CompositorNodeGroup")
        group.node_tree = tree
        self.group_out = group.outputs[0]
        self.target = root.nodes["Group Output"].inputs[0]
        root.links.new(self.group_out, self.target)
        child_output = tree.nodes["Group Output"].inputs[0]
        matte = add_matte(tree, scene, self.car)
        tree.links.new(matte, child_output)
        self.cache = cache = addon.insert_pass_cache(tree, ((matte, child_output),))
        cache.mode = "MANUAL"
        assert capture.resolution_sources(cache, scene) == ((scene, self.source_layer),)
        capture.set_source_resolution(scene, self.source_layer, 100)
        self.source_renders = []

        def sample(render_scene):
            if render_scene == scene:
                settings = render_scene.render
                self.source_renders.append((settings.resolution_percentage, storage.render_output_size(render_scene)))

        bpy.app.handlers.render_pre.append(sample)
        try:
            addon.refresh_pass_cache(cache)
        finally:
            bpy.app.handlers.render_pre.remove(sample)
        assert self.source_renders == [(100, (1920, 1080))], self.source_renders
        assert scene.render.resolution_percentage == 200
        image, = storage.images_at(cache, scene, scene.frame_current).values()
        assert image.packed_file and tuple(image.size) == (3840, 2160)
        assert not storage.records(cache, scene)[scene.frame_current].full_resolution
        preview = pixels(image)[..., 0]
        reference = self.expected[..., 0]
        low, full = preview > 0.9, reference > 0.9
        assert np.any(preview != reference), "The preview unexpectedly used the high-resolution native matte"
        assert not np.any(low & ~neighboring_pixels(full, 2))
        assert not np.any(full & ~neighboring_pixels(low, 2))
        print("CRYPTOMATTE_NESTED_SOURCE_CAPTURE_AND_RESTORED_DOMAIN", self.source_renders, tuple(image.size),
              float(np.mean(np.abs(preview - reference))), flush=True)

        self.fit = self.root.nodes.new("CompositorNodeScale")
        self.fit.inputs["Type"].default_value = "Render Size"
        self.fit.inputs["Frame Type"].default_value = "Fit"
        self.root.links.new(self.group_out, self.fit.inputs["Image"])
        self.window = bpy.context.window
        self.area = next(item for item in self.window.screen.areas if item.type == "VIEW_3D")
        self.region = next(item for item in self.area.regions if item.type == "WINDOW")
        self.space = self.area.spaces.active
        self.space.overlay.show_overlays = self.space.show_gizmo = False
        self.space.show_region_toolbar = self.space.show_region_ui = False
        self.space.region_3d.view_perspective = "CAMERA"
        self.space.shading.use_compositor = "ALWAYS"
        self.space.shading.type = "RENDERED"
        self.fit_policy = storage._camera_channel
        self.snapshots = {}
        self.run_case(0)

    def configure(self, *, external=False, legacy=False):
        # Pre-fix _camera_channel rejected Cryptomatte; disable the predicate for that control.
        storage._camera_channel = (lambda *_args: False) if legacy else self.fit_policy
        self.root.links.new(self.fit.outputs[0] if external else self.group_out, self.target)
        storage.apply(self.cache, self.scene)
        bpy.context.view_layer.update()
        self.root.update_tag()
        self.area.tag_redraw()

    def run_case(self, index):
        zoom, state = self.cases[index]
        self.space.region_3d.view_camera_zoom = zoom
        self.space.region_3d.view_camera_offset = (0, 0)
        self.configure(external=state == "external", legacy=state == "legacy")
        later(1.0, lambda: self.snapshot(index))

    def snapshot(self, index):
        zoom, state = self.cases[index]
        assert fit_enabled(self.cache) == (state == "automatic"), (zoom, state)
        path = OUT / f"camera-{zoom}-{state}.png"
        with bpy.context.temp_override(window=self.window, area=self.area, region=self.region):
            assert bpy.ops.screen.screenshot_area(filepath=str(path)) == {"FINISHED"}
        with storage.internal():
            self.snapshots[zoom, state] = image_pixels(path, screenshot=True)
        if index + 1 < len(self.cases):
            self.run_case(index + 1)
        else:
            self.check_viewports()

    def check_viewports(self):
        for zoom in (0, 26, 38):
            external, automatic, legacy = (self.snapshots[zoom, state] for state in ("external", "automatic", "legacy"))
            difference = np.abs(automatic - external)
            reference, actual, old = ((sample > 0.9).all(axis=2) for sample in (external, automatic, legacy))
            white = tuple(int(np.count_nonzero(sample)) for sample in (reference, actual, old))
            print("CRYPTOMATTE_CAMERA_FIT", zoom, white, float(difference.max()), float(difference.mean()), flush=True)
            assert white[0] > 1000 and white[2] == 0, (zoom, white)
            # The two scaling paths can round the binary mask edge differently.
            assert not np.any(reference & ~neighboring_pixels(actual)), (zoom, white)
            assert not np.any(actual & ~neighboring_pixels(reference)), (zoom, white)
            assert difference.mean() < 0.0005, (zoom, white)
        self.configure()
        assert fit_enabled(self.cache)
        self.verify_final()

    def verify_final(self):
        folder = OUT / "f12-full"
        folder.mkdir()
        file_output(self.root, self.group_out, folder)
        states = []

        def on_render(scene):
            if scene == self.scene and not capture._busy and not capture._preparing:
                states.append((fit_enabled(self.cache), scene.render.resolution_percentage, storage.render_output_size(scene)))

        bpy.app.handlers.render_pre.append(on_render)
        x = self.region.x + self.region.width // 2
        y = self.region.y + self.region.height // 2
        for value in ("PRESS", "RELEASE"):
            self.window.event_simulate(type="F12", value=value, x=x, y=y)
        deadline = monotonic() + 18

        def check():
            if not states or capture.render_paused() or bpy.app.is_job_running("RENDER"):
                assert monotonic() < deadline
                return 0.1
            assert states == [(False, 200, (3840, 2160))], states
            frame, = folder.glob("*.exr")
            assert np.array_equal(image_pixels(frame), self.expected)
            assert fit_enabled(self.cache)
            image, = storage.images_at(self.cache, self.scene, self.scene.frame_current).values()
            assert np.array_equal(pixels(image), self.expected)
            assert storage.records(self.cache, self.scene)[self.scene.frame_current].full_resolution
            print("CRYPTOMATTE_CAMERA_FULL_FIT_AND_NATIVE_F12_OK", flush=True)
            stop()
            return None

        later(0.2, check)


def run():
    later(0.5, Proof().capture_source)


if __name__ == "__main__":
    later(0.5, run)
