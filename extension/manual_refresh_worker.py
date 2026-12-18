# SPDX-License-Identifier: GPL-3.0-or-later

"""Render offline cache requests in an isolated Blender snapshot."""

import importlib.util
import json
from pathlib import Path
import sys
from threading import Thread
from time import sleep
import traceback
from types import SimpleNamespace

import bpy
import numpy as np


def cache_node(scene, entry):
    tree = scene.compositing_node_group if entry["scene_tree"] else bpy.data.node_groups[entry["tree"]]
    return tree.nodes[entry["node"]]


def live_results(folder, scene, options, capture, storage, export_images):
    # The editor applies its own cache budget when accepting the returned images.
    # Keep each finished result available to export, including shared inputs.
    storage._limit = lambda: sys.maxsize
    for entry in options["resident_inputs"]:
        cache = cache_node(scene, entry)
        images = {}
        for channel, spec in entry["images"].items():
            width, height = spec["size"]
            image = bpy.data.images.new("Cached Preview Input", width, height, alpha=True, float_buffer=True,
                                        is_data=spec["is_data"])
            image.alpha_mode = spec["alpha_mode"]
            for key, value in spec["properties"].items():
                image[key] = value
            image.pixels.foreach_set(np.load(folder / spec["file"], allow_pickle=False))
            image.update()
            images[channel] = image
        storage.store_resident(cache, scene, entry["frame"], entry["subframe"], images)

    graph = capture.Graph(scene)
    requests = []
    for entry in options["live_requests"]:
        cache = cache_node(scene, entry)
        cache_graph = graph if cache in graph.occurrences else capture._graph_for(cache, scene)
        viewport = domain = None
        if data := entry["domain"]:
            data["sample_size"] = tuple(data["sample_size"])
            data["clip"] = tuple(data["clip"])
            for field in ("view", "projection"):
                data[field] = tuple(tuple(row) for row in data[field])
            domain = capture.viewport_domain.Domain(**data)
            viewport = SimpleNamespace(camera=bpy.data.objects.get(domain.camera_name) if domain.camera_name else None,
                                       signature=())
        requests.append(capture.Request(cache, cache_graph, entry["frame"], entry["subframe"],
                                        viewport=viewport, channels=frozenset(entry["channels"]), domain=domain))
    results = capture._capture_and_store(requests, continue_on_error=True)
    entries, exported = [], set()
    indices = {req.cache: index for index, req in enumerate(requests)}
    for cache, (plan, images) in results.items():
        record = None if plan.viewport_domains else storage._saved_frame(cache, scene, plan.request.frame)
        entries.append({"index": indices[cache], "images": {key: image.name for key, image in images.items()},
                        "full_resolution": bool(record and record.full_resolution)})
        exported.update(images.values())
    for cache in indices.keys() - results.keys():
        entries.append({"index": indices[cache],
                        "error": capture.capture_error(cache) or "The live cache could not be captured"})
    return {"live_results": entries, "files": export_images(folder, exported)}


def range_results(folder, scene, cache, frames, capture, storage, export_images):
    # Publish one complete frame at a time. The editor acknowledges after packing
    # the EXRs, keeping disk usage bounded even when the editor is busy.
    # Apply the budget only in the editor. Evicting an upstream Manual input
    # here could silently change later frames in this snapshot.
    storage._limit = lambda: sys.maxsize
    ready = folder / "ready.json"
    pending = folder / "pending.json"
    for frame in frames:
        with storage.internal():
            scene.frame_set(frame)
            request = capture.Request(cache, capture._graph_for(cache, scene), frame)
            _, images = capture._capture_and_store((request,))[cache]
            record = storage._saved_frame(cache, scene, frame)
            result = {"frame": frame, "images": {k: v.name for k, v in images.items()},
                      "full_resolution": record.full_resolution,
                      "files": export_images(folder, set(images.values()))}
            storage._evict(((cache, scene, frame, record),))
            pending.write_text(json.dumps(result), encoding="utf-8")
            pending.replace(ready)
            while ready.exists():
                sleep(0.02)
    return {"finished": True}


def main(folder, parent):
    root = Path(__file__).parent
    spec = importlib.util.spec_from_file_location(
        "_manual_cache_worker", root / "__init__.py", submodule_search_locations=[str(root)],
    )
    addon = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = addon
    spec.loader.exec_module(addon)
    from _manual_cache_worker import capture, storage
    from _manual_cache_worker.capture_process import export_images
    from _manual_cache_worker.resident_worker import enforce_parent_lifetime

    Thread(target=enforce_parent_lifetime, args=(parent,), daemon=True).start()
    addon.register()
    options = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    storage._limit = lambda: options["limit"]
    if device := options["devices"]:
        prefs = bpy.context.preferences.addons["cycles"].preferences
        prefs.compute_device_type = device["backend"]
        prefs.refresh_devices()
        for item in prefs.devices:
            item.use = item.id in device["ids"]
    if bpy.ops.wm.open_mainfile(filepath=str(folder / "snapshot.blend"), load_ui=False, use_scripts=False) != {"FINISHED"}:
        raise RuntimeError("Could not open the isolated preview copy")
    scene = bpy.data.scenes[options["scene"]]
    if "live_requests" in options:
        return live_results(folder, scene, options, capture, storage, export_images)
    cache = cache_node(scene, options)
    if "frames" in options:
        return range_results(folder, scene, cache, options["frames"], capture, storage, export_images)
    frame, subframe = options["frame"], options["subframe"]
    if (scene.frame_current, scene.frame_subframe) != (frame, subframe):
        scene.frame_set(frame, subframe=subframe)
    graph = capture._graph_for(cache, scene)
    request = capture.Request(cache, graph, frame, subframe)
    _, images = capture._capture_and_store((request,))[cache]
    record = storage._saved_frame(cache, scene, frame)
    exported = set(images.values())
    result = {"images": {key: image.name for key, image in images.items()},
              "full_resolution": record.full_resolution}
    if options.get("exr_results"):
        result["files"] = export_images(folder, exported)
    else:
        # A previous version can still be active in an editor after installation.
        bpy.data.libraries.write(str(folder / "result.blend"), exported)
    return result


if __name__ == "__main__":
    index = sys.argv.index("--") + 1
    folder = Path(sys.argv[index])
    try:
        result = main(folder, int(sys.argv[index + 1]))
    except Exception as error:
        traceback.print_exc()
        result = {"error": str(error)}
    (folder / "response.json").write_text(json.dumps(result), encoding="utf-8")
