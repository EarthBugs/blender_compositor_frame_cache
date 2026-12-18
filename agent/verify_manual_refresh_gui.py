# SPDX-License-Identifier: GPL-3.0-or-later

"""Check interactive Manual refresh against the tutorial's TV Screen UV pass."""

import os
from pathlib import Path
from shutil import copy2
import sys
from time import monotonic

import bpy
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_camera_cache_zoom_gui import OUT, later, stop
from verify_cache import pixels
from extension import capture, manual_refresh, storage


class Proof:
    @staticmethod
    def open():
        path = OUT / "tutorial.blend"
        copy2(Path(os.environ["CACHE_TUTORIAL_BLEND"]), path)
        assert bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False) == {"FINISHED"}
        later(0.12, lambda: Proof().refresh())

    def __init__(self):
        self.owner = bpy.data.scenes["主要"]
        self.window = bpy.context.window_manager.windows[0]
        self.window.scene = self.owner
        view = next(area for area in self.window.screen.areas if area.type == "VIEW_3D")
        view.spaces.active.shading.type = "SOLID"
        self.editor = next(area for area in self.window.screen.areas if area.type == "PROPERTIES")
        self.editor.type = "NODE_EDITOR"
        self.editor.ui_type = "CompositorNodeTree"
        self.region = next(region for region in self.editor.regions if region.type == "WINDOW")
        graph = capture.Graph(self.owner)
        self.cache, = [node for node in graph.occurrences if node.mode == "MANUAL"
                       and any(socket.name == "TV Screen UV" for socket in node.inputs)]
        self.editor.spaces.active.path.start(self.owner.compositing_node_group)
        if self.cache.id_data != self.owner.compositing_node_group:
            instance = next(node for node in self.owner.compositing_node_group.nodes
                            if node.type == "GROUP" and node.node_tree == self.cache.id_data)
            self.editor.spaces.active.path.append(self.cache.id_data, node=instance)
        if self.owner.render.engine == "CYCLES" and self.owner.cycles.device == "GPU":
            prefs = bpy.context.preferences.addons["cycles"].preferences
            prefs.compute_device_type = "CUDA"
            prefs.refresh_devices()
            for device in prefs.devices:
                device.use = device.type == "CUDA"
        if not os.environ.get("CACHE_MANUAL_TEST_FULL"):
            self.cache.resolution_percent = 25
        self.frame = self.owner.frame_current
        self.previous = storage._saved_frame(self.cache, self.owner, self.frame)
        if not self.previous:
            capture.refresh(self.cache, scene=self.owner)
            self.previous = storage._saved_frame(self.cache, self.owner, self.frame)
        self.beats = 0
        self.deadline = monotonic() + 60

    def click(self):
        with bpy.context.temp_override(window=self.window, area=self.editor, region=self.region):
            assert bpy.context.space_data.edit_tree == self.cache.id_data
            assert bpy.ops.node.refresh_volume_cache(node_name=self.cache.name) == {"FINISHED"}

    def refresh(self):
        self.click()
        self.job = manual_refresh._job
        assert self.job is not None and self.job.process.pid != os.getpid()
        later(0.05, self.poll)

    def poll(self):
        assert monotonic() < self.deadline
        assert not capture.capture_error(self.cache), capture.capture_error(self.cache)
        record = storage._saved_frame(self.cache, self.owner, self.frame)
        if manual_refresh.working(self.cache):
            assert record.images == self.previous.images
            assert not bpy.app.is_job_running("RENDER")
            self.beats += 1
            if self.beats == 1:
                self.owner.frame_set(self.frame + 1)
            return 0.05
        assert self.beats >= 2 and record.images != self.previous.images
        assert self.owner.frame_current == self.frame + 1
        self.owner.frame_set(self.frame)
        image, = record.images.values()
        assert image.packed_file and image.packed_file.size > 0
        assert np.isfinite(pixels(image)).all() and np.max(pixels(image)[:, :, :2]) > 0.1
        assert self.cache.playback_nodes()[0].image == image
        print("MANUAL_TV_UV_WORKER_OLD_IMAGE_AND_UI_HEARTBEAT_OK", self.beats, tuple(image.size), flush=True)
        self.click()
        cancelled = manual_refresh._job
        self.cache.mode = "BYPASS"
        assert not manual_refresh.working()
        self.cache.mode = "MANUAL"

        def finish():
            assert monotonic() < self.deadline
            if cancelled.process.poll() is None:
                return 0.05
            assert storage._saved_frame(self.cache, self.owner, self.frame).images == record.images
            print("MANUAL_REFRESH_CANCEL_ON_MODE_CHANGE_OK", flush=True)
            return stop()

        later(0.05, finish)


later(0.5, Proof.open)
