# SPDX-License-Identifier: GPL-3.0-or-later

"""Capture a single node throughout the scene's animation range."""

from hashlib import sha256
from itertools import chain
import json
from pathlib import Path
from tempfile import TemporaryDirectory

import bpy
from bpy.app.handlers import persistent

from . import storage


_active = None


def _release_worker(process, temp, *, completed):
    """Do not block the editor waiting for the graphics driver to shut down."""
    if process is None or process.poll() is not None:
        temp.cleanup()
        return
    if not completed:
        try:
            process.kill()
        except ProcessLookupError:
            pass

    def reap():
        if process.poll() is None:
            return 0.1
        temp.cleanup()
        return None

    bpy.app.timers.register(reap, first_interval=0.1, persistent=True)


def _signature(cache, graph):
    from . import capture

    def id_key(data):
        return (data.name_full, data.library.filepath if data.library else "")

    def port_key(port):
        socket = port.socket
        return tuple(node.name for node in port.path), port.node.name, socket.identifier, socket.is_output

    path = graph.path(cache)
    pending = [capture.Port(path, socket) for socket in cache.inputs if capture._inputs(socket)]
    seen = set()
    bindings = []
    while pending:
        port = pending.pop()
        if port in seen:
            continue
        seen.add(port)
        node = port.node
        predecessors = graph.predecessors(port)
        source = ()
        if node.bl_idname == "CompositorNodeRLayers" and not node.mute:
            scene, layer = capture._source(graph, node)
            source = id_key(scene), layer.name, graph.cache_percent(cache, scene)
        elif node.bl_idname == "CompositorNodeImage" and node.image:
            source = id_key(node.image)
        elif node != cache and node.bl_idname == storage.PASS_CACHE:
            source = (node.mode,)
            if port.socket.is_output and not node.mute and node.mode == "MANUAL":
                predecessors = ()
        bindings.append((port_key(port), node.bl_idname, tuple(map(port_key, predecessors)), source))
        pending.extend(predecessors)
    payload = json.dumps((id_key(graph.root), sorted(bindings)), ensure_ascii=True, separators=(",", ":"))
    return sha256(payload.encode("ascii")).hexdigest()


class BakeError(RuntimeError):
    """A frame failed; earlier successful writes remain available."""

    def __init__(self, frame, completed, cause):
        super().__init__(str(cause))
        self.frame = frame
        self.completed = completed


class BakeJob:
    def __init__(self, cache, scene, frames, channels, signatures, skipped):
        self.cache = cache
        self.scene = scene
        self.frames = frames
        self.skipped = skipped
        retained = set(skipped)
        self.pending_frames = tuple(frame for frame in frames if frame not in retained)
        self._channels = channels
        self._signatures = signatures
        self._original = scene.frame_current, scene.frame_subframe
        self._position = 0
        self._closed = False
        self._protected = set()
        if self.pending_frames:
            self._protected.update((cache, scene, frame) for frame in skipped)
            self._protected.update(storage._capture_dependencies_for_frames(cache, scene, skipped))
        self._records_changed = False
        self._process = None
        self._temp = None
        self._mode = cache.mode
        self.invalidated = False

    def start_background(self):
        """One isolated Blender snapshot for the whole range, including unsaved edits."""
        from . import capture_process

        if not self.pending_frames:
            return
        self._temp = TemporaryDirectory(prefix="blender-cache-range-", ignore_cleanup_errors=True)
        self._folder = Path(self._temp.name)
        self._protected.update(storage._capture_dependencies_for_frames(
            self.cache, self.scene, self.pending_frames))
        self._process = capture_process.start(self._folder, {
            "scene": self.scene.name, **capture_process.node_address(self.cache, self.scene),
            "frames": self.pending_frames,
        })

    def _receive(self, frame):
        from . import capture, capture_process

        if self.invalidated or self.cache.mode != self._mode:
            raise ValueError("The project has changed. Click “Cache Project Frame Range” again.")
        ready = self._folder / "ready.json"
        if not ready.exists():
            code = self._process.poll()
            if code is None:
                return True
            capture_process.response(self._folder, code)
            raise RuntimeError("The background cache process ended without a result")
        graph = capture._graph_for(self.cache, self.scene)
        request = capture.Request(self.cache, graph, frame)
        if (_signature(self.cache, graph), capture._resolution_signature(request)) != self._signatures:
            raise ValueError("Cache connections or resolution changed during the refresh")
        result = json.loads(ready.read_text(encoding="utf-8"))
        names = result["images"]
        if result["frame"] != frame or set(names) != self._channels:
            raise ValueError("The background process did not return all cache images")
        self._protected.add((self.cache, self.scene, frame))
        with storage.internal():
            imported = capture_process.import_images(self._folder, result["files"], names.values())
            try:
                storage.store(self.cache, self.scene, frame, {k: imported[v] for k, v in names.items()},
                              full_resolution=result["full_resolution"], protected=self._protected,
                              bake_signature=self._signatures[0], resolution_signature=self._signatures[1])
            except BaseException:
                storage._owned_remove(imported.values())
                raise
            capture._update_view_layer()
        ready.unlink()
        self._position += 1
        if self.next_frame is None:
            self._check_completed()
            self.close()
            return False
        return True

    @property
    def completed(self):
        return self.pending_frames[:self._position]

    @property
    def next_frame(self):
        return None if self._closed or self._position == len(self.pending_frames) else self.pending_frames[self._position]

    def _check_completed(self):
        kept = storage._bake_reusable_frames(
            self.cache, self.scene, chain(self.skipped, self.completed),
            channels=self._channels, signatures=self._signatures,
        )
        if sum(1 for _ in kept) != len(self.skipped) + self._position:
            raise RuntimeError("A completed animation cache frame is no longer valid")
        self._records_changed = False

    def step(self):
        """Capture one ordinary full-frame record. Return whether work remains."""
        from . import capture

        frame = self.next_frame
        if frame is None:
            self.close()
            return False
        if capture._busy:
            raise RuntimeError("Wait for the current render to finish")
        try:
            if capture.render_paused(include_bake=False):
                raise RuntimeError("Wait for the current render to finish")
            if self._records_changed:
                self._check_completed()
            if self._process is not None:
                return self._receive(frame)
            self._protected.add((self.cache, self.scene, frame))
            with storage.internal():
                try:
                    with capture._at_frame(self.scene, frame, 0.0):
                        graph = capture._graph_for(self.cache, self.scene)
                        request = capture.Request(self.cache, graph, frame)
                        self._protected.update(storage._capture_dependencies(self.cache, self.scene, frame))
                        capture._capture_and_store((request,), bake_job=self)
                    self._position += 1
                finally:
                    storage.apply_scene(self.scene)
                    capture._update_view_layer()
            if self._position == len(self.pending_frames):
                self._check_completed()
                self.close()
                return False
            return True
        except (RuntimeError, ValueError, ReferenceError, OSError) as cause:
            self.close()
            raise BakeError(frame, self.completed, cause) from cause
        except BaseException:
            self.close()
            raise

    def cancel(self):
        """Stop before the next frame, keeping all successful capture records."""
        self.close()

    def close(self):
        """Release the capture lock and restore the starting frame/subframe."""
        global _active
        if self._closed:
            return
        self._closed = True
        from . import capture

        try:
            if self._temp is not None:
                _release_worker(self._process, self._temp, completed=self._position == len(self.pending_frames))
                # Interactive mode never moves the editor timeline.
                return
            # Each step has already restored its own frame. Do not change a
            # scene currently owned by a separately started native render.
            if capture.render_paused(include_bake=False):
                return
            with storage.internal():
                if (self.scene.frame_current, self.scene.frame_subframe) != self._original:
                    self.scene.frame_set(self._original[0], subframe=self._original[1])
                storage.apply_scene(self.scene)
                capture._update_view_layer()
        except ReferenceError:
            # Blender can remove the scene while undoing or loading another file.
            pass
        finally:
            if _active is self:
                _active = None
            capture.redraw()


def active_bake():
    """Return the active animation cache capture, if any."""
    return _active


def _records_changed(cache, scene=None):
    job = active_bake()
    if job and job.cache == cache and (scene is None or scene == job.scene):
        job._records_changed = True


def begin_bake(cache, *, scene=None):
    """Reserve the current scene animation range for an incremental cache bake."""
    from . import _check_multi_cache, capture, live_refresh, manual_refresh

    global _active
    if _active is not None:
        raise RuntimeError("Wait for the current caching job to finish")
    if manual_refresh.working():
        raise RuntimeError("A manual cache refresh is already running")
    if capture._busy or capture.render_paused():
        raise RuntimeError("Wait for the current render to finish")
    _check_multi_cache(cache)
    owner = scene or bpy.context.scene
    if owner is None or not owner.is_editable:
        raise ValueError("Capture requires an editable render scene")
    frames = range(owner.frame_start, owner.frame_end + 1, owner.frame_step)
    if not frames:
        raise ValueError("The animation frame range is empty")
    graph = capture._graph_for(cache, owner)
    channels = {socket.identifier for socket in cache.inputs if capture._inputs(socket)}
    if not channels:
        raise ValueError("Connect at least one supported upstream compositor output")
    signatures = _signature(cache, graph), capture._resolution_signature(capture.Request(cache, graph, frames.start))
    skipped = tuple(storage._bake_reusable_frames(cache, owner, frames, channels=channels, signatures=signatures))
    live_refresh.cancel(requeue=True)
    _active = BakeJob(cache, owner, frames, channels, signatures, skipped)
    capture.redraw()
    return _active


def bake_animation(cache, *, scene=None, should_cancel=None):
    """Fill missing or stale frames synchronously, returning the frames written.

    should_cancel is an optional zero-argument callback checked between frames.
    Execution failures raise BakeError with the failed frame and prior results.
    """
    job = begin_bake(cache, scene=scene)
    try:
        while job.next_frame is not None:
            if should_cancel is not None and should_cancel():
                job.cancel()
                break
            job.step()
        return job.completed
    finally:
        job.close()


@persistent
def _stop_bake(_unused=None):
    if _active is not None:
        _active.cancel()


_HANDLERS = (bpy.app.handlers.load_pre, bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre)


def register():
    for handlers in _HANDLERS:
        handlers.append(_stop_bake)


def unregister():
    _stop_bake()
    for handlers in _HANDLERS:
        handlers.remove(_stop_bake)
