# SPDX-License-Identifier: GPL-3.0-or-later

"""Synchronize node controls across shared compositor render-layer sources."""

from collections import defaultdict
from time import time_ns

import bpy

from . import storage


_FIELDS = ("on_mouse_up", "follow_viewport", "use_resident_renderer")
_ORDER = "frame_cache_setting_order_"
_syncing = False


def _groups(scene=None, cache=None):
    from . import capture

    graphs = [capture.Graph(owner) for owner in bpy.data.scenes if owner.compositing_node_group is not None]
    if scene is not None and cache is not None:
        graph = capture._graph_for(cache, scene)
        if graph.root != scene.compositing_node_group:
            graphs.append(graph)
    node_sources = defaultdict(set)
    for graph in graphs:
        for node in graph.occurrences:
            for source in capture.resolution_sources(node, graph.scene, graph=graph):
                node_sources[node].add(source)
    yield from _components(node_sources)


def _components(node_sources):
    sources = defaultdict(set)
    for node, inputs in node_sources.items():
        for source in inputs:
            sources[source].add(node)
    unvisited = set(node_sources)
    visited_sources = set()
    while unvisited:
        component = set()
        pending = [unvisited.pop()]
        while pending:
            node = pending.pop()
            component.add(node)
            for source in node_sources[node] - visited_sources:
                visited_sources.add(source)
                added = sources[source] & unvisited
                unvisited.difference_update(added)
                pending.extend(added)
        yield component, node_sources


def members(cache, scene):
    return next((group for group, _sources in _groups(scene, cache) if cache in group), {cache})


def _ratio_groups(group, sources):
    from .capture import different_resolutions

    # A hidden main slider must not link otherwise independent groups.
    visible = {node: sources[node] for node in group
               if not different_resolutions(scene for scene, layer in sources[node])}
    for nodes, _ in _components(visible):
        yield nodes


def _set(group, field, value, order, *, explicit=False):
    global _syncing
    _syncing = True
    try:
        for node in group:
            if getattr(node, field) != value or (explicit and not node.is_property_set(field)):
                setattr(node, field, value)
            if order and node.get(_ORDER + field) != order:
                node[_ORDER + field] = order
    finally:
        _syncing = False


def edited(cache, context, field):
    if not _syncing and not storage.is_internal():
        group = members(cache, context.scene)
        _set(group, field, getattr(cache, field), f"{time_ns():020d}", explicit=True)


def edit_percent(cache, context):
    if storage.is_internal():
        return False
    if _syncing:
        return True
    for group, sources in _groups(context.scene, cache):
        if cache in group:
            targets = next((nodes for nodes in _ratio_groups(group, sources) if cache in nodes), None)
            if not targets:
                return False
            break
    else:
        targets = {cache}
    _set(targets, "resolution_percent", cache.resolution_percent, f"{time_ns():020d}", explicit=True)
    return True


def _merge(group, field):
    prop = _ORDER + field
    source = max(group, key=lambda node: (
        node.get(prop, ""), node.is_property_set(field), node.id_data.name_full, node.name,
    ))
    _set(group, field, getattr(source, field), source.get(prop, ""), explicit=source.is_property_set(field))


def reconcile():
    """Merge settings when graph links change or a saved file is opened."""
    from . import capture, resident

    for group, sources in _groups():
        for nodes in _ratio_groups(group, sources):
            if not any(node.is_property_set("resolution_percent") for node in nodes):
                percentages = {capture.scene_resolution(scene) for node in nodes for scene, _layer in sources[node]}
                if len(percentages) > 1:
                    _set(nodes, "resolution_percent", min(percentages), "")
                elif 100 not in percentages:
                    # Materializing the existing legacy value does not change the sampled pixels.
                    with storage.internal():
                        _set(nodes, "resolution_percent", min(percentages), "")
            elif len(nodes) > 1:
                _merge(nodes, "resolution_percent")
        if len(group) < 2:
            continue
        for field in _FIELDS:
            _merge(group, field)
        live = {node for node in group if node.mode == "LIVE"}
        approved = {node for node in live if resident.active(node)}
        if approved and approved != live:
            for node in approved:
                resident.forget(node)
                storage.clear_viewport(node)
