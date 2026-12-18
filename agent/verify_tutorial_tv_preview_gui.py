# SPDX-License-Identifier: GPL-3.0-or-later

"""Check playback during a real source-scene edit in an isolated tutorial copy."""

import os
from pathlib import Path
from shutil import copy2
import sys
from time import monotonic
from types import SimpleNamespace

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import OUT, later, stop
from verify_cache import pixels
from extension import capture, live_refresh, resident, storage


class Proof:
    @staticmethod
    def open():
        original = Path(os.environ["CACHE_TUTORIAL_BLEND"])
        copy = OUT / "tutorial.blend"
        copy2(original, copy)
        assert bpy.ops.wm.open_mainfile(filepath=str(copy), load_ui=False, use_scripts=False) == {"FINISHED"}
        later(0.12, lambda: Proof().check_offline())

    def __init__(self):
        self.deadline = monotonic() + 70
        self.replaced = []
        self.completed = False
        self.previous = None
        self.scene = bpy.data.scenes["主要"]
        self.source = bpy.data.scenes["电视画面"]
        self.window = bpy.context.window_manager.windows[0]
        self.window.scene = self.scene
        view = next(area for area in self.window.screen.areas if area.type == "VIEW_3D")
        view.spaces.active.shading.type = "MATERIAL"
        graph = capture.Graph(self.scene)
        self.cache, = [node for node in graph.occurrences if node.mode == "LIVE"
                       and (self.source, self.source.view_layers[0]) in capture.resolution_sources(
                           node, self.scene, graph=graph)]
        self.frame = self.scene.frame_current
        uv, = (node for node in self.cache.id_data.nodes if node.bl_idname == "CompositorNodeMapUV")
        assert uv.inputs["Image"].links[0].from_node == self.cache, "TV signal must use the cache output"

    def check_offline(self):
        assert not resident.active(self.cache)
        assert self.cache.on_mouse_up and not self.cache.use_resident_renderer
        live_refresh.cancel()
        windows = set(bpy.context.window_manager.windows)
        with bpy.context.temp_override(window=self.window):
            assert bpy.ops.wm.window_new_main("EXEC_DEFAULT") == {"FINISHED"}
        self.editor, = set(bpy.context.window_manager.windows) - windows
        self.editor.scene = self.source
        area = next(area for area in self.editor.screen.areas if area.type == "VIEW_3D")
        area.spaces.active.shading.type = "SOLID"
        view = area.spaces.active.region_3d
        view.view_perspective = "ORTHO"
        view.view_location = self.source.camera.location
        region = next(region for region in area.regions if region.type == "WINDOW")
        self.point = region.x + region.width // 2, region.y + region.height // 2
        for obj in self.editor.view_layer.objects:
            obj.select_set(obj == self.source.camera, view_layer=self.editor.view_layer)
        self.editor.view_layer.objects.active = self.source.camera
        self.camera_start = self.source.camera.location.copy()
        with storage.internal():
            self.source.cycles.device = "CPU"
            self.source.cycles.samples = 4
            self.source.cycles.preview_samples = 16
            self.source.cycles.use_denoising = False
            self.source.cycles.use_preview_denoising = False
            self.cache.resolution_percent = 8
            capture._update_view_layer()
        capture.refresh(self.cache, scene=self.scene)
        self.offline_old = self.image()
        assert self.offline_old and self.offline_old.packed_file
        self.offline_workers = []
        self.original_start = live_refresh.start

        def record_start(requests):
            result = self.original_start(requests)
            if result and any(req.cache == self.cache for req in requests):
                self.offline_workers.append(live_refresh._job.process.pid)
            return result

        live_refresh.start = record_start
        later(0.45, self.begin_move)

    def event(self, key, value="NOTHING", offset=0):
        x, y = self.point
        self.editor.event_simulate(type=key, value=value, x=x + offset, y=y)

    def begin_move(self):
        self.event("MOUSEMOVE")
        self.event("G", "PRESS")
        self.event("G", "RELEASE")
        later(0.18, lambda: self.event("MOUSEMOVE", offset=30))
        later(0.55, self.moving)

    def moving(self):
        assert self.source.camera.location != self.camera_start
        assert capture.interaction.transforming((self.editor,))
        assert not self.offline_workers, "An offline worker started before G was confirmed"
        assert self.image() == self.offline_old, "An unconfirmed edit changed playback"
        self.event("MOUSEMOVE", offset=71)
        later(0.50, self.confirm_move)

    def confirm_move(self):
        assert not self.offline_workers and self.image() == self.offline_old
        self.event("LEFTMOUSE", "PRESS", 71)
        self.event("LEFTMOUSE", "RELEASE", 71)
        self.beats = 0
        later(0.04, self.finish_move)

    def finish_move(self):
        assert monotonic() < self.deadline, capture.capture_error(self.cache)
        assert not capture.interaction.transforming((self.editor,))
        if not storage.has_valid_frame(self.cache, self.scene, self.frame):
            assert self.image() == self.offline_old
            assert not bpy.app.is_job_running("RENDER")
            if self.offline_workers:
                with bpy.context.temp_override(window=self.editor):
                    self.editor.screen.areas[0].tag_redraw()
                with bpy.context.temp_override(window=self.window):
                    self.window.screen.areas[0].tag_redraw()
                self.beats += 1
            return 0.04
        assert len(self.offline_workers) == 1 and self.offline_workers[0] != os.getpid(), self.offline_workers
        assert self.beats >= 3 and len(bpy.context.window_manager.windows) == 2, self.beats
        assert self.image() and self.image() != self.offline_old and self.image().packed_file
        live_refresh.start = self.original_start
        print("TUTORIAL_TV_TWO_WINDOWS_G_RELEASE_AND_OFFLINE_WORKER_OK", self.beats, self.offline_workers, flush=True)
        with bpy.context.temp_override(window=self.editor):
            assert bpy.ops.wm.window_close() == {"FINISHED"}
        later(0.06, self.confirm_resident)

    def confirm_resident(self):
        group, estimate, _, issue = resident._group_budget(self.cache, self.scene, force=True)
        dialog = SimpleNamespace(_cache=lambda _context: self.cache, estimate=estimate, issue=issue, group=group)
        assert resident.NODE_OT_toggle_resident_preview.execute(dialog, bpy.context) == {"FINISHED"}
        self.original_publish = resident._publish
        resident._publish = self.watch_publish
        later(0.06, self.begin_edit)

    def image(self):
        return self.cache.playback_nodes()[0].image

    def watch_publish(self, worker, *, complete=True):
        watch = self.previous is not None and worker.job.cache == self.cache
        if watch and not self.replaced:
            assert self.image() == self.previous, "TV signal disappeared before first new sample"
        self.original_publish(worker, complete=complete)
        if watch:
            image = self.image()
            assert image is not None and image != self.previous
            if complete:
                assert len(self.replaced) >= 2, "A low-sample stage was skipped before completion"
                assert image == self.replaced[-1][0]
                assert np.max(np.abs(self.replaced[0][1] - pixels(image))) > 0.0001
                self.completed = True
            else:
                assert self.frame not in storage.frames(self.cache, self.scene, valid_only=True)
                self.replaced.append((image, pixels(image).copy()))

    def begin_edit(self):
        assert monotonic() < self.deadline, resident.status(self.cache)
        record = storage.resident_record(self.cache, self.scene)
        if not record:
            return 0.06
        self.previous = self.image()
        assert self.previous in record.images.values()
        self.source.camera.data.shift_x += 0.14
        self.source.view_layers[0].update()
        later(0.06, self.finish)
        return None

    def finish(self):
        assert monotonic() < self.deadline, (resident.status(self.cache), len(self.replaced))
        if not self.completed:
            if not self.replaced:
                assert self.image() == self.previous
            return 0.06
        assert self.frame in storage.frames(self.cache, self.scene, valid_only=True)
        self.scene.frame_set(self.frame + 1)
        assert self.image() is None, "A different timeline frame inherited the previous TV image"
        self.scene.frame_set(self.frame)
        old = self.image()
        assert old and not old.packed_file
        resident._publish = self.original_publish
        self.cache.use_resident_renderer = False
        assert self.image() == old
        assert not storage.has_valid_frame(self.cache, self.scene, self.frame)
        self.source.camera.data.shift_x -= 0.03
        self.source.view_layers[0].update()

        def finish_offline_handoff():
            assert monotonic() < self.deadline, capture.capture_error(self.cache)
            if not storage.has_valid_frame(self.cache, self.scene, self.frame):
                assert self.image() == old
                return 0.06
            assert self.image() != old and self.image().packed_file
            assert storage.viewport_record(self.cache, self.scene, include_stale=True) is None
            print("TUTORIAL_TV_DISABLE_RESIDENT_KEEPS_IMAGE_UNTIL_OFFLINE_OK", flush=True)
            return stop()

        print("TUTORIAL_TV_PACKED_HOLD_SOURCE_EDIT_PROGRESS_AND_FINAL_OK", len(self.replaced), flush=True)
        later(0.06, finish_offline_handoff)
        return None


later(0.5, Proof.open)
