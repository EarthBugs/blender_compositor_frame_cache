# SPDX-License-Identifier: GPL-3.0-or-later

"""Compare v1.2.4 to the working implementation with real Blender update events."""

import argparse
from array import array
import hashlib
import importlib
import json
from pathlib import Path
from statistics import median
import sys
from tempfile import TemporaryDirectory
from time import perf_counter
from zipfile import ZipFile

import bpy


def arguments():
    parser = argparse.ArgumentParser()
    parser.add_argument("--zip", type=Path, help="Compare against a released extension ZIP")
    parser.add_argument("--objects", type=int, default=600)
    parser.add_argument("--caches", type=int, default=24)
    parser.add_argument("--frames", type=int, default=120)
    parser.add_argument("--depth", type=int, default=5)
    parser.add_argument("--events", type=int, default=18)
    parser.add_argument("--strict", action="store_true", help="Require the preview invalidation contract")
    return parser.parse_args(sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else [])


def load_addon(options, folder):
    sys.dont_write_bytecode = True
    if options.zip:
        sys.path.insert(0, str(folder))
        package = folder / "release"
        package.mkdir()
        with ZipFile(options.zip) as archive:
            archive.extractall(package)
        version = hashlib.sha256(options.zip.read_bytes()).hexdigest()[:16]
        module = importlib.import_module("release")
    else:
        sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
        version = "working source"
        module = importlib.import_module("extension")
    module.register()
    return module, version


def scene_setup(addon, options):
    owner = bpy.context.scene
    owner.render.resolution_x = owner.render.resolution_y = 64
    source = bpy.data.scenes.new("Separate render source")
    source.render.resolution_x = source.render.resolution_y = 64
    mesh = bpy.data.meshes.new("Shared synthetic triangle")
    mesh.from_pydata([(-1, -1, 0), (1, -1, 0), (0, 1, 0)], (), [(0, 1, 2)])
    material = bpy.data.materials.new("Cache source material")
    if material.node_tree is None:
        material.use_nodes = True
    mesh.materials.append(material)
    shader = bpy.data.node_groups.new("Nested shader used by another scene", "ShaderNodeTree")
    shader.interface.new_socket(name="Color", in_out="OUTPUT", socket_type="NodeSocketColor")
    rgb = shader.nodes.new("ShaderNodeRGB")
    output = shader.nodes.new("NodeGroupOutput")
    shader.links.new(rgb.outputs[0], output.inputs[0])
    group_node = material.node_tree.nodes.new("ShaderNodeGroup")
    group_node.node_tree = shader
    bsdf = next(node for node in material.node_tree.nodes if node.bl_idname == "ShaderNodeBsdfPrincipled")
    material.node_tree.links.new(group_node.outputs[0], bsdf.inputs["Base Color"])
    collection = bpy.data.collections.new("Source geometry")
    source.collection.children.link(collection)
    for index in range(options.objects):
        obj = bpy.data.objects.new(f"Source object {index}", mesh)
        collection.objects.link(obj)
    material_object = obj
    tree = bpy.data.node_groups.new("Cache performance graph", "CompositorNodeTree")
    owner.compositing_node_group = tree
    render_layers = tree.nodes.new("CompositorNodeRLayers")
    render_layers.scene = source
    render_layers.layer = source.view_layers[0].name
    socket = next(out for out in render_layers.outputs if out.identifier == "Image")
    for _ in range(options.depth):
        node = tree.nodes.new("CompositorNodeInvert")
        tree.links.new(socket, node.inputs["Color"])
        socket = node.outputs[0]
    image = bpy.data.images.new("Shared packed frame", 2, 2, alpha=True)
    image.pixels.foreach_set(array("f", [0.25, 0.5, 0.75, 1] * 4))
    image.pack()
    assert image.packed_file
    image["cache_domain_restored"] = True
    caches = []
    for index in range(options.caches):
        cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        tree.links.new(socket, cache.inputs[0])
        cache.mode = "MANUAL"
        bucket = addon.storage._scene_bucket(cache, owner, create=True)
        for frame in range(1, options.frames + 1):
            channel = cache.inputs[0].identifier
            record = addon.storage.CacheRecord({channel: image}, True, True, index * options.frames + frame)
            addon.storage._put(bucket, frame, record)
        caches.append(cache)
    return owner, source, caches, rgb, material_object


def run(addon, options, version):
    storage = addon.storage
    owner, source, caches, rgb, material_object = scene_setup(addon, options)
    window = bpy.context.window
    main_object = bpy.data.objects["Cube"]
    # Benchmark plugin wall time separately from Blender's evaluator.
    timings = []
    for handlers, callback in storage._HANDLERS:
        if callback.__name__ not in ("_frame_post", "_depsgraph_post"):
            continue

        def timed(*args, callback=callback):
            started = perf_counter()
            callback(*args)
            timings.append(perf_counter() - started)

        handlers[handlers.index(callback)] = timed

    def valid_count():
        return sum(len(storage.frames(cache, owner, valid_only=True)) for cache in caches)

    def measure(label, change, *, flush=True):
        durations = []
        end_to_end = []
        for step in range(options.events):
            timings.clear()
            started = perf_counter()
            change(step)
            if flush:
                bpy.context.view_layer.update()
            end_to_end.append(1000 * (perf_counter() - started))
            durations.append(1000 * sum(timings))
        print(json.dumps({
            "version": version, "operation": label, "valid_frames": valid_count(),
            "handler_ms_median": round(median(durations), 3), "handler_ms_max": round(max(durations), 3),
            "update_ms_median": round(median(end_to_end), 3), "events": options.events,
        }), flush=True)

    # Flush fixture construction before measuring edits.
    window.scene = owner
    bpy.context.view_layer.update()
    measure("unrelated object move", lambda step: setattr(main_object.location, "x", step * 0.01))
    full = options.caches * options.frames
    assert valid_count() == full
    measure("frame navigation", lambda step: owner.frame_set(2 + step % (options.frames - 1)), flush=False)
    assert valid_count() == full
    first = caches[0]
    shared_images = storage.records(first, owner)[1].images
    measure("publish existing frame", lambda step: storage.store(
        first, owner, 1 + step % options.frames, shared_images, full_resolution=True,
    ), flush=False)
    assert valid_count() == full

    window.scene = source
    bpy.context.view_layer.update()

    def select(step):
        material_object.select_set(bool(step % 2))
        bpy.context.view_layer.objects.active = material_object if step % 2 else None

    measure("select and deselect source object", select)
    if options.strict:
        assert valid_count() == full, "Selection invalidated a cache frame"
    for cache in caches:
        for record in storage._scene_bucket(cache, owner).values():
            record["valid"] = True

    def layout(step):
        rgb.select = bool(step % 2)
        rgb.id_data.nodes.active = rgb if step % 2 else None
        rgb.location.x = step * 8

    measure("select and move shader nodes", layout)
    if options.strict:
        assert valid_count() == full, "Shader node layout invalidated a cache frame"
    for cache in caches:
        for record in storage._scene_bucket(cache, owner).values():
            record["valid"] = True
    measure("nested material edit", lambda step: setattr(
        rgb.outputs[0], "default_value", (0.09 + step * 0.01, 0.25, 0.5, 1.0),
    ))
    assert valid_count() == 0, "A material edit in the render source scene was missed"
    if options.strict:
        cache = caches[0]
        images = storage.records(cache, owner)[1].images
        storage.store(cache, owner, 1, images)
        window.scene = owner
        bpy.context.view_layer.update()
        tree = owner.compositing_node_group
        tree.nodes.active = cache
        cache.select = True
        cache.location.x += 10
        viewport = next(area.spaces.active for area in window.screen.areas if area.type == "VIEW_3D")
        viewport.region_3d.view_distance += 0.25
        bpy.context.view_layer.update()
        assert storage.has_valid_frame(cache, owner, 1), "Compositor selection, layout or viewport navigation refreshed"
        window.scene = source
        bpy.context.view_layer.update()
        material_object.location.y += 0.05
        bpy.context.view_layer.update()
        assert not storage.has_valid_frame(cache, owner, 1), "Source object transform did not invalidate"
        storage.store(cache, owner, 1, images)
        rgb.location.y += 24
        rgb.outputs[0].default_value = (0.72, 0.25, 0.5, 1.0)
        bpy.context.view_layer.update()
        assert not storage.has_valid_frame(cache, owner, 1), "Layout masked a simultaneous color value edit"
        storage.store(cache, owner, 1, images)
        source.view_layers[0].layer_collection.children[0].exclude = True
        bpy.context.view_layer.update()
        assert not storage.has_valid_frame(cache, owner, 1), "Source layer exclusion did not invalidate"
        print("PREVIEW_EDIT_SCOPE_CORRECTNESS_OK", flush=True)
    print("CACHE_PERFORMANCE_BENCHMARK_PASSED", flush=True)


options = arguments()
if min(options.objects, options.caches, options.events) < 1 or options.frames < 2 or options.depth < 0:
    raise ValueError("Counts must be positive, with at least two frames and non-negative depth")
with TemporaryDirectory(prefix="compositor-cache-benchmark-") as temporary:
    addon, version = load_addon(options, Path(temporary))
    run(addon, options, version)
