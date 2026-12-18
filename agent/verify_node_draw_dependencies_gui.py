# SPDX-License-Identifier: GPL-3.0-or-later

"""Check same-region dependency sharing and immediate updates in real node layouts."""

from collections import Counter
from pathlib import Path
from statistics import median
import sys
from time import perf_counter
import traceback

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, new_tree

capture, dependency, storage, ui = addon.capture, addon.dependency, addon.storage, addon.ui
bpy.context.preferences.view.show_splash = False
probe = None
inside_layout = False


def stop():
    bpy.ops.wm.quit_blender()


def schedule(action, delay=0.3):
    def run():
        try:
            action()
        except Exception:
            traceback.print_exc()
            stop()
        return None
    bpy.app.timers.register(run, first_interval=delay)


def install_probes():
    old_graph = capture.Graph
    old_scopes = dependency.scopes
    old_sources = capture.resolution_sources
    old_upstream = storage.upstream_status
    old_draw = ui.draw_cache_settings

    def graph(*args, **kwargs):
        if inside_layout:
            probe["counts"]["graph"] += 1
        return old_graph(*args, **kwargs)

    def scopes(*args, **kwargs):
        if inside_layout:
            probe["counts"]["scopes"] += 1
        return old_scopes(*args, **kwargs)

    def sources(cache, *args, **kwargs):
        result = old_sources(cache, *args, **kwargs)
        if inside_layout:
            probe["sources"][cache.name] = tuple((scene.name, layer.name) for scene, layer in result)
        return result

    def upstream(cache, *args, **kwargs):
        result = old_upstream(cache, *args, **kwargs)
        if inside_layout:
            probe["upstream"][cache.name] = result
        return result

    def draw(cache, context, layout):
        global inside_layout
        if probe is None or context.area != probe["area"]:
            return old_draw(cache, context, layout)
        saved = ui._draw_dependencies
        if not probe["shared"]:
            ui._draw_dependencies = None
        inside_layout = True
        started = perf_counter()
        try:
            old_draw(cache, context, layout)
        finally:
            probe["seconds"] += perf_counter() - started
            inside_layout = False
            ui._draw_dependencies = saved

    capture.Graph = graph
    dependency.scopes = scopes
    capture.resolution_sources = sources
    storage.upstream_status = upstream
    ui.draw_cache_settings = draw


def measure(area, shared=True):
    global probe
    probe = {
        "area": area, "shared": shared, "counts": Counter(), "seconds": 0.0,
        "sources": {}, "upstream": {},
    }
    try:
        area.tag_redraw()
        bpy.ops.wm.redraw_timer(type="DRAW_WIN_SWAP", iterations=1)
        assert ui._draw_dependencies is None, "Redraw left a live dependency snapshot"
        return probe
    finally:
        probe = None


def seed(cache, frame):
    key = cache.inputs[0].identifier
    bucket = storage._scene_bucket(cache, scene, create=True)
    storage._put(bucket, frame, storage.CacheRecord({key: image}, True, True, frame))


def setup():
    global scene, other, tree, source, alternative, leader, follower, viewport, second, detached, image
    scene = bpy.context.scene
    other = bpy.data.scenes.new("Other Resolution Source")
    scene.render.resolution_x = scene.render.resolution_y = 32
    other.render.resolution_x = other.render.resolution_y = 32
    scene.compositing_node_group = tree = new_tree("Layout sharing test")
    source = direct_source(tree, scene, scene.view_layers[0].name)
    alternative = direct_source(tree, other, other.view_layers[0].name)
    source.location = (-280, 230)
    alternative.location = (-280, -120)
    preceding = source.outputs["Image"]
    for index in range(5):
        invert = tree.nodes.new("CompositorNodeInvert")
        invert.location = (-180 - index * 40, 550)
        tree.links.new(preceding, invert.inputs["Color"])
        preceding = invert.outputs[0]

    scene.frame_set(6)
    image = bpy.data.images.new("Synthetic packed frame", 2, 2)
    image.pack()
    image["cache_domain_restored"] = True
    caches = []
    for index in range(24):
        cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
        cache.name = f"Featured cache {index}"
        cache.location = (270 * (index % 6), -390 * (index // 6))
        tree.links.new(preceding, cache.inputs[0])
        cache.mode = "MANUAL"
        for frame in range(1, 241, 2):
            seed(cache, frame)
        caches.append(cache)
    leader, follower = caches[:2]
    for follower_index in range(1, len(caches), 4):
        tree.links.new(caches[follower_index - 1].outputs[0], caches[follower_index].inputs[0])
    detached = new_tree("Separate pinned compositor")
    detached_source = direct_source(detached, other, other.view_layers[0].name)
    node = detached.nodes.new(addon.PASS_CACHE_NODE_ID)
    node.name = "Detached cache"
    detached.links.new(detached_source.outputs["Image"], node.inputs[0])
    node.mode = "MANUAL"

    viewport = next(area for area in bpy.context.screen.areas if area.type == "VIEW_3D")
    second = next(area for area in bpy.context.screen.areas if area.type == "PROPERTIES")
    viewport.ui_type = "CompositorNodeTree"
    viewport.spaces.active.path.start(tree)
    viewport.spaces.active.overlay.show_previews = False
    second.ui_type = "CompositorNodeTree"
    second.spaces.active.pin = True
    second.spaces.active.path.start(detached)
    install_probes()
    schedule(zoom)


def zoom():
    region = next(region for region in viewport.regions if region.type == "WINDOW")
    with bpy.context.temp_override(area=viewport, region=region):
        bpy.ops.node.view_all()
    schedule(validate)


def validate():
    baseline, shared = measure(viewport, False), measure(viewport)
    assert len(shared["sources"]) == 24, shared["sources"]
    assert baseline["sources"] == shared["sources"]
    assert baseline["upstream"] == shared["upstream"]
    assert baseline["counts"] == {"graph": 24, "scopes": 24}, baseline["counts"]
    assert shared["counts"] == {"graph": 1, "scopes": 1}, shared["counts"]
    assert shared["upstream"][follower.name][1]["source"] == 5
    baseline_ms, shared_ms = [], []
    for _ in range(9):
        baseline_ms.append(measure(viewport, False)["seconds"] * 1000)
        shared_ms.append(measure(viewport)["seconds"] * 1000)
    print("NODE_DRAW_24_NODES_LAYOUT_MS", round(median(baseline_ms), 3),
          round(median(shared_ms), 3), flush=True)

    before = measure(second)
    assert before["sources"] == {"Detached cache": ((other.name, other.view_layers[0].name),)}
    assert ui._draw_dependencies is None
    tree.links.new(alternative.outputs["Image"], leader.inputs[0])
    after = measure(viewport)
    assert after["sources"][leader.name] == after["sources"][follower.name] == before["sources"]["Detached cache"]
    with storage.internal():
        seed(leader, 6)
    assert measure(viewport)["upstream"][follower.name] == ("", {})
    tree.links.new(source.outputs["Image"], follower.inputs[0])
    after = measure(viewport)
    assert after["sources"][follower.name] == ((scene.name, scene.view_layers[0].name),)
    assert after["upstream"][follower.name] == ("", {})
    follow = measure(second)
    assert follow["sources"] == before["sources"] and follow["upstream"] == before["upstream"]
    print("NODE_DRAW_SHARED_SCOPES_IMMEDIATE_REWIRING_AND_REGION_ISOLATION_OK", flush=True)
    stop()


schedule(setup, 0.7)
bpy.app.timers.register(stop, first_interval=35)
