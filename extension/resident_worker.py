# SPDX-License-Identifier: GPL-3.0-or-later

"""Run the isolated resident preview process. Launched by resident.py."""

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
import importlib.util
import json
from multiprocessing.shared_memory import SharedMemory
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Thread
from time import sleep
import traceback

import bpy
import numpy as np


folder = None
snapshot = None
cycles_api = None
offscreen = None
viewport = None
drawing = None
eevee_work = None


@dataclass
class EeveeFrame:
    job: dict
    scene: object
    layer: object
    saved_samples: int
    saved_border: bool
    stages: list
    finished: bool = False
    error: str | None = None


def _message(job, kind, suffix=".json"):
    return folder / f"{kind}-{job['id']:08d}{suffix}"


def respond(job, error=None, *, complete=True, cancelled=False):
    response_path = _message(job, "response" if complete else "progress")
    staged = response_path.with_suffix(".tmp")
    staged.write_text(json.dumps({
        "id": job["id"], "error": error, "complete": complete, "cancelled": cancelled,
    }), encoding="utf-8")
    staged.replace(response_path)


def sample_steps(job, samples, *, early_counts=(1, 4)):
    # An older Blender session may launch this file after an in-place update.
    if not job.get("progressive"):
        return [samples]
    early = [count for count in early_counts if count < samples and (count == 1 or samples >= 4 * count)]
    return [*early, samples]


def render_stages(job, samples, render):
    """Publish quick previews, then converge at the configured view quality."""
    cross_scene = job["owner"] != job["scene"]
    early_counts = (1, 4, 16) if cross_scene else (1, 4)
    for count in sample_steps(job, samples, early_counts=early_counts):
        if _message(job, "cancel", "").exists():
            return False
        complete = count == samples
        # A slow host can miss an intermediate preview. Its message also
        # reserves the pixel slot until the host finishes reading it.
        if not complete and not cross_scene and _message(job, "progress").exists():
            continue
        if not render(count, complete):
            return False
        if not complete:
            respond(job, complete=False)
    return True


def open_snapshot(job):
    global snapshot
    if snapshot == job["revision"]:
        return
    free_viewport()
    result = bpy.ops.wm.open_mainfile(filepath=str(folder / "preview.blend"), load_ui=False, use_scripts=False)
    if "FINISHED" not in result:
        raise RuntimeError("Could not open the isolated preview copy")
    snapshot = job["revision"]


def source(job):
    scene = bpy.data.scenes[job["scene"]]
    owner = bpy.data.scenes[job["owner"]]
    owner.frame_set(job["frame"], subframe=job["subframe"])
    if scene != owner:
        scene.frame_set(job["frame"], subframe=job["subframe"])
    return scene, scene.view_layers[job["layer"]]


def publish(job, index, pixels, *, complete):
    width, height = job["size"]
    count = width * height * 4
    if pixels.size != count:
        raise RuntimeError("The preview process returned an unexpected channel size")
    # The parent owns the lifetime. POSIX resource tracking in this separate
    # interpreter must not unlink a buffer it did not create.
    options = {"track": False} if sys.version_info >= (3, 13) else {}
    with _shared_buffer(job["buffer"], options) as block:
        slot = index if complete else index + len(job["passes"])
        dest = np.ndarray((count,), dtype=np.float32, buffer=block.buf, offset=slot * count * 4)
        try:
            np.copyto(dest, pixels.ravel())
        finally:
            del dest


@contextmanager
def _shared_buffer(name, options):
    block = SharedMemory(name=name, **options)
    try:
        yield block
    finally:
        block.close()


def free_viewport():
    global offscreen, viewport
    if offscreen is not None:
        offscreen.free()
        offscreen = None
    viewport = None


def _pass_token(shading, layer, identifier):
    aliases = {
        "Image": ("COMBINED",),
        "Alpha": ("COMBINED",),
        "AO": ("AO", "AMBIENT_OCCLUSION"),
        "Emit": ("EMISSION",),
        "Environment": ("ENVIRONMENT",),
    }
    tokens = (identifier,) if layer.aovs.get(identifier) else aliases.get(
        identifier, (identifier.upper().replace(" ", "_"),),
    )
    for token in tokens:
        try:
            shading.render_pass = token
            return
        except TypeError:
            continue
    raise ValueError(f"EEVEE viewport does not expose {identifier}")


def draw():
    global offscreen, drawing
    if not drawing or (bpy.context.window, bpy.context.area, bpy.context.region) != viewport:
        return
    work, complete = drawing
    job, scene, layer = work.job, work.scene, work.layer
    drawing = None
    try:
        import gpu
        from mathutils import Matrix

        width, height = job["size"]
        if offscreen is not None and (offscreen.width, offscreen.height) != (width, height):
            offscreen.free()
            offscreen = None
        if offscreen is None:
            offscreen = gpu.types.GPUOffScreen(width, height, format="RGBA32F")
        _, area, region = viewport
        space = area.spaces.active
        graph = bpy.context.evaluated_depsgraph_get()
        projection_state = job.get("viewport")
        if projection_state:
            matrix = Matrix(projection_state["view"])
            projection = Matrix(projection_state["projection"])
        else:
            camera = scene.camera.evaluated_get(graph)
            matrix = camera.matrix_world.normalized().inverted()
            projection = camera.calc_matrix_camera(graph, x=width, y=height,
                                                   scale_x=job["aspect"][0], scale_y=job["aspect"][1])

        for index, (identifier, kind) in enumerate(job["passes"]):
            _pass_token(space.shading, layer, identifier)
            offscreen.draw_view3d(
                scene, layer, space, region, matrix, projection,
                do_color_management=False, draw_background=not scene.render.film_transparent,
            )
            pixels = np.frombuffer(offscreen.texture_color.read(), dtype=np.float32).reshape(-1, 4)
            if identifier == "Alpha" and kind == "VALUE":
                pixels = np.repeat(pixels[:, 3:4], 4, axis=1)
            publish(job, index, pixels, complete=complete)
        if complete:
            work.finished = True
        else:
            respond(job, complete=False)
    except Exception as error:
        traceback.print_exc()
        work.error = str(error)


def advance_eevee():
    global eevee_work, drawing

    work = eevee_work
    job, scene = work.job, work.scene
    cancelled = _message(job, "cancel", "").exists()
    if work.finished or work.error or cancelled:
        eevee_work = None
        scene.eevee.taa_samples = work.saved_samples
        if scene.render.use_border != work.saved_border:
            scene.render.use_border = work.saved_border
        respond(job, work.error, cancelled=cancelled)
        return
    while work.stages:
        samples = work.stages.pop(0)
        complete = not work.stages
        if complete or not _message(job, "progress").exists():
            # Propagate RNA settings to the evaluated scene before drawing.
            # Changing sampling from a GPU draw callback leaves it one draw late.
            if scene.eevee.taa_samples != samples:
                scene.eevee.taa_samples = samples
            work.layer.update()
            drawing = work, complete
            viewport[1].tag_redraw()
            return


def configure_viewport(job):
    global viewport, eevee_work
    scene = bpy.data.scenes[job["scene"]]
    layer = scene.view_layers[job["layer"]]
    window = bpy.context.window or bpy.context.window_manager.windows[0]
    rebind = viewport is None or window.scene != scene or window.view_layer != layer
    if rebind:
        if window.scene != scene:
            window.scene = scene
        if window.view_layer != layer:
            window.view_layer = layer
        area = next(area for area in window.screen.areas if area.type == "VIEW_3D")
        region = next(region for region in area.regions if region.type == "WINDOW")
        viewport = window, area, region
        space = area.spaces.active
        space.overlay.show_overlays = False
        space.show_gizmo = False
        space.shading.use_compositor = "DISABLED"
        space.shading.type = "RENDERED"
    source(job)
    space = viewport[1].spaces.active
    projection_state = job.get("viewport")
    if projection_state:
        camera = scene.objects.get(projection_state["camera"]) if projection_state["camera"] else None
        space.use_local_camera = camera is not None
        space.camera = camera
        space.region_3d.view_perspective = (
            "CAMERA" if camera else "PERSP" if abs(projection_state["projection"][3][2]) > 0.5 else "ORTHO"
        )
    else:
        space.use_local_camera = False
        space.camera = scene.camera
        space.region_3d.view_perspective = "CAMERA"
    original_border = scene.render.use_border
    if projection_state and original_border:
        scene.render.use_border = False
    samples = scene.eevee.taa_samples
    eevee_work = EeveeFrame(job, scene, layer, samples, original_border, sample_steps(job, max(1, samples)))


def cycles_settings(scene, layer, job, restore):
    cycles = scene.cycles
    config = job["device"]
    samples = cycles.preview_samples or 16
    props = {
        "samples": samples,
        "use_adaptive_sampling": cycles.use_preview_adaptive_sampling,
        "adaptive_threshold": cycles.preview_adaptive_threshold,
        "adaptive_min_samples": cycles.preview_adaptive_min_samples,
        "use_denoising": cycles.use_preview_denoising and cycles.preview_denoising_start_sample <= samples,
        "denoising_prefilter": cycles.preview_denoising_prefilter,
        "denoising_quality": cycles.preview_denoising_quality,
        "denoising_input_passes": cycles.preview_denoising_input_passes,
        "denoising_use_gpu": bool(config and cycles.preview_denoising_use_gpu),
        "volume_step_rate": cycles.volume_preview_step_rate,
        "dicing_rate": cycles.preview_dicing_rate,
        "scrambling_distance": cycles.scrambling_distance if cycles.preview_scrambling_distance else 1.0,
        "use_sample_subset": False,
        "time_limit": 0.0,
    }
    prefs = bpy.context.preferences.addons["cycles"].preferences
    backend = config["type"] if config else "NONE"
    if prefs.compute_device_type != backend:
        prefs.compute_device_type = backend
    if config:
        prefs.refresh_devices()
        selected = set(config["ids"])
        for device in prefs.devices:
            device.use = device.id in selected
        if not any(device.use and device.type != "CPU" for device in prefs.devices):
            raise RuntimeError("The configured Cycles GPU is unavailable in the preview process")
    if props["use_denoising"]:
        denoiser = cycles.preview_denoiser
        if denoiser in {"AUTO", "OPTIX"}:
            use_optix = config and prefs.has_optixdenoiser_gpu_devices() and (
                denoiser == "OPTIX" or not prefs.has_oidn_gpu_devices()
            )
            denoiser = "OPTIX" if use_optix else "OPENIMAGEDENOISE"
        props["denoiser"] = denoiser
    render = scene.render
    options = {
        "resolution_x": job["size"][0], "resolution_y": job["size"][1], "resolution_percentage": 100,
        "pixel_aspect_x": job["aspect"][0], "pixel_aspect_y": job["aspect"][1],
        "use_border": False, "use_crop_to_border": False, "use_persistent_data": True,
        "use_motion_blur": False, "compositor_device": "CPU",
    }
    for target, updates in (
        (cycles, props), (render, options), (layer, {"samples": 0}), (layer.cycles, {"use_denoising": True}),
    ):
        for key, value in updates.items():
            if hasattr(target, key):
                restore.callback(setattr, target, key, getattr(target, key))
                setattr(target, key, value)


def render_cycles(job):
    global cycles_api
    if cycles_api is None:
        package = Path(__file__).with_name("__init__.py")
        spec = importlib.util.spec_from_file_location("_cache_resident_addon", package,
                                                      submodule_search_locations=[str(package.parent)])
        cycles_api = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cycles_api
        spec.loader.exec_module(cycles_api)
    scene, layer = source(job)
    with ExitStack() as restore:
        cycles_settings(scene, layer, job, restore)
        if projection := job.get("viewport"):
            domain_api = importlib.import_module(f"{cycles_api.__name__}.viewport_domain")
            restore.enter_context(domain_api.projected_camera(
                scene, projection["view"], projection["projection"], projection["camera"], projection["clip"],
            ))
        passes = [cycles_api._Pass(*item) for item in job["passes"]]
        pass_selection = importlib.import_module(f"{cycles_api.__name__}.cycles_passes")
        scene, layer = restore.enter_context(pass_selection.narrowed_source(scene, layer, passes))
        width, height = job["size"]
        cycles = scene.cycles
        denoise = cycles.use_denoising

        def render(samples, complete):
            cycles.samples = samples
            cycles.use_denoising = denoise and cycles.preview_denoising_start_sample <= samples
            with TemporaryDirectory(dir=folder) as output:
                files = cycles_api._render_capture_passes(scene, layer, Path(output), passes)
                cancel = _message(job, "cancel", "")
                # The next stage can render while the parent reads the previous
                # one. Reuse the shared preview slot only after the parent acks it.
                if not complete:
                    pending = _message(job, "progress")
                    while pending.exists() and not cancel.exists():
                        sleep(0.01)
                if cancel.exists():
                    return False
                for index, path in enumerate(files):
                    image = bpy.data.images.load(str(path), check_existing=False)
                    try:
                        if tuple(image.size) != (width, height):
                            raise ValueError("Unexpected Cycles preview dimensions")
                        pixels = np.empty(len(image.pixels), dtype=np.float32)
                        image.pixels.foreach_get(pixels)
                        pixels = pixels.reshape(width * height, -1)
                        if pixels.shape[1] == 1:
                            pixels = np.repeat(pixels, 4, axis=1)
                        publish(job, index, pixels, complete=complete)
                    finally:
                        bpy.data.images.remove(image, do_unlink=False)
            return True

        finished = render_stages(job, cycles.samples, render)
    respond(job, cancelled=not finished)


def pump():
    if drawing:
        return 0.04
    if eevee_work is not None:
        work = eevee_work
        try:
            advance_eevee()
        except Exception as error:
            traceback.print_exc()
            if eevee_work is None:
                respond(work.job, str(error))
            else:
                work.error = str(error)
        return 0.04
    if (request := next(iter(folder.glob("request-*.json")), None)) is not None:
        job = json.loads(request.read_text(encoding="utf-8"))
        request.unlink()
        try:
            open_snapshot(job)
            if bpy.app.background:
                render_cycles(job)
            else:
                configure_viewport(job)
        except Exception as error:
            traceback.print_exc()
            respond(job, str(error))
    return 0.04


def enforce_parent_lifetime(pid):
    """Wait on the original process without calling bpy off the main thread."""
    if os.name == "nt":
        import ctypes as c
        from ctypes import wintypes as w

        kernel = c.WinDLL("kernel32", use_last_error=True)
        open_process = kernel.OpenProcess
        open_process.argtypes = w.DWORD, w.BOOL, w.DWORD
        open_process.restype = w.HANDLE
        parent = open_process(0x00100000, False, pid)  # SYNCHRONIZE
        if parent:
            wait = kernel.WaitForSingleObject
            wait.argtypes = w.HANDLE, w.DWORD
            wait.restype = w.DWORD
            wait(parent, 0xFFFFFFFF)
    else:
        while os.getppid() == pid:
            sleep(1.0)
    os._exit(0)


def main():
    global folder
    argument = sys.argv.index("--") + 1
    folder = Path(sys.argv[argument])
    Thread(target=enforce_parent_lifetime, args=(int(sys.argv[argument + 1]),), daemon=True).start()
    bpy.context.preferences.filepaths.use_auto_save_temporary_files = False
    bpy.context.preferences.view.show_splash = False
    if bpy.app.background:
        while True:
            sleep(pump())
    else:
        bpy.types.SpaceView3D.draw_handler_add(draw, (), "WINDOW", "POST_PIXEL")
        bpy.app.timers.register(pump, first_interval=0.05, persistent=True)


if __name__ == "__main__":
    main()
