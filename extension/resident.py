# SPDX-License-Identifier: GPL-3.0-or-later

"""Manage opt-in preview jobs in one isolated, persistent Blender process."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
import json
from multiprocessing.shared_memory import SharedMemory
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from time import monotonic

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, StringProperty
import numpy as np

from . import storage, viewport_domain, viewport_follow
from .i18n import CONTEXT, interface_text, report_text
from .ui import log, redraw


_MIB = 1024 * 1024
_MEMORY_NOTICE = "Available VRAM is too low. Reduce the cache resolution to use resident preview."
_MEMORY_UNKNOWN = "Available VRAM cannot be verified. Resident GPU preview is disabled."
_UNSUPPORTED = "Resident preview requires supported Render Layers channels from one source view layer."
_SLOW = "The resident preview process did not finish."
_approved = set()
_view_shading = {}
_pending = {}
_failures = {}
_generations = {}
_worker = None
_revision = 0
_memory_checked = 0.0
_memory_free = None
_memory_executor = None
_memory_probe = None
_confirmation_timer = None


@dataclass(frozen=True)
class Job:
    cache: object
    owner: object
    source: object
    layer: object
    frame: int
    subframe: float
    full_size: tuple
    size: tuple
    aspect: tuple
    channels: tuple
    engine: str
    device: dict | None
    viewport: viewport_follow.Viewport | None
    domain: viewport_domain.Domain | None
    generation: int
    split_resolution: bool

    @property
    def view_signature(self):
        return self.viewport.signature if self.viewport else ()

    def key(self):
        return self.cache, self.owner

    def channel_ids(self):
        return frozenset(channel for channel, _name, _kind in self.channels)

    def identity(self):
        return (self.owner, self.source, self.layer, self.frame, self.subframe, self.size, self.full_size, self.aspect,
                self.channels, self.engine, self.device, self.view_signature, self.generation)


def _device(scene):
    preview = scene.cycles
    prefs = bpy.context.preferences.addons["cycles"].preferences
    backend = prefs.compute_device_type
    render_gpu = preview.device == "GPU"
    if not render_gpu:
        if not preview.use_preview_denoising or preview.preview_denoising_start_sample > (preview.preview_samples or 16):
            return None
        mode = preview.preview_denoiser
        oidn_gpu = mode != "OPTIX" and prefs.has_oidn_gpu_devices()
        optix_gpu = mode in {"AUTO", "OPTIX"} and not oidn_gpu and prefs.has_optixdenoiser_gpu_devices()
        if not (optix_gpu or (oidn_gpu and preview.preview_denoising_use_gpu)):
            return None
    selected = [device for device in prefs.devices if device.use and device.type in {backend, "CPU"}]
    if any(device.type == backend for device in selected):
        return {"type": backend, "ids": [device.id for device in selected]}
    if render_gpu:
        raise ValueError("Configure a Cycles compute device before using resident GPU preview.")
    return None


def _job(cache, graph, frame, subframe, *, viewport=None):
    from . import capture

    plan = capture.Plan(capture.Request(cache, graph, frame, subframe, viewport=viewport, automatic=True))
    groups, channels = set(), []
    for channel, (port, item) in plan.channels.items():
        direct = plan.direct(port, item.socket_type)
        value = plan.leaves.get(direct)
        if not isinstance(value, tuple):
            raise ValueError(_UNSUPPORTED)
        source, native = value
        groups.add(source)
        channels.append((channel, native.identifier, native.socket_type))
    if len(groups) != 1:
        raise ValueError(_UNSUPPORTED)
    source, = groups
    scene, owner = source.scene, graph.scene
    engine = scene.render.engine
    if engine not in {"BLENDER_EEVEE", "CYCLES"}:
        raise ValueError(_UNSUPPORTED)
    if engine == "BLENDER_EEVEE" and os.name != "nt":
        raise ValueError("EEVEE resident preview requires an isolated Windows desktop.")
    domain = source.domain
    if domain is None and (scene.camera is None or scene.render.use_border or owner.render.use_border):
        raise ValueError("Resident preview requires a camera and a full render frame.")
    full_size = storage.render_output_size(owner, base=source.base)
    size = domain.sample_size if domain else storage.sample_size(full_size, source.percent)
    if min(size) < 4 or max(size) > 8192 or size[0] * size[1] > 16_777_216:
        raise ValueError("The cache resolution is outside the resident preview limits.")
    settings = (source.base or owner).render
    aspect = settings.pixel_aspect_x, settings.pixel_aspect_y
    if domain:
        settings = domain.render_settings()
        aspect = settings["pixel_aspect_x"], settings["pixel_aspect_y"]
    return Job(cache, owner, scene, source.layer, frame, subframe, full_size, size, aspect,
               tuple(channels), engine, _device(scene) if engine == "CYCLES" else None,
               viewport if domain else None, domain, _generations.get(cache, 0), graph.split_resolution(cache))


def _gpu(job):
    return job.engine == "BLENDER_EEVEE" or job.device is not None


def _viewport_settings(job):
    from .capture import _render_geometry

    scene = job.source
    engine = scene.render.engine
    if engine == "BLENDER_EEVEE":
        eevee = scene.eevee
        sampling = eevee.taa_samples, eevee.use_taa_reprojection, eevee.use_shadow_jitter_viewport
    elif engine == "CYCLES":
        cycles = scene.cycles
        names = (
            "device", "preview_samples", "use_preview_adaptive_sampling", "preview_adaptive_threshold",
            "preview_adaptive_min_samples", "use_preview_denoising", "preview_denoiser",
            "preview_denoising_start_sample", "preview_denoising_prefilter", "preview_denoising_quality",
            "preview_denoising_input_passes", "preview_denoising_use_gpu", "preview_scrambling_distance",
            "scrambling_distance", "volume_preview_step_rate", "preview_dicing_rate",
        )
        sampling = tuple(getattr(cycles, name) for name in names)
    else:
        sampling = ()
    return (engine, scene.camera, scene.render.film_transparent, sampling,
            _render_geometry(job.owner, None), _render_geometry(job.owner, scene))


def _estimate(job):
    frames = job.size[0] * job.size[1] * (64 + 16 * len(job.channels))
    if not _gpu(job):
        return max(16, (frames + _MIB - 1) // _MIB)
    # Allow for engine buffers, textures, mipmaps, render geometry and the
    # worker's own GPU context. This is a budget estimate, not a driver limit.
    textures = sum(image.size[0] * image.size[1] * (24 if image.is_float else 8)
                   for image in bpy.data.images if image.users and image.has_data
                   and image.source in {"FILE", "TILED", "GENERATED"} and not image.get("volume_cache_owned"))
    geometry = sum(len(mesh.vertices) * 128 + len(mesh.loops) * 48 for mesh in bpy.data.meshes if mesh.users)
    return 1536 + (textures + geometry + frames + _MIB - 1) // _MIB


def _query_vram():
    executable = shutil.which("nvidia-smi")
    if executable:
        try:
            result = subprocess.run(
                [executable, "--query-gpu=memory.free", "--format=csv,noheader,nounits"],
                capture_output=True, text=True, timeout=0.75, check=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return min(int(line.strip()) for line in result.stdout.splitlines() if line.strip())
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return None


def _free_vram(*, force=False):
    global _memory_checked, _memory_free, _memory_executor, _memory_probe
    if force:
        _memory_free = _query_vram()
        _memory_checked = monotonic()
        # Ignore a reading started before the confirmation.
        _memory_probe = None
    else:
        if _memory_probe is not None and _memory_probe.done():
            _memory_free = _memory_probe.result()
            _memory_probe = None
        if _memory_probe is None and monotonic() - _memory_checked >= 1.0:
            if _memory_executor is None:
                _memory_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="Cache VRAM")
            _memory_probe = _memory_executor.submit(_query_vram)
            _memory_checked = monotonic()
    return _memory_free


def _check_memory(job, estimate, *, force=False):
    if not _gpu(job):
        return (_free_vram(force=True) if force else _memory_free), ""
    available = _free_vram(force=force)
    if available is None:
        return available, _MEMORY_UNKNOWN
    if estimate + 512 > available:
        return available, _MEMORY_NOTICE
    return available, ""


def _warning(cache, text):
    if _failures.get(cache) == text:
        return
    try:
        name = cache.name
    except ReferenceError:
        forget(cache)
        return
    _failures[cache] = text
    log("resident_preview_fallback", node=name, error=text)
    redraw()


def status(cache):
    return _failures.get(cache)


def active(cache):
    return cache.use_resident_renderer and cache in _approved


def working():
    return bool(_pending or (_worker and _worker.job is not None))


def resume_rendered_views(windows, graph_for):
    from . import cache_settings, capture

    global _view_shading
    current, entered = {}, set()
    for window in windows:
        if not window.screen:
            continue
        scene = window.scene
        for area in window.screen.areas:
            if area.type != "VIEW_3D":
                continue
            space = area.spaces.active
            key = window.as_pointer(), area.as_pointer(), scene.session_uid
            current[key] = space.shading.type
            before = _view_shading.get(key)
            if (before is not None and before != "RENDERED" and current[key] == "RENDERED"
                    and capture.viewport_compositor_enabled(space)):
                entered.add(scene)
    _view_shading = current
    for scene in entered:
        if scene.compositing_node_group is None:
            continue
        resumed = set()
        for cache in graph_for(scene).occurrences:
            if cache.mode != "LIVE" or cache.mute or not cache.use_resident_renderer or active(cache):
                continue
            resumed.update(node for node in cache_settings.members(cache, scene)
                           if node.mode == "LIVE" and node.use_resident_renderer)
            _approved.update(resumed)
        if resumed:
            for owner in {window.scene for window in windows}:
                if owner.compositing_node_group and resumed.intersection(graph_for(owner).occurrences):
                    capture.request(owner)
            redraw()


def prefetch_frame(scene):
    """Dispatch to an already warm worker before the editor evaluates this frame."""
    from . import capture

    worker = _worker
    if (worker is None or worker.job is not None or worker.revision != _revision
            or _pending or capture._busy or capture.render_paused() or storage.history_pending()
            or worker.last_job is None):
        return
    previous = worker.last_job
    if previous.owner != scene or previous.cache.follow_viewport or not worker.process.running():
        return
    try:
        if (not active(previous.cache) or previous.cache.mode != "LIVE" or previous.cache.mute
                or previous.generation != _generations.get(previous.cache, 0)
                or previous.cache.on_mouse_up or capture.live_viewports_paused(scene)
                or previous.cache in _failures or worker.settings != _viewport_settings(previous)
                or previous.size != storage.sample_size(
                    previous.full_size, capture.split_percent(previous.source) if previous.split_resolution
                    else capture.cache_resolution(previous.cache, previous.source))):
            return
        time = scene.frame_current, scene.frame_subframe
        record = storage.resident_record(previous.cache, scene, *time)
        if (time == (previous.frame, previous.subframe)
                or (record and previous.channel_ids() <= record.images.keys()) or (
            _gpu(previous) and (_memory_free is None or _memory_free < 512)
        )):
            return
        # No renderer startup, scene writes, cache binding or allocation runs
        # in this handler. Ordinary scheduling handles any missed prefetch.
        worker.dispatch(replace(previous, frame=time[0], subframe=time[1]), prefetched=True)
    except (AttributeError, OSError, ReferenceError, RuntimeError, ValueError) as error:
        log("resident_preview_defer_prefetch", error=str(error))


def changed(cache, *, frame=None, reload=True):
    global _revision
    if cache not in _approved:
        return
    _failures.pop(cache, None)
    _generations[cache] = _generations.get(cache, 0) + 1
    if frame is None and reload:
        _revision += 1
    for key, job in tuple(_pending.items()):
        if key[0] == cache and (frame is None or job.frame == frame):
            del _pending[key]


def forget(cache):
    _approved.discard(cache)
    _failures.pop(cache, None)
    _generations.pop(cache, None)
    for key in tuple(_pending):
        if key[0] == cache:
            del _pending[key]
    if not _approved:
        stop()


def needs_background_capture(cache, graph):
    from .capture import resolution_sources

    sources = resolution_sources(cache, graph.scene, graph=graph)
    return any(scene.render.engine == "CYCLES" for scene, _ in sources) or (
        not sources and graph.scene.render.engine == "CYCLES"
    )


def queue(cache, graph, frame, subframe, *, viewport=None):
    """Return whether this refresh should skip automatic offline capture."""
    if not active(cache):
        return False
    key = cache, graph.scene
    requested, _native = graph.live_channels(cache)
    if not requested:
        _pending.pop(key, None)
        return True
    if cache in _failures:
        return needs_background_capture(cache, graph)
    record = storage.resident_record(cache, graph.scene, frame, subframe)
    if (record and requested <= record.images.keys()
            and record.signature == (viewport.signature if viewport else ())):
        _pending.pop(key, None)
        return True
    try:
        job = _job(cache, graph, frame, subframe, viewport=viewport)
    except (AttributeError, KeyError, ReferenceError, RuntimeError, ValueError) as error:
        _warning(cache, str(error))
        return needs_background_capture(cache, graph)
    identity = _revision, job.identity()
    if _worker and _worker.job and _worker.identity == identity and _worker.job.key() == key:
        _pending.pop(key, None)
        return True
    _pending[key] = job
    return True


class _BackgroundProcess:
    def __init__(self, args, env, folder):
        self.process = subprocess.Popen(args, cwd=folder, env=env, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def running(self):
        return self.process.poll() is None

    def close(self):
        if self.running():
            self.process.terminate()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait(timeout=2)


def worker_environment(folder):
    profile = folder / "profile"
    env = dict(os.environ)
    env.update(TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder),
               BLENDER_USER_RESOURCES=str(profile), BLENDER_USER_CONFIG=str(profile / "config"),
               BLENDER_USER_EXTENSIONS=str(profile / "extensions"),
               BLENDER_USER_SCRIPTS=str(profile / "scripts"))
    return env


class _Worker:
    def __init__(self, engine):
        self.engine = engine
        self.temp = TemporaryDirectory(prefix="blender-cache-resident-")
        self.folder = Path(self.temp.name)
        self.revision = None
        self.process = None
        self.buffer = None
        self.job = None
        self.prefetched = False
        self.last_job = None
        self.settings = None
        self.identity = None
        self.partial_images = None
        self.serial = 0
        self.started = monotonic()
        self.last_pixels = 0

    def launch(self):
        env = worker_environment(self.folder)
        script = Path(__file__).with_name("resident_worker.py")
        args = [bpy.app.binary_path, "--factory-startup", "--disable-autoexec", "-t", "6"]
        if self.engine == "CYCLES":
            args += ["--background"]
            launcher = _BackgroundProcess
        else:
            from .resident_windows import PrivateWorker
            args += ["--no-window-focus", "-p", "64", "64", "540", "380"]
            launcher = PrivateWorker
        args += ["--python-exit-code", "1", "--python", str(script), "--", str(self.folder), str(os.getpid())]
        self.process = launcher(args, env, self.folder)

    def submit(self, job):
        pixels = job.size[0] * job.size[1]
        needed = 256 * _MIB + (pixels * len(job.channels) * 20 if job.engine == "CYCLES" else 0)
        if shutil.disk_usage(self.folder).free < needed:
            raise RuntimeError("Not enough temporary disk space for the preview copy.")
        if self.revision != _revision:
            target = self.folder / "preview.blend"
            with storage.internal():
                snapshot = bpy.ops.wm.save_as_mainfile(filepath=str(target), copy=True, relative_remap=True)
            if "FINISHED" not in snapshot:
                raise RuntimeError("Could not create the isolated preview copy.")
            self.revision = _revision
        if self.process is None:
            self.launch()
        # A final image never overwrites an intermediate image the host is reading.
        capacity = pixels * len(job.channels) * 16 * 2
        if self.buffer is None or self.buffer.size < capacity:
            self.release_buffer()
            self.buffer = SharedMemory(create=True, size=capacity)
        self.dispatch(job)

    def dispatch(self, job, *, prefetched=False):
        serial = self.serial + 1
        settings = _viewport_settings(job)
        identity = self.revision, job.identity()
        payload = {
            "id": serial, "revision": self.revision, "owner": job.owner.name,
            "scene": job.source.name, "layer": job.layer.name, "frame": job.frame, "subframe": job.subframe,
            "size": job.size, "aspect": job.aspect, "passes": [item[1:] for item in job.channels],
            "device": job.device, "buffer": self.buffer.name, "progressive": True,
        }
        if job.domain:
            domain = job.domain
            payload["viewport"] = {
                "view": domain.view, "projection": domain.projection,
                "camera": domain.camera_name, "clip": domain.clip,
            }
        staged = self.folder / "request.tmp"
        staged.write_text(json.dumps(payload), encoding="utf-8")
        staged.replace(self.folder / f"request-{serial:08d}.json")
        self.job = job
        self.partial_images = None
        self.prefetched = prefetched
        self.last_job = job
        self.settings = settings
        self.last_pixels = job.size[0] * job.size[1]
        self.identity = identity
        self.serial = serial
        self.started = monotonic()

    def response_path(self):
        return self.folder / f"response-{self.serial:08d}.json"

    def progress_path(self):
        return self.folder / f"progress-{self.serial:08d}.json"

    def cancel_path(self):
        return self.folder / f"cancel-{self.serial:08d}"

    def result(self):
        if not self.process.running() or monotonic() - self.started > 90.0:
            raise RuntimeError(_SLOW)
        path = self.progress_path()
        if not path.exists():
            path = self.response_path()
            if not path.exists():
                return None
        response = json.loads(path.read_text(encoding="utf-8"))
        return response if response["id"] == self.serial else None

    def release_result(self):
        self.response_path().unlink(missing_ok=True)
        self.progress_path().unlink(missing_ok=True)
        self.cancel_path().unlink(missing_ok=True)
        self.job = None
        self.partial_images = None

    def release_buffer(self):
        if self.buffer is not None:
            self.buffer.close()
            self.buffer.unlink()
            self.buffer = None

    def close(self):
        try:
            if self.process:
                self.process.close()
        finally:
            try:
                self.release_buffer()
            finally:
                self.temp.cleanup()


def _publish(worker, *, complete=True):
    from . import viewport_status

    job = worker.job
    width, height = job.size
    images = {}
    previous = storage.resident_record(job.cache, job.owner, job.frame, job.subframe, complete=False)
    reuse = bool(previous and not previous.complete and previous.signature == job.view_signature
                 and previous.images == worker.partial_images and job.channel_ids() == previous.images.keys())
    try:
        with storage.internal():
            count = width * height * 4
            offset = 0 if complete else count * len(job.channels) * 4
            for index, (channel, name, kind) in enumerate(job.channels):
                image = previous.images[channel] if reuse else bpy.data.images.new(
                    f"{name} Resident Preview", width, height, alpha=True, float_buffer=True, is_data=kind != "RGBA",
                )
                images[channel] = image
                image["volume_cache_owned"] = True
                image["cache_viewport_image"] = True
                if kind != "RGBA":
                    image.alpha_mode = "CHANNEL_PACKED"
                if not job.domain and (width, height) != job.full_size:
                    image["cache_original_size"] = job.full_size
                image["cache_domain_restored"] = True
                pixels = np.ndarray((count,), dtype=np.float32, buffer=worker.buffer.buf, offset=offset + index * count * 4)
                try:
                    image.pixels.foreach_set(pixels)
                finally:
                    del pixels
                image.update()
                image.update_tag()
            storage.store_resident(job.cache, job.owner, job.frame, job.subframe, images,
                                   viewport=job.viewport, domain=job.domain, complete=complete)
            worker.partial_images = None if complete else images
            if complete:
                storage.mark_consumers_stale(job.cache, job.owner, frame=job.frame)
            if (job.frame, job.subframe) == (job.owner.frame_current, job.owner.frame_subframe):
                from .capture import _update_view_layer
                _update_view_layer()
                viewport_status._tag_viewports()
        redraw()
    except BaseException:
        if not reuse:
            storage._owned_remove(images.values())
        raise


def _editable_job(job, scenes, windows):
    from .capture import live_viewports_paused

    try:
        return (active(job.cache) and not job.cache.mute and job.cache.mode == "LIVE"
                and job.owner in scenes and not live_viewports_paused(job.owner, windows))
    except ReferenceError:
        return False


def _fallback(job, error):
    from .capture import request

    _pending.pop(job.key(), None)
    _warning(job.cache, str(error))
    stop()
    try:
        if job.owner.name:
            _discard_partial(job)
            if job.engine != "CYCLES":
                if storage.has_valid_frame(job.cache, job.owner, job.frame):
                    storage.clear_viewport(job.cache, scene=job.owner, frame=job.frame)
                request(job.owner)
    except ReferenceError:
        pass


def _matches_prefetch(worker):
    from .capture import _graph_for

    job = worker.job
    try:
        current = _job(job.cache, _graph_for(job.cache, job.owner), job.frame, job.subframe)
    except (AttributeError, KeyError, ReferenceError, RuntimeError, ValueError):
        return False
    return current.identity() == job.identity()


def _discard_partial(job):
    record = storage.resident_record(job.cache, job.owner, job.frame, job.subframe, complete=False)
    if record and not record.complete:
        storage.clear_viewport(job.cache, scene=job.owner, frame=job.frame, subframe=job.subframe)


def _current_view(job):
    viewport = viewport_follow.reference(job.cache, job.owner)
    return (viewport.signature if viewport else ()) == job.view_signature


def _current_channels(job):
    from .capture import _graph_for

    graph = _graph_for(job.cache, job.owner)
    return job.channel_ids() == graph.live_channels(job.cache)[0]


def pump(windows):
    from . import interaction
    from .capture import _timeline_moving, request

    global _worker
    scenes = {window.scene for window in windows}
    for cache in tuple(_approved):
        try:
            if not active(cache) or cache.mode != "LIVE":
                forget(cache)
        except ReferenceError:
            forget(cache)
    for key in tuple(_pending):
        if not _editable_job(_pending[key], scenes, windows):
            del _pending[key]
    if _worker:
        previous = _worker.last_job
        if _editable_job(previous, scenes, windows):
            settings = _viewport_settings(previous)
            if settings != _worker.settings:
                _worker.settings = settings
                storage.mark_stale(previous.cache, previous.owner)
                request(previous.owner)
        job = _worker.job
        if job is not None:
            if not _editable_job(job, scenes, windows):
                stop()
                return
            try:
                valid = (_worker.revision == _revision and job.generation == _generations.get(job.cache, 0)
                         and (not job.viewport or _current_view(job)))
                if not valid and not _worker.cancel_path().exists():
                    _worker.cancel_path().touch()
                    _discard_partial(job)
                _, issue = _check_memory(job, 0)
                if issue == _MEMORY_NOTICE:
                    raise RuntimeError(issue)
                response = _worker.result()
                if response is None:
                    return
                complete = response["complete"]
                if valid and not response["cancelled"] and not _current_channels(job):
                    valid = False
                    _worker.cancel_path().touch()
                    _discard_partial(job)
                    changed(job.cache, reload=False)
                    request(job.owner)
                if valid and response["error"]:
                    raise RuntimeError(response["error"])
                if valid and not response["cancelled"] and (complete or (
                    job.frame, job.subframe,
                ) == (job.owner.frame_current, job.owner.frame_subframe)):
                    if _worker.prefetched and not _matches_prefetch(_worker):
                        changed(job.cache)
                        request(job.owner)
                    else:
                        _publish(_worker, complete=complete)
                if complete:
                    _worker.release_result()
                else:
                    _worker.progress_path().unlink(missing_ok=True)
                    return
            except (MemoryError, OSError, ReferenceError, RuntimeError, ValueError) as error:
                _fallback(job, error)
        elif not _pending and not _editable_job(_worker.last_job, scenes, windows):
            stop()
    if not _pending:
        return
    # Finish the confirmation click before startup saves a snapshot.
    held = interaction.mouse_held() is True
    if _worker is None and held:
        return
    editing = held or interaction.transforming(windows)
    moving = {window.scene for window in windows if window.screen and _timeline_moving((window.screen,))}
    ready = next(((key, job) for key, job in _pending.items()
                  if not job.cache.on_mouse_up or (not editing and job.owner not in moving)), None)
    if ready is None:
        return
    key, job = ready
    if _gpu(job) and _free_vram() is None and _memory_probe is not None:
        return  # Wait for the first asynchronous VRAM reading after auto-resume.
    del _pending[key]
    if ((job.frame, job.subframe) != (job.owner.frame_current, job.owner.frame_subframe)
            or job.generation != _generations.get(job.cache, 0)
            or (job.viewport and not _current_view(job))):
        return
    try:
        if not _current_channels(job):
            request(job.owner)
            return
        # Shut down the previous renderer before budgeting a different one.
        if _worker and _worker.engine != job.engine:
            stop()
        estimate = (_estimate(job) if _worker is None or _worker.revision != _revision
                    else max(0, job.size[0] * job.size[1] - _worker.last_pixels) * 96 // _MIB)
        _, issue = _check_memory(job, estimate)
        if issue:
            raise RuntimeError(issue)
        if _worker is None:
            _worker = _Worker(job.engine)
        _worker.submit(job)
    except (MemoryError, OSError, ReferenceError, RuntimeError, ValueError) as error:
        _fallback(job, error)


def stop(*, discard_partial=True):
    global _worker
    worker, _worker = _worker, None
    if worker:
        try:
            if discard_partial and worker.job is not None:
                _discard_partial(worker.job)
        except (ReferenceError, RuntimeError) as error:
            log("resident_preview_playback_cleanup_failed", error=str(error))
        finally:
            try:
                worker.close()
            except (OSError, subprocess.SubprocessError) as error:
                log("resident_preview_cleanup_failed", error=str(error))


@persistent
def reset(_unused=None, *, discard_partial=True):
    global _confirmation_timer
    if _confirmation_timer is not None:
        bpy.app.timers.unregister(_confirmation_timer)
        _confirmation_timer = None
    stop(discard_partial=discard_partial)
    _approved.clear()
    _view_shading.clear()
    _generations.clear()
    _pending.clear()
    _failures.clear()


@persistent
def _reset_for_history(_unused):
    # Storage detaches playback before the native operation. Close the worker
    # without rebinding any Image or keeping references into either undo state.
    reset(discard_partial=False)


def _group_budget(cache, scene, *, force=False):
    from . import cache_settings, capture

    group = cache_settings.members(cache, scene)
    graphs = [capture._graph_for(cache, scene)]
    graphs.extend(capture.Graph(owner) for owner in bpy.data.scenes
                  if owner != scene and owner.compositing_node_group)
    jobs, error = [], _UNSUPPORTED
    for graph in graphs:
        owner = graph.scene
        for member in group & graph.occurrences.keys():
            if member.mode != "LIVE" or member.mute:
                continue
            if not graph.live_channels(member)[0] and any(socket.is_linked for socket in member.inputs):
                error = "No additional channels need a resident render"
                continue
            try:
                jobs.append(_job(member, graph, owner.frame_current, owner.frame_subframe,
                                 viewport=viewport_follow.reference(member, owner)))
            except (AttributeError, KeyError, ReferenceError, RuntimeError, ValueError) as issue:
                error = str(issue)
    if not jobs:
        raise ValueError(error)
    job = max(jobs, key=lambda item: (_gpu(item), (64 + 16 * len(item.channels)) * item.size[0] * item.size[1]))
    estimate = _estimate(job)
    available, issue = _check_memory(job, estimate, force=force)
    return group, estimate, available, issue


def _defer_confirmation(context, cache):
    from . import interaction

    global _confirmation_timer
    if _confirmation_timer is not None:
        return
    window, area, region, scene, name = context.window, context.area, context.region, context.scene, cache.name

    def open_dialog():
        global _confirmation_timer
        if interaction.mouse_held():
            return 0.03
        _confirmation_timer = None
        manager = bpy.context.window_manager
        if (not manager or window not in tuple(manager.windows) or window.scene != scene
                or not window.screen or area not in tuple(window.screen.areas)
                or region not in tuple(area.regions)):
            return None
        tree = getattr(area.spaces.active, "edit_tree", None)
        if tree is None or tree.nodes.get(name) != cache:
            return None
        with bpy.context.temp_override(window=window, area=area, region=region):
            bpy.ops.node.toggle_cache_resident_preview("INVOKE_DEFAULT", node_name=name, from_checkbox=False)
        return None

    _confirmation_timer = open_dialog
    bpy.app.timers.register(open_dialog, first_interval=0.03)


class NODE_OT_toggle_resident_preview(bpy.types.Operator):
    bl_idname = "node.toggle_cache_resident_preview"
    bl_label = "Resident Offscreen Renderer"
    bl_description = "Keep the real-time renderer running in the background to avoid loading and unloading it. If you save and reopen the project with this option enabled, start it again manually"
    bl_translation_context = CONTEXT
    bl_options = {"INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    from_checkbox: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    def _cache(self, context):
        from .ui import _context_cache
        cache = _context_cache(context, self.node_name)
        return cache if cache and cache.mode == "LIVE" else None

    def invoke(self, context, event):
        cache = self._cache(context)
        if cache is None:
            return {"CANCELLED"}
        if active(cache) or (cache.use_resident_renderer and event.shift):
            cache.use_resident_renderer = False
            return {"FINISHED"}
        if getattr(self, "from_checkbox", False):
            _defer_confirmation(context, cache)
            return {"FINISHED"}
        try:
            self.group, self.estimate, self.available, self.issue = _group_budget(cache, context.scene, force=True)
        except (KeyError, ReferenceError, RuntimeError, ValueError) as error:
            self.report({"WARNING"}, report_text(str(error)))
            return {"CANCELLED"}
        return context.window_manager.invoke_props_dialog(self, width=410)

    def draw(self, _context):
        layout = self.layout
        available = interface_text("Unavailable") if self.available is None else f"{self.available} MiB"
        for text, values in (
            ("Estimated additional VRAM: {amount} MiB", {"amount": self.estimate}),
            ("Currently available VRAM: {amount}", {"amount": available}),
        ):
            layout.label(text=interface_text(text).format(**values), translate=False)
        if self.issue:
            layout.label(text=interface_text(self.issue), icon="ERROR", translate=False)

    def execute(self, context):
        cache = self._cache(context)
        if cache is None or not hasattr(self, "estimate"):
            return {"CANCELLED"}
        if self.issue:
            self.report({"WARNING"}, report_text(self.issue))
            return {"CANCELLED"}
        from .capture import request

        scene = context.scene
        try:
            group, estimate, _, issue = _group_budget(cache, scene)
            if issue:
                raise RuntimeError(issue)
            if group != self.group or estimate > self.estimate:
                raise RuntimeError("Preview settings changed. Open the confirmation again to see the current VRAM estimate.")
        except (KeyError, ReferenceError, RuntimeError, ValueError) as error:
            self.report({"WARNING"}, report_text(str(error)))
            return {"CANCELLED"}
        cache.use_resident_renderer = True
        _approved.update(member for member in group if member.mode == "LIVE")
        request(scene)
        redraw()
        return {"FINISHED"}


def register():
    bpy.utils.register_class(NODE_OT_toggle_resident_preview)
    bpy.app.handlers.load_pre.append(reset)
    bpy.app.handlers.undo_pre.append(_reset_for_history)
    bpy.app.handlers.redo_pre.append(_reset_for_history)


def unregister():
    global _memory_executor, _memory_probe
    reset()
    if _memory_executor is not None:
        _memory_executor.shutdown(wait=False, cancel_futures=True)
        _memory_executor = _memory_probe = None
    bpy.app.handlers.load_pre.remove(reset)
    bpy.app.handlers.undo_pre.remove(_reset_for_history)
    bpy.app.handlers.redo_pre.remove(_reset_for_history)
    bpy.utils.unregister_class(NODE_OT_toggle_resident_preview)
