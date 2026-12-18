# SPDX-License-Identifier: GPL-3.0-or-later

"""Prove rendered viewport bounds, group confirmation and progressive frame reuse."""

import os
from pathlib import Path
import sys
from time import monotonic

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import OUT, gradient_scene, later, stop
from verify_cache import addon, direct_source, new_tree, pixels
from extension import cache_settings, capture, interaction, resident, storage, viewport_follow


ENGINE = os.environ.get("CACHE_RESIDENT_ENGINE", "BLENDER_EEVEE")


class Proof:
    def __init__(self):
        self.window = bpy.context.window
        self.scene = scene = bpy.context.scene
        gradient_scene(scene)
        scene.render.engine = ENGINE
        scene.render.film_transparent = True
        scene.eevee.taa_samples = 48
        scene.cycles.preview_samples = 48
        scene.cycles.samples = 1
        scene.cycles.device = "CPU"
        scene.cycles.use_preview_denoising = False
        scene.cycles.use_preview_adaptive_sampling = False
        scene.render.use_sequencer = False
        scene.camera.data.show_passepartout = True
        scene.camera.data.passepartout_alpha = 0.5
        self._overscan_marker()
        self.view = next(area for area in self.window.screen.areas if area.type == "VIEW_3D")
        self.space = self.view.spaces.active
        self.space.overlay.show_overlays = False
        self.space.shading.use_compositor = "ALWAYS"
        self.space.shading.type = "RENDERED"
        control = self.space.region_3d
        control.view_perspective = "CAMERA"
        control.view_camera_zoom = 5
        control.view_camera_offset = (0.035, -0.04)
        self.editor = next(area for area in self.window.screen.areas if area.type == "PROPERTIES")
        self.editor.type = "NODE_EDITOR"
        self.editor.ui_type = "CompositorNodeTree"
        self.editor.spaces.active.show_region_ui = False
        self.region = next(item for item in self.editor.regions if item.type == "WINDOW")
        tree = scene.compositing_node_group = new_tree("Follow viewport integration")
        layer = scene.view_layers[0]
        other = scene.view_layers.new("Independent")
        self.first = self._node(tree, layer, "First cache", (0, 190))
        self.peer = self._node(tree, layer, "Second cache", (250, 190))
        self.independent = self._node(tree, other, "Independent cache", (500, 190))
        tree.links.new(self.first.outputs[0], tree.nodes["Group Output"].inputs[0])
        self.first.resolution_percent = 25
        self.first.on_mouse_up = False
        self.first.follow_viewport = True
        self.first.mode = self.peer.mode = "LIVE"
        assert cache_settings.members(self.first, scene) == {self.first, self.peer}
        assert self.peer.resolution_percent == 25 and self.peer.follow_viewport and not self.peer.on_mouse_up
        assert (self.independent.resolution_percent, self.independent.follow_viewport) == (100, False)
        self.first.width = self.peer.width = 240
        self.partials = {}
        self.original_publish = resident._publish
        resident._publish = self._watch_progress
        self.deadline = monotonic() + 55

    def _overscan_marker(self):
        mesh = bpy.data.meshes.new("Frame-exterior red marker")
        mesh.from_pydata([(2.36, -.3, 0), (2.85, -.3, 0), (2.85, .3, 0), (2.36, .3, 0)], [], [(0, 1, 2, 3)])
        marker = bpy.data.objects.new(mesh.name, mesh)
        self.scene.collection.objects.link(marker)
        material = bpy.data.materials.new(mesh.name)
        mesh.materials.append(material)
        nodes = material.node_tree.nodes
        emission = nodes.new("ShaderNodeEmission")
        emission.inputs[0].default_value = (3.0, 0.01, 0.01, 1.0)
        material.node_tree.links.new(emission.outputs[0], next(node for node in nodes if node.type == "OUTPUT_MATERIAL").inputs[0])

    def _node(self, tree, layer, name, location):
        source = direct_source(tree, self.scene, layer.name)
        source.location = (location[0], location[1] + 220)
        node = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        node.name, node.location = name, location
        tree.links.new(source.outputs["Image"], node.inputs[0])
        return node

    def _toggle_checkbox(self):
        with bpy.context.temp_override(window=self.window, area=self.editor, region=self.region):
            self.first.resident_preview_checkbox = not self.first.resident_preview_checkbox

    def _press(self, key):
        x, y = self.editor.x + self.editor.width // 2, self.editor.y + self.editor.height // 2
        self.window.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
        for value in ("PRESS", "RELEASE"):
            self.window.event_simulate(type=key, value=value, x=x, y=y)

    def _watch_progress(self, worker, *, complete=True):
        job = worker.job
        self.original_publish(worker, complete=complete)
        if job.cache != self.first or complete:
            return
        record = storage.resident_record(self.first, self.scene, job.frame, job.subframe, complete=False)
        assert record and not record.complete
        assert job.frame not in storage.frames(self.first, self.scene)
        image, = record.images.values()
        assert self.first.playback_nodes()[0].image == image
        self.partials[job.frame] = (image, pixels(image).copy(), monotonic())

    def _wait(self, label, condition, after):
        def poll():
            if condition():
                after()
                return None
            assert monotonic() < self.deadline, (label, resident.status(self.first), resident._worker and resident._worker.job)
            return .06
        later(.06, poll)

    def open(self):
        original = interaction.mouse_held
        interaction.mouse_held = lambda: True
        self._toggle_checkbox()
        assert resident._confirmation_timer is not None

        def release():
            assert resident._confirmation_timer is not None
            assert not resident.active(self.first) and resident._worker is None
            interaction.mouse_held = original
            later(.12, cancel)

        def cancel():
            assert resident._confirmation_timer is None
            self._press("ESC")
            print("RESIDENT_NATIVE_CHECKBOX_DEFERRED_UNTIL_RELEASE", flush=True)
            later(.18, self._low_memory)

        later(.18, release)

    def _low_memory(self):
        assert not any(node.use_resident_renderer for node in (self.first, self.peer))
        self.original_check = resident._check_memory
        resident._check_memory = lambda *_args, **_kwargs: (1, resident._MEMORY_NOTICE)
        self._toggle_checkbox()
        later(.12, lambda: self._press("RET"))
        later(.30, self._confirm)

    def _confirm(self):
        resident._check_memory = self.original_check
        assert not self.first.use_resident_renderer and not self.peer.use_resident_renderer
        assert resident._worker is None
        self._toggle_checkbox()
        later(.12, lambda: self._press("RET"))
        self._wait("complete overscan", self._both_ready, self._overscan)

    def _both_ready(self):
        return all(storage.resident_record(node, self.scene) for node in (self.first, self.peer))

    def _overscan(self):
        assert resident.active(self.first) and resident.active(self.peer) and not resident.active(self.independent)
        assert self.first.resident_preview_checkbox and self.peer.resident_preview_checkbox
        assert self.first.use_resident_renderer and self.peer.use_resident_renderer
        record = storage.resident_record(self.first, self.scene)
        image, = record.images.values()
        assert tuple(image.size) == tuple(round(item / 4) for item in self._view_size())
        values = pixels(image)
        assert self._red_count(values) > 20, "A plane outside the camera frame was not rendered"
        assert self.scene.frame_current in self.partials, "No viewport image was published until the job finished"
        partial, first_pixels, started = self.partials[self.scene.frame_current]
        assert partial == image and np.max(np.abs(values - first_pixels)) > 0.002
        print("PROGRESSIVE_VIEWPORT_SAMPLE_CHANGE", ENGINE, round(monotonic() - started, 3), flush=True)
        if ENGINE == "BLENDER_EEVEE":
            self._snapshot_controls()
        self.full_size = tuple(image.size)
        self.scene.frame_set(6)
        self._wait("second frame", self._both_ready, self._revisit)

    def _view_size(self):
        region = next(item for item in self.view.regions if item.type == "WINDOW")
        return region.width, region.height

    def _snapshot_controls(self):
        view_prefs = bpy.context.preferences.view
        view_prefs.language = "zh_HANS"
        view_prefs.use_translate_interface = True
        with bpy.context.temp_override(window=self.window, area=self.editor, region=self.region):
            tree = self.scene.compositing_node_group
            for node in tree.nodes:
                node.select = node == self.first
            tree.nodes.active = self.first
            bpy.ops.node.view_selected()
            bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
            assert bpy.ops.screen.screenshot(filepath=str(OUT / "live-node-controls-zh.png")) == {"FINISHED"}
        view_prefs.language = "en_US"

    @staticmethod
    def _red_count(values):
        return np.count_nonzero((values[..., 0] > 1.5) & (values[..., 1] < .1))

    def _revisit(self):
        first = storage.resident_record(self.first, self.scene, 1, 0.0)
        serial = resident._worker.serial
        self.scene.frame_set(1)
        assert self.first.playback_nodes()[0].image == next(iter(first.images.values()))
        assert storage.frames(self.first, self.scene) == (1, 6)
        assert resident._worker.serial == serial
        before = len(storage.viewport_images())
        limit = storage._limit
        storage._limit = lambda: 2 * self.full_size[0] * self.full_size[1] * 16
        try:
            storage.trim_to_limit()
            assert before == 4 and len(storage.viewport_images()) == 2
        finally:
            storage._limit = limit
        self.scene.camera.data.passepartout_alpha = 1.0
        self.space.region_3d.view_camera_offset = (.08, -.03)
        self._wait("opaque crop", lambda: self._both_ready() and self._is_new_view(), self._crop)

    def _is_new_view(self):
        record = storage.resident_record(self.first, self.scene)
        return tuple(next(iter(record.images.values())).size) != self.full_size

    def _crop(self):
        record = storage.resident_record(self.first, self.scene)
        image, = record.images.values()
        assert min(image.size) >= 4 and all(actual < full for actual, full in zip(image.size, self.full_size))
        assert self._red_count(pixels(image)) == 0, "A plane outside the opaque frame was rendered"
        print("RESIDENT_OPAQUE_PASSEPARTOUT_ACTUALLY_CROPPED", ENGINE, self.full_size, tuple(image.size), flush=True)
        self._toggle_checkbox()
        assert not any(node.use_resident_renderer for node in (self.first, self.peer))
        assert resident._worker is None
        self._wait("offline viewport after disabling", lambda: storage.viewport_record(self.first, self.scene), self._offline)

    def _offline(self):
        record = storage.viewport_record(self.first, self.scene)
        assert not record.resident
        image, = record.images.values()
        assert self._red_count(pixels(image)) == 0
        assert tuple(image.size) != self.full_size and not self.first.use_resident_renderer
        self.space.region_3d.view_perspective = "ORTHO"
        self._wait("free viewport",
                   lambda: (record := storage.viewport_record(self.first, self.scene)) and record.camera is None,
                   self._free_view)

    def _free_view(self):
        record = storage.viewport_record(self.first, self.scene)
        assert tuple(next(iter(record.images.values())).size) == self.full_size
        self.first.mode = "MANUAL"
        assert storage.frames(self.first, self.scene) == () and not storage.viewport_record(self.first, self.scene)
        print("RESIDENT_VIEWPORT_GROUP_CONFIRM_BOTH_PATHS_REPLAY_AND_CLEANUP_OK", ENGINE, flush=True)
        stop()


later(.60, lambda: later(.80, Proof().open))
