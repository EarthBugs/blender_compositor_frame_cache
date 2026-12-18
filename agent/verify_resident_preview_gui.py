# SPDX-License-Identifier: GPL-3.0-or-later

"""Exercise confirmation, per-frame updates and worker cleanup in isolated GUI Blender."""

import os
from contextlib import ExitStack
from pathlib import Path
import sys
from time import monotonic
import traceback
from types import SimpleNamespace

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree, pixels
from extension import capture, interaction, resident, resident_worker, storage


ENGINE = os.environ.get("CACHE_RESIDENT_ENGINE", "BLENDER_EEVEE")
WINDOW = bpy.context.window
FIRST_FRAME = 1
reference = None
worker = None
previous = None
deadline = monotonic() + 25


def schedule(function, delay=0.1):
    def run():
        try:
            return function()
        except BaseException:
            traceback.print_exc()
            resident.reset()
            sys.stderr.flush()
            os._exit(1)
    bpy.app.timers.register(run, first_interval=delay)


def invoke():
    with bpy.context.temp_override(window=WINDOW, area=editor, region=editor_region):
        result = bpy.ops.node.toggle_cache_resident_preview("INVOKE_DEFAULT", node_name=cache.name)
        print("RESIDENT_DIALOG_RESULT", result, bpy.context.space_data.edit_tree, flush=True)
    return result


def key(name):
    x = editor.x + editor.width // 2
    y = editor.y + editor.height // 2
    WINDOW.event_simulate(type="MOUSEMOVE", value="NOTHING", x=x, y=y)
    WINDOW.event_simulate(type=name, value="PRESS", x=x, y=y)
    WINDOW.event_simulate(type=name, value="RELEASE", x=x, y=y)


def canceled():
    assert not cache.use_resident_renderer and resident._worker is None
    assert invoke() == {"RUNNING_MODAL"}
    assert resident._worker is None
    mouse_held = interaction.mouse_held
    interaction.mouse_held = lambda: True
    key("RET")
    pending_since = None

    def release_confirmation_click():
        nonlocal pending_since
        assert resident._worker is None, "Worker started before the confirmation mouse button was released"
        if not resident._pending:
            assert monotonic() < deadline, "Confirmation did not queue the first frame"
            return 0.05
        pending_since = pending_since or monotonic()
        if monotonic() - pending_since < 0.25:
            return 0.05
        interaction.mouse_held = mouse_held
        print("RESIDENT_WAITED_FOR_CONFIRMATION_MOUSE_RELEASE", ENGINE, flush=True)
        schedule(wait_first, 0.1)

    schedule(release_confirmation_click, 0.2)


def get_image(frame):
    error = resident.status(cache)
    if error:
        raise RuntimeError(error)
    record = storage.resident_record(cache, scene)
    if record is None or record.frame != frame:
        if monotonic() > deadline:
            current = resident._worker
            raise RuntimeError(f"Timed out waiting for {frame}; active={resident.active(cache)}, "
                               f"worker={current and current.serial}, job={current and current.job}, "
                               f"revision={resident._revision}, files={current and list(current.folder.iterdir())}")
        return None
    assert cache.use_resident_renderer and resident.active(cache)
    assert record.images.keys() == {cache.inputs[0].identifier, cache.inputs[1].identifier}
    result = tuple(record.images.values())
    assert all(tuple(image.size) == (80, 48) and not image.packed_file for image in result)
    color, data = map(pixels, result)
    assert np.isfinite(color).all() and np.max(color[:, :, :3]) > 0.1
    assert color[:, :, :3].std() > 0.02
    assert color[:, :, 3].min() < 0.1 and color[:, :, 3].max() > 0.9
    assert data[:, :, 0].max() > 0.1
    return color, data


def wait_first():
    global worker, reference
    if (reference := get_image(FIRST_FRAME)) is None:
        return 0.10
    worker = resident._worker
    assert worker.process.running()
    print("RESIDENT_FIRST_IMAGE", ENGINE, worker.serial, flush=True)
    serial = worker.serial
    cache.on_mouse_up = True
    scene.frame_set(2)
    assert worker.serial == serial, "Mouse-up mode started the early worker"
    cache.on_mouse_up = False
    scene.frame_set(6)
    assert worker.serial == serial + 1 and worker.prefetched and worker.job.frame == 6
    schedule(wait_second, 0.1)
    return None


def wait_second():
    global previous
    result = get_image(6)
    if result is None:
        return 0.1
    assert resident._worker is worker and worker.process.running()
    assert np.mean(np.abs(result[0] - reference[0])) > 0.01
    previous = worker.serial
    assert FIRST_FRAME in storage.frames(cache, scene) and 6 in storage.frames(cache, scene)
    scene.frame_set(FIRST_FRAME)
    assert np.array_equal(get_image(FIRST_FRAME)[0], reference[0])
    assert worker.serial == previous
    scene.frame_set(6)
    assert worker.serial == previous
    print("RESIDENT_SCRUB_REUSES_COMPLETED_FRAMES", ENGINE, flush=True)
    print("RESIDENT_SECOND_IMAGE", ENGINE, worker.serial, flush=True)
    if ENGINE == "CYCLES":
        scene.cycles.preview_samples = 3
    else:
        scene.eevee.taa_samples = 3
    signal.default_value = 0.31
    signal.node.id_data.update_tag()
    schedule(after_settings, 0.2)
    return None


def after_settings():
    if worker.serial <= previous or worker.job is not None:
        if monotonic() > deadline:
            raise RuntimeError(f"Timed out after viewport edit; serial={worker.serial}, job={worker.job}, "
                               f"revision={resident._revision}, failure={resident.status(cache)}")
        return 0.1
    assert resident._worker is worker and storage.resident_record(cache, scene).frame == 6
    _, data = get_image(6)
    assert 0.27 < float(data[:, :, 0].max()) < 0.35
    if ENGINE == "BLENDER_EEVEE":
        job = resident._job(cache, capture.Graph(scene), 6, 0.0)
        free_reader = resident._free_vram
        resident._free_vram = lambda **kwargs: 1
        try:
            assert resident._check_memory(job, resident._estimate(job))[1] == resident._MEMORY_NOTICE
        finally:
            resident._free_vram = free_reader
        # Observe the handoff before the ordinary path publishes a frame.
        from extension import live_refresh
        original = live_refresh.start

        def capture_fallback(requests):
            assert storage.resident_record(cache, scene, 6).frame == 6
            assert not storage.resident_record(cache, scene, 7, complete=False)
            live_refresh.start = original
            return original(requests)

        resident._free_vram = lambda **kwargs: 1
        live_refresh.start = capture_fallback
        scene.frame_set(7)
        schedule(check_fallback, 0.1)
        return None
    if os.getenv("CACHE_RESIDENT_CYCLES_GPU"):
        serial = worker.serial
        scene.cycles.device = "CPU"
        scene.cycles.preview_denoising_use_gpu = True
        bpy.context.preferences.addons["cycles"].preferences.compute_device_type = "NONE"
        scene.frame_set(7)
        schedule(lambda: check_cpu_after_cuda(serial), 0.2)
        return None
    return reopen()


def check_cpu_after_cuda(serial):
    if worker.serial <= serial or get_image(7) is None:
        return 0.1
    assert resident._worker is worker and worker.last_job.device is None
    print("RESIDENT_CYCLES_CPU_AFTER_GPU_OK", flush=True)
    return reopen()


def reopen():
    path = Path(os.environ["CACHE_TEST_DIR"]) / "reopen-preview.blend"
    name = cache.name
    assert bpy.ops.wm.save_as_mainfile(filepath=str(path), copy=True) == {"FINISHED"}
    assert resident._worker is worker
    assert bpy.ops.wm.open_mainfile(filepath=str(path), load_ui=False, use_scripts=False) == {"FINISHED"}
    schedule(lambda: verify_reopen(name), 0.2)
    return None


def check_fallback():
    if not storage.has_valid_frame(cache, scene, 7):
        if monotonic() > deadline:
            raise RuntimeError(f"No offline fallback; failure={resident.status(cache)}")
        return 0.1
    assert resident.status(cache) == resident._MEMORY_NOTICE
    assert storage.resident_record(cache, scene) is None
    finish()
    return None


def finish():
    assert invoke() == {"FINISHED"}
    assert not cache.use_resident_renderer
    assert resident._worker is None and not worker.process.running()
    assert storage.resident_record(cache, scene) is None
    print("RESIDENT_CONFIRM_TWO_FRAMES_SETTINGS_AND_CLEANUP_OK", ENGINE, flush=True)
    bpy.ops.wm.quit_blender()


def verify_reopen(name):
    global cache, scene
    scene = bpy.context.scene
    cache = scene.compositing_node_group.nodes[name]
    assert cache.use_resident_renderer and not resident.active(cache)
    assert resident._worker is None and not worker.process.running()
    assert storage.resident_record(cache, scene) is None
    assert not any(image.get("cache_viewport_image") for image in bpy.data.images)
    assert invoke() == {"RUNNING_MODAL"}
    key("ESC")
    schedule(retry_after_reopen, 0.2)


def retry_after_reopen():
    assert cache.use_resident_renderer and not resident.active(cache) and resident._worker is None
    assert invoke() == {"RUNNING_MODAL"}
    key("RET")
    schedule(wait_after_reopen, 0.2)


def wait_after_reopen():
    if get_image(scene.frame_current) is None:
        return 0.1
    assert invoke() == {"FINISHED"}
    assert not cache.use_resident_renderer and resident._worker is None
    cache.use_resident_renderer = True
    operator = SimpleNamespace(_cache=lambda _context: cache)
    event = SimpleNamespace(shift=True)
    assert resident.NODE_OT_toggle_resident_preview.invoke(operator, bpy.context, event) == {"FINISHED"}
    assert not cache.use_resident_renderer and resident._worker is None
    print("RESIDENT_CONFIRM_TWO_FRAMES_SETTINGS_AND_CLEANUP_OK", ENGINE, flush=True)
    print("RESIDENT_FILE_REOPEN_SINGLE_TOGGLE_CANCEL_CONFIRM_AND_DISABLE_OK", flush=True)
    bpy.ops.wm.quit_blender()


def setup():
    global scene, cache, editor, editor_region, signal
    bpy.context.preferences.view.show_splash = False
    bpy.context.preferences.filepaths.use_auto_save_temporary_files = False
    view = next(area for area in WINDOW.screen.areas if area.type == "VIEW_3D")
    view.spaces.active.shading.type = "RENDERED"
    editor = next(area for area in WINDOW.screen.areas if area.type == "PROPERTIES")
    editor.type = "NODE_EDITOR"
    editor.ui_type = "CompositorNodeTree"
    editor_region = next(region for region in editor.regions if region.type == "WINDOW")
    scene = bpy.context.scene
    scene.render.engine = ENGINE
    scene.render.film_transparent = True
    scene.render.resolution_x, scene.render.resolution_y = 320, 192
    scene.render.resolution_percentage = 50
    scene.eevee.taa_render_samples, scene.eevee.taa_samples = 9, 2
    scene.cycles.samples, scene.cycles.preview_samples = 9, 2
    scene.cycles.use_preview_denoising = False
    scene.cycles.use_preview_adaptive_sampling = False
    scene.cycles.device = "CPU"
    if ENGINE == "CYCLES" and os.getenv("CACHE_RESIDENT_CYCLES_GPU"):
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = "CUDA"
        prefs.refresh_devices()
        found = False
        for device in prefs.devices:
            device.use = device.type == "CUDA" and not found
            found |= bool(device.use)
        assert found, "The dedicated CUDA test requires a CUDA device"
        scene.cycles.device = "GPU"
    if ENGINE == "CYCLES":
        scene.cycles.preview_adaptive_threshold = 0.023
        scene.cycles.adaptive_threshold = 0.15
        scene.cycles.use_denoising = False
        scene.cycles.use_preview_denoising = True
        scene.cycles.preview_denoising_start_sample = 1
        scene.cycles.preview_denoising_use_gpu = True
        layer = bpy.context.view_layer
        layer.samples = 12
        layer.cycles.use_denoising = False
        if os.getenv("CACHE_RESIDENT_CYCLES_GPU"):
            scene.cycles.device = "CPU"
            scene.cycles.preview_denoiser = "OPENIMAGEDENOISE"
            assert bool(resident._device(scene)) == prefs.has_oidn_gpu_devices()
            scene.cycles.preview_denoising_use_gpu = False
            assert resident._device(scene) is None
            scene.cycles.preview_denoising_use_gpu = True
            scene.cycles.preview_denoising_start_sample = 3
            assert resident._device(scene) is None
            with ExitStack() as cleanup:
                resident_worker.cycles_settings(scene, layer, {"size": (80, 48), "aspect": (1, 1), "device": None}, cleanup)
                assert prefs.compute_device_type == "NONE"
                assert not scene.cycles.use_denoising and not scene.cycles.denoising_use_gpu
            prefs.compute_device_type = "CUDA"
            scene.cycles.device = "GPU"
            scene.cycles.preview_denoiser = "AUTO"
            scene.cycles.preview_denoising_start_sample = 1
        with ExitStack() as cleanup:
            device = resident._device(scene)
            resident_worker.cycles_settings(
                scene, layer, {"size": (80, 48), "aspect": (1, 1), "device": device}, cleanup,
            )
            assert scene.cycles.samples == 2 and scene.cycles.adaptive_threshold < 0.024
            assert not scene.cycles.use_adaptive_sampling and scene.cycles.use_denoising
            assert layer.samples == 0 and layer.cycles.use_denoising
        assert scene.cycles.samples == 9 and scene.cycles.adaptive_threshold > 0.14
        assert not scene.cycles.use_denoising and layer.samples == 12 and not layer.cycles.use_denoising
    aov = bpy.context.view_layer.aovs.add()
    aov.name = "Test signal"
    aov.type = "VALUE"
    obj = bpy.data.objects["Cube"]
    mat = bpy.data.materials.new("Resident test signal")
    mat.use_nodes = True
    node = mat.node_tree.nodes.new("ShaderNodeOutputAOV")
    node.aov_name = aov.name
    node.inputs["Value"].default_value = 0.70
    signal = node.inputs["Value"]
    obj.data.materials.clear()
    obj.data.materials.append(mat)
    obj.location.x = -0.85
    obj.keyframe_insert(data_path="location", frame=FIRST_FRAME)
    obj.location.x = 0.85
    obj.keyframe_insert(data_path="location", frame=6)
    scene.frame_set(FIRST_FRAME)
    scene.compositing_node_group = tree = new_tree("Resident proof")
    source = direct_source(tree, scene, bpy.context.view_layer.name)
    tree.links.new(source.outputs["Image"], tree.nodes["Group Output"].inputs[0])
    cache = addon.migrate_pass_cache(tree, [source.outputs["Image"]])
    addon.add_cache_channel(cache, "VALUE")
    tree.links.new(source.outputs[aov.name], cache.inputs[1])
    viewer = tree.nodes.new("CompositorNodeViewer")
    tree.links.new(cache.outputs[1], viewer.inputs["Image"])
    addon.sync_cache_channels(cache)
    cache.resolution_percent = 50
    cache.on_mouse_up = False
    cache.mode = "LIVE"
    schedule(open_first_dialog, 0.3)


def open_first_dialog():
    assert invoke() == {"RUNNING_MODAL"}
    assert not cache.use_resident_renderer and resident._worker is None
    key("ESC")
    schedule(canceled, 0.2)


schedule(setup, 0.5)
