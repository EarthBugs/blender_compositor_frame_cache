# SPDX-License-Identifier: GPL-3.0-or-later

"""Run ordinary interactive Live captures without rendering in the editor."""

from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from subprocess import TimeoutExpired
from tempfile import TemporaryDirectory

import bpy
from bpy.app.handlers import persistent
import numpy as np

from . import bake, capture, capture_process, resident, storage, viewport_domain, viewport_follow, viewport_status
from .ui import log, redraw


_job = None
_retired = []


@dataclass
class Job:
    requests: tuple
    signatures: tuple
    temp: TemporaryDirectory
    process: object
    release_only: bool
    invalidated: set = field(default_factory=set)

    @property
    def folder(self):
        return Path(self.temp.name)


def working():
    return _job is not None


def _resident_inputs(requests, folder):
    # Runtime resident images are deliberately absent from .blend snapshots.
    # Copy only those inputs actually used by this batch, at float precision.
    owner = requests[0].graph.scene
    if not any(owner == scene and record.resident and record.complete
               for (_, scene, _, _), record in storage._viewport_records.items()):
        return []
    staging, files = {}, {}
    for plan in capture._capture_plans(requests, continue_on_error=True):
        req = plan.request
        for port, image in plan.leaves.items():
            producer = port.node
            if (not isinstance(image, bpy.types.Image) or producer.bl_idname != storage.PASS_CACHE
                    or not producer.use_resident_renderer):
                continue
            record = storage.resident_record(producer, req.graph.scene, req.frame, req.subframe)
            if record is None or image not in record.images.values():
                continue
            entry = staging.setdefault((producer, req.frame, req.subframe), {
                **capture_process.node_address(producer, req.graph.scene),
                "frame": req.frame, "subframe": req.subframe, "images": {},
            })
            if image not in files:
                path = folder / f"resident-{len(files)}.npy"
                width, height = image.size
                pixels = np.empty(width * height * 4, dtype=np.float32)
                image.pixels.foreach_get(pixels)
                np.save(path, pixels, allow_pickle=False)
                files[image] = {
                    "file": path.name, "size": (width, height), "alpha_mode": image.alpha_mode,
                    "is_data": image.colorspace_settings.is_data,
                    "properties": {
                        "volume_cache_owned": True, "cache_viewport_image": True,
                        "cache_domain_restored": bool(image.get("cache_domain_restored")),
                    },
                }
                if "cache_original_size" in image:
                    files[image]["properties"]["cache_original_size"] = list(image["cache_original_size"])
            entry["images"].update((key, files[image]) for key, value in record.images.items() if value == image)
    return list(staging.values())


def _signature(req):
    return capture._resolution_signature(req), bake._signature(req.cache, req.graph), req.graph.sampling_settings(req.cache)


def start(requests):
    global _job
    if _job is not None:
        raise RuntimeError("Wait for the current render to finish")
    scene = requests[0].graph.scene
    prepared, signatures, entries = [], [], []
    for req in requests:
        try:
            channels = req.graph.live_channels(req.cache)[0] if req.automatic else frozenset(
                item.identifier for item in req.cache.inputs if capture._inputs(item)
            )
            domain = (viewport_domain.domain_for(req.viewport, req.graph.cache_percent(req.cache, scene))
                      if req.viewport is not None else None)
            req = replace(req, channels=channels, domain=domain)
            signature = _signature(req)
            entry = {
                **capture_process.node_address(req.cache, scene), "frame": req.frame, "subframe": req.subframe,
                "channels": sorted(channels), "domain": asdict(domain) if domain is not None else None,
            }
            prepared.append(req)
            signatures.append(signature)
            entries.append(entry)
        except (ReferenceError, RuntimeError, ValueError) as error:
            capture._record_error(req, error)
    if not entries:
        return False
    temp = TemporaryDirectory(prefix="blender-cache-live-", ignore_cleanup_errors=True)
    try:
        folder = Path(temp.name)
        options = {"scene": scene.name, "live_requests": entries,
                   "resident_inputs": _resident_inputs(tuple(prepared), folder)}
        process = capture_process.start(folder, options)
    except (MemoryError, OSError, RuntimeError, ValueError) as error:
        temp.cleanup()
        for req in prepared:
            capture._record_error(req, error)
        redraw()
        return False
    except BaseException:
        temp.cleanup()
        raise
    _job = Job(tuple(prepared), tuple(signatures), temp, process,
               all(req.cache.on_mouse_up for req in prepared))
    log("live_refresh_started", scene=scene.name, frame=prepared[0].frame, worker=process.pid, nodes=len(prepared))
    viewport_status._tag_viewports()
    redraw()
    return True


def invalidate(cache, scene=None, frame=None):
    if _job:
        _job.invalidated.update(
            index for index, req in enumerate(_job.requests) if req.cache == cache
            and (scene is None or req.graph.scene == scene) and (frame is None or req.frame == frame)
        )


def _valid_requests(job, windows):
    scene = job.requests[0].graph.scene
    if not any(window.scene == scene for window in windows):
        return
    graph = capture.Graph(scene)
    paused = capture.live_viewports_paused(scene, windows)
    for index, (req, signature) in enumerate(zip(job.requests, job.signatures, strict=True)):
        cache = req.cache
        if index in job.invalidated:
            continue
        try:
            if (cache.mode != "LIVE" or (req.automatic and (cache not in graph.occurrences or cache.mute or paused))
                    or (resident.active(cache) and not resident.status(cache))):
                continue
            cache_graph = graph if cache in graph.occurrences else capture._graph_for(cache, scene)
        except ReferenceError:
            continue
        current_view = viewport_follow.reference(cache, scene)
        if current_view and not storage.viewport_eligible(cache, scene, current_view,
                                                         graph=cache_graph, channels=req.channels):
            current_view = None
        if (current_view.signature if current_view else ()) != (req.viewport.signature if req.viewport else ()):
            continue
        if ((req.automatic and cache_graph.live_channels(cache)[0] != req.channels)
                or _signature(replace(req, graph=cache_graph)) != signature):
            capture.request(scene)
            continue
        yield index, req


def _commit(job, valid, response):
    entries = [entry for entry in response["live_results"] if entry["index"] in valid]
    with storage.internal():
        names = [name for entry in entries for name in entry.get("images", {}).values()]
        imported = capture_process.import_images(job.folder, response["files"], names)
        try:
            for entry in entries:
                index = entry["index"]
                req = valid[index]
                try:
                    if "error" in entry:
                        raise RuntimeError(entry["error"])
                    images = {key: imported[name] for key, name in entry["images"].items()}
                    if images.keys() != req.channels:
                        raise ValueError("The background process did not return all cache images")
                    if req.domain:
                        storage.store_viewport(req.cache, req.graph.scene, req.frame, req.subframe, req.viewport,
                                               images, dict.fromkeys(images, req.domain))
                    else:
                        resolution, bake_signature, _ = job.signatures[index]
                        storage.store(req.cache, req.graph.scene, req.frame, images,
                                      full_resolution=entry["full_resolution"], resolution_signature=resolution,
                                      bake_signature=bake_signature, subframe=req.subframe)
                    capture.forget_cache_error(req.cache)
                except (ReferenceError, RuntimeError, ValueError) as error:
                    capture._record_error(req, error)
        finally:
            capture._update_view_layer()
            storage._owned_remove(imported.values())


def poll(windows):
    global _job
    for retired in _retired[:]:
        if retired.process.poll() is not None:
            retired.temp.cleanup()
            _retired.remove(retired)
    job = _job
    if job is None:
        return
    if job.release_only and len(job.invalidated) == len(job.requests):
        cancel()
        return
    code = job.process.poll()
    if code is None:
        return
    _job = None
    valid = {}
    try:
        valid.update(_valid_requests(job, windows))
        if valid:
            response = capture_process.response(job.folder, code)
            _commit(job, valid, response)
        log("live_refresh_done", worker=job.process.pid, discarded=len(job.requests) - len(valid))
    except (KeyError, OSError, ReferenceError, RuntimeError, ValueError) as error:
        for req in valid.values():
            capture._record_error(req, error)
    finally:
        job.temp.cleanup()
        viewport_status._tag_viewports()
        redraw()


def cancel(*, requeue=False):
    global _job
    job, _job = _job, None
    if job:
        if requeue:
            for req in job.requests:
                capture._queues.setdefault(req.graph.scene, {})[req.frame, req.subframe] = None
        if job.process.poll() is None:
            try:
                job.process.kill()
            except ProcessLookupError:
                pass
        _retired.append(job)
        viewport_status._tag_viewports()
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
        except TimeoutExpired:
            log("live_refresh_shutdown_pending", worker=job.process.pid)
        else:
            job.temp.cleanup()
    _retired.clear()
