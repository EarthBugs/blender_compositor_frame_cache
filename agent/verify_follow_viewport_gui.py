# SPDX-License-Identifier: GPL-3.0-or-later

"""Validate real camera wheel/pan sampling, projection and runtime-only ROI data."""

from dataclasses import replace
from importlib import import_module
from pathlib import Path
import sys
from time import monotonic

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import (
    OUT, Proof, addon, camera_state, capture, compare_screenshots, file_output, fit_enabled,
    image_pixels, later, stop, storage,
)

viewport_follow = import_module(f"{addon.__name__}.viewport_follow")
live_refresh = import_module(f"{addon.__name__}.live_refresh")
domain_for = import_module(f"{addon.__name__}.viewport_domain").domain_for


class ViewportProof(Proof):
    def __init__(self):
        super().__init__()
        self.history = {}
        self.viewport_record = None
        commit = live_refresh._commit

        def observe(job, valid, response):
            previous = self.record()
            commit(job, valid, response)
            current = self.record()
            if current and current != previous:
                image, = current.images.values()
                self.samples.append((self.reference.name, 100, tuple(image.size)))

        live_refresh._commit = observe

    def viewport(self):
        return viewport_follow._candidates((self.window,))[self.scene]

    def record(self):
        return storage.viewport_record(self.cache, self.scene)

    def begin_roi(self):
        assert not self.cache.follow_viewport
        self.scene.camera.scale = (2.0, 0.7, 1.4)
        self.scene.camera.data.show_passepartout = True
        self.scene.camera.data.passepartout_alpha = 1.0
        bpy.context.view_layer.update()
        self.original_camera = camera_state(self.scene)
        self.view.view_camera_zoom = 103.0
        self.view.view_camera_offset = (0.17, -0.14)
        self.capture(75)
        self.history = storage.records(self.cache, self.scene)
        later(1.0, self.baseline)

    def baseline(self):
        viewport = self.viewport()
        bounds = domain_for(viewport, 75)
        assert bounds and bounds.clipped and (bounds.x0 or bounds.y0), bounds
        assert self.scene.camera == viewport.camera
        assert domain_for(replace(viewport, camera=None), 75) is None
        small = domain_for(viewport, 1)
        assert small and min(small.width, small.height) >= 4
        with storage.internal():
            scene = self.scene
            limits = scene.render.border_min_x, scene.render.border_max_x
            try:
                scene.render.use_border = True
                scene.render.border_min_x = 0.25
                scene.render.border_max_x = 0.85
                assert domain_for(viewport, 75) is not None
                scene.render.use_border = False
                scene.render.use_multiview = True
                assert domain_for(viewport, 75) is None
                scene.render.use_multiview = False
                scene.camera.data.type = "PANO"
                assert domain_for(viewport, 75) is None
            finally:
                scene.render.use_border = False
                scene.render.border_min_x, scene.render.border_max_x = limits
                scene.render.use_multiview = False
                scene.camera.data.type = "ORTHO"
                bpy.context.view_layer.update()
        print("VIEWPORT_DOMAIN_NATIVE_BORDER_AND_MULTIVIEW_PANORAMA_FALLBACK", flush=True)
        assert not fit_enabled(self.cache)
        self.snapshot("regular-initial")
        # Keep the older external Fit input wired while replacing its output.
        self.tree.links.new(self.cache.outputs[0], self.target)
        self.cache.follow_viewport = True
        self.when_ready("roi-initial", 2, self.compare_initial)

    def snapshot(self, name):
        filename = OUT / (name + ".png")
        with bpy.context.temp_override(window=self.window, area=self.area, region=self.region):
            assert bpy.ops.screen.screenshot_area(filepath=str(filename)) == {"FINISHED"}
        self.snapshots[name] = filename

    def when_ready(self, name, minimum_calls, after):
        deadline = monotonic() + 12

        def poll():
            viewport = self.viewport()
            current = self.record()
            if (not viewport or not current or len(self.samples) < minimum_calls
                    or not storage.viewport_valid(self.cache, self.scene, self.scene.frame_current, viewport)):
                assert monotonic() < deadline, (name, self.samples, current)
                return 0.1
            assert len(self.samples) == minimum_calls, (name, self.samples)
            assert current.camera == self.scene.camera
            assert camera_state(self.scene) == self.original_camera
            assert storage.records(self.cache, self.scene) == self.history
            channel, = current.images
            sample = current.domains[channel]
            assert tuple(current.images[channel].size) == sample.sample_size
            assert self.samples[-1][2] == sample.sample_size
            assert sample.clipped
            assert (sample.x0, sample.y0, *sample.sample_size) != (0, 0, sample.width, sample.height)
            print("VIEWPORT_CAPTURE", name, sample, self.samples[-1], viewport.zoom, viewport.offset, flush=True)
            self.viewport_record = current
            later(0.55, lambda: self.draw_and_continue(name, after))
            return None

        later(0.10, poll)

    def draw_and_continue(self, name, after):
        assert self.record() == self.viewport_record
        assert fit_enabled(self.cache)
        self.snapshot(name)
        after()

    def compare_initial(self):
        maximum, mean = compare_screenshots(self.snapshots["regular-initial"], self.snapshots["roi-initial"])
        # The regular pass and ROI are sampled at different resolutions.
        # The asymmetric XY color gradient still has to project to the same place.
        assert maximum < .035 and mean < .012, (maximum, mean)
        print("VIEWPORT_ROI_VS_REGULAR_PROJECTION_RGB", maximum, mean, flush=True)
        self.initial = self.viewport_record
        self.old_zoom = self.view.view_camera_zoom
        x, y = self.pointer()
        self.window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        self.window.event_simulate(type="WHEELUPMOUSE", value="PRESS", x=x, y=y)
        self.when_ready("roi-wheel", 3, self.pan)

    def pointer(self):
        return self.region.x + self.region.width // 2, self.region.y + self.region.height // 2

    def pan(self):
        assert self.view.view_camera_zoom != self.old_zoom
        assert self.viewport_record.domains != self.initial.domains
        self.after_wheel = self.viewport_record
        self.old_offset = tuple(self.view.view_camera_offset)
        x, y = self.pointer()
        self.window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        self.window.event_simulate(type="MIDDLEMOUSE", value="PRESS", x=x, y=y, shift=True)
        self.window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x + 94, y=y + 51, shift=True)
        self.window.event_simulate(type="MIDDLEMOUSE", value="RELEASE", x=x + 94, y=y + 51, shift=True)
        self.when_ready("roi-pan", 4, self.verify_stationary)

    def verify_stationary(self):
        assert self.view.view_camera_zoom != self.old_zoom
        assert tuple(self.view.view_camera_offset) != self.old_offset
        assert self.viewport_record.domains != self.after_wheel.domains
        later(.7, self.test_disable)

    def test_disable(self):
        assert len(self.samples) == 4 and self.record() == self.viewport_record
        self.cache.follow_viewport = False
        assert self.record() is None
        playback = self.cache.playback_nodes()[0]
        assert playback.image in self.history[self.scene.frame_current].images.values()
        later(.55, self.test_reenable)

    def test_reenable(self):
        assert len(self.samples) == 4
        self.snapshot("regular-pan")
        maximum, mean = compare_screenshots(self.snapshots["regular-pan"], self.snapshots["roi-pan"])
        assert maximum < .035 and mean < .012, (maximum, mean)
        print("PANNED_ROI_VS_REGULAR_PROJECTION_RGB", maximum, mean, flush=True)
        self.cache.follow_viewport = True
        self.when_ready("roi-again", 5, self.final)

    def final(self):
        target = OUT / "formal"
        target.mkdir()
        file_output(self.tree, self.cache.outputs[0], target)
        observations = []

        def pre(scene):
            if scene == self.scene and capture._formal and not capture._busy:
                observations.append((storage.render_output_size(scene), self.cache.playback_nodes()[0].image))

        bpy.app.handlers.render_pre.append(pre)
        x, y = self.pointer()
        self.window.event_simulate(type="F12", value="PRESS", x=x, y=y)
        self.window.event_simulate(type="F12", value="RELEASE", x=x, y=y)
        deadline = monotonic() + 15

        def poll():
            if not observations or capture.render_paused() or bpy.app.is_job_running("RENDER"):
                assert monotonic() < deadline, observations
                return .15
            bpy.app.handlers.render_pre.remove(pre)
            assert observations == [((144, 81), None)], observations
            filename, = target.glob("*.exr")
            with storage.internal():
                assert image_pixels(filename).shape == (81, 144, 4)
                bpy.context.view_layer.update()
            assert not self.reference.use and self.scene.render.resolution_percentage == 75
            assert storage.records(self.cache, self.scene) == self.history
            print("FOLLOW_VIEWPORT_FORMAL_F12_KEEPS_PROJECT_DOMAIN", flush=True)
            self.save_without_roi()
            return None

        later(.20, poll)

    def save_without_roi(self):
        current = self.record()
        assert current is not None
        image, = current.images.values()
        transient_name = image.name
        with storage.internal():
            copied = self.tree.copy()
            copied.use_fake_user = True
            copied_cache = copied.nodes[self.cache.name]
            assert copied_cache.playback_nodes()[0].image != image
            bpy.context.view_layer.update()
        filename = OUT / "ordinary-cache.blend"
        assert bpy.ops.wm.save_as_mainfile(filepath=str(filename)) == {"FINISHED"}
        assert self.record() == current and self.cache.playback_nodes()[0].image == image
        tree_name, node_name = self.tree.name, self.cache.name
        copied_name = copied.name
        assert bpy.ops.wm.open_mainfile(filepath=str(filename), use_scripts=False) == {"FINISHED"}
        reopened = bpy.data.node_groups[tree_name].nodes[node_name]
        assert reopened.node_tree and reopened.inputs and reopened.outputs
        assert bpy.data.node_groups[copied_name].nodes[node_name].node_tree
        assert reopened.follow_viewport
        assert not storage._viewport_records
        assert bpy.data.images.get(transient_name) is None
        assert storage.records(reopened, bpy.context.scene)
        print("FOLLOW_VIEWPORT_WHEEL_PAN_STILL_F12_AND_SAVE_ISOLATION_OK", flush=True)
        stop()


def run():
    ViewportProof().begin_roi()


later(.45, run)
bpy.app.timers.register(stop, first_interval=58.0)
