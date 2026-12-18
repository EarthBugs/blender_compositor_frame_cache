# SPDX-License-Identifier: GPL-3.0-or-later

"""Run interactive Manual capture in a separate Blender process."""

from dataclasses import dataclass
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

import bpy
from bpy.app.handlers import persistent

from . import capture_process, storage
from .ui import log, redraw


_job = None
_retired = []


@dataclass
class Job:
    cache: object
    scene: object
    window: object
    frame: int
    subframe: float
    signatures: tuple
    temp: TemporaryDirectory
    process: subprocess.Popen

    @property
    def folder(self):
        return Path(self.temp.name)


def working(cache=None):
    return _job is not None and (cache is None or _job.cache == cache)


def _signatures(cache, scene, frame, subframe):
    from . import bake, capture

    graph = capture._graph_for(cache, scene)
    request = capture.Request(cache, graph, frame, subframe)
    return capture._resolution_signature(request), bake._signature(cache, graph), graph.sampling_settings(cache)


def start(cache, context):
    from . import capture, live_refresh, sync_cache_channels

    global _job
    if working():
        raise RuntimeError("A manual cache refresh is already running")
    if capture.render_paused() or capture._busy:
        raise RuntimeError("Wait for the current render to finish")
    live_refresh.cancel(requeue=True)
    scene = context.scene
    sync_cache_channels(cache)
    frame, subframe = scene.frame_current, scene.frame_subframe
    signatures = _signatures(cache, scene, frame, subframe)
    temp = TemporaryDirectory(prefix="blender-cache-manual-", ignore_cleanup_errors=True)
    folder = Path(temp.name)
    try:
        options = {
            "scene": scene.name, **capture_process.node_address(cache, scene),
            "frame": frame, "subframe": subframe,
        }
        process = capture_process.start(folder, options)
    except BaseException:
        temp.cleanup()
        raise
    _job = Job(cache, scene, context.window, frame, subframe, signatures, temp, process)
    capture.forget_cache_error(cache)
    log("manual_refresh_started", node=cache.name, scene=scene.name, frame=frame, worker=process.pid)
    redraw()


def _commit(job, result):
    from .capture import _update_view_layer

    if _signatures(job.cache, job.scene, job.frame, job.subframe) != job.signatures:
        raise ValueError("Cache connections or resolution changed during the refresh")
    names = result["images"]
    with storage.internal():
        imported = capture_process.import_images(job.folder, result["files"], names.values())
        images = {key: imported[name] for key, name in names.items()}
        try:
            resolution, bake, _percent = job.signatures
            storage.store(job.cache, job.scene, job.frame, images, full_resolution=result["full_resolution"],
                          resolution_signature=resolution, bake_signature=bake, subframe=job.subframe)
            _update_view_layer()
        except BaseException:
            storage._owned_remove(images.values())
            raise
    manager = bpy.context.window_manager
    if manager and job.window in tuple(manager.windows):
        try:
            with bpy.context.temp_override(window=job.window):
                if bpy.ops.ed.undo_push.poll():
                    bpy.ops.ed.undo_push(message="Refresh Cache")
        except RuntimeError as error:
            log("manual_refresh_undo_failed", error=str(error))


def poll():
    from . import capture

    global _job
    for job in _retired[:]:
        if job.process.poll() is not None:
            job.temp.cleanup()
            _retired.remove(job)
    job = _job
    if job is None:
        return
    try:
        current = job.cache.as_pointer() and job.scene.as_pointer() and job.cache.mode == "MANUAL"
    except ReferenceError:
        current = False
    if not current:
        cancel()
        return
    code = job.process.poll()
    if code is None:
        return
    _job = None
    try:
        result = capture_process.response(job.folder, code)
        _commit(job, result)
        log("manual_refresh_done", node=job.cache.name, scene=job.scene.name, frame=job.frame)
    except (OSError, RuntimeError, ValueError, ReferenceError) as error:
        capture._errors[job.cache.as_pointer()] = str(error)
        log("manual_refresh_failed", node=job.cache.name, error=str(error), code=code)
    finally:
        job.temp.cleanup()
        redraw()


def cancel(cache=None):
    global _job
    if working(cache):
        job, _job = _job, None
        if job.process.poll() is None:
            try:
                job.process.kill()
            except ProcessLookupError:
                pass
        _retired.append(job)
        redraw()


@persistent
def _cancel_all(_unused=None):
    cancel()


_HANDLERS = (bpy.app.handlers.load_pre, bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre)


def register():
    if not bpy.app.background:
        for handlers in _HANDLERS:
            handlers.append(_cancel_all)


def unregister():
    if not bpy.app.background:
        for handlers in _HANDLERS:
            handlers.remove(_cancel_all)
    cancel()
    for job in _retired:
        try:
            job.process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            log("manual_refresh_shutdown_pending", worker=job.process.pid)
        else:
            job.temp.cleanup()
    _retired.clear()
