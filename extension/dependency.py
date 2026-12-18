# SPDX-License-Identifier: GPL-3.0-or-later

"""Semantic compositor dependencies used when an edit may stale cached frames."""

from collections import defaultdict
from time import monotonic
from typing import NamedTuple

import bpy


_PASS = "CompositorNodeRenderPassCache"
_VOLUME = "CompositorNodeVolumeCache"
_NODE_UI = {
    "type", "bl_idname", "bl_label", "bl_description", "bl_icon",
    "bl_static_type", "bl_width_default", "bl_width_min", "bl_width_max",
    "bl_height_default", "bl_height_min", "bl_height_max", "bl_translation_context",
    "name", "label", "location", "location_absolute", "width", "height",
    "dimensions", "select", "parent", "color", "color_tag", "use_custom_color",
    "show_options", "show_preview", "show_texture", "hide",
}
_STATIC_SHADER_NODES = {
    "NodeFrame", "NodeGroupInput", "NodeGroupOutput", "NodeReroute", "ShaderNodeGroup",
    "ShaderNodeRGB", "ShaderNodeValue", "ShaderNodeMath", "ShaderNodeVectorMath",
    "ShaderNodeMix", "ShaderNodeMixRGB", "ShaderNodeBsdfPrincipled", "ShaderNodeBsdfDiffuse",
    "ShaderNodeBsdfTransparent", "ShaderNodeBackground", "ShaderNodeEmission",
    "ShaderNodeOutputMaterial", "ShaderNodeOutputWorld",
}
_shader_states = {}
_asset_states = {}
_shader_owners = defaultdict(set)
_tracked_sources = set()
_shader_prune_after = 0.0


class Scope(NamedTuple):
    graph: frozenset
    sources: frozenset
    ids: frozenset
    cutoffs: frozenset


def _value(item):
    if isinstance(item, bpy.types.ID):
        return item
    if isinstance(item, (int, float, str, bool)) or item is None:
        return item
    if type(item).__name__ in {"bpy_prop_array", "Vector", "Color", "Euler", "Quaternion", "set"}:
        return tuple(item) if not isinstance(item, set) else tuple(sorted(item))
    return None


def _properties(item, excluded=()):
    if isinstance(item, bpy.types.CompositorNodeImage):
        image = item.image
        excluded = set(excluded)
        if image is None or image.type != "MULTILAYER":
            excluded.add("layer")
        if image is None or not image.is_multiview:
            excluded.add("view")
    values = []
    for prop in item.bl_rna.properties:
        name = prop.identifier
        if prop.is_readonly or name in excluded or name.startswith("bl_"):
            continue
        value = _value(getattr(item, name, None))
        if value is not None:
            values.append((name, value))
    return tuple(values)


def _socket(sockets, identifier):
    return next((socket for socket in sockets if socket.identifier == identifier), None)


def _walk(scene, cache, path, incoming, properties_for, channel=None):
    graph, sources, ids, cutoffs, visited = set(), set(), set(), set(), set()

    def read_input(socket, parents):
        if socket is None:
            return
        graph.add((socket.node, parents, socket.identifier, _value(getattr(socket, "default_value", None))))
        for link in incoming(socket):
            graph.add((link.from_node, link.from_socket.identifier, socket.node, socket.identifier, parents,
                       link.multi_input_sort_id if socket.is_multi_input else 0))
            read_output(link.from_socket, parents)

    def read_output(socket, parents):
        node = socket.node
        key = (node, socket.identifier, parents)
        if key in visited:
            return
        visited.add(key)
        kind = node.bl_idname
        if kind in (_PASS, _VOLUME):
            mode = node.mode if kind == _PASS else "MANUAL"
            through_live = mode == "LIVE" and cache.mode != "LIVE"
            if not through_live:
                cutoffs.add(node)
            graph.add((key, mode, node.mute))
            if mode == "BYPASS" or node.mute or through_live:
                playback = next((item for item in node.playback_nodes()
                                 if item["cache_output"] == socket.identifier), None)
                if playback:
                    read_input(_socket(node.inputs, playback["cache_input"]), parents)
            return
        properties = properties_for(node)
        graph.add((key, properties, socket.enabled))
        ids.update(value for _, value in properties if isinstance(value, bpy.types.ID))
        if node.bl_idname == "CompositorNodeRLayers":
            source = node.scene or scene
            layer = source.view_layers.get(node.layer)
            if layer:
                sources.add((source, layer.name))
            return
        if kind == "NodeGroupInput" and parents:
            read_input(_socket(parents[-1].inputs, socket.identifier), parents[:-1])
        elif kind == "CompositorNodeGroup" and node.node_tree and not node.mute:
            active = next((item for item in node.node_tree.nodes
                           if item.bl_idname == "NodeGroupOutput" and item.is_active_output), None)
            if active:
                read_input(_socket(active.inputs, socket.identifier), parents + (node,))
        else:
            graph.add((key, _value(getattr(socket, "default_value", None))))
            for inlet in node.inputs:
                if inlet.enabled:
                    read_input(inlet, parents)

    for socket in cache.inputs:
        if channel is None or socket.identifier == channel:
            read_input(socket, path)
    return Scope(frozenset(graph), frozenset(sources), frozenset(ids), frozenset(cutoffs))


def scopes(scene, channel=None):
    all_scopes = {}
    links_by_tree = {}
    properties = {}

    def incoming(socket):
        tree = socket.id_data
        if tree not in links_by_tree:
            links = defaultdict(list)
            for link in tree.links:
                if link.is_valid and not link.is_muted:
                    links[link.to_socket].append(link)
            links_by_tree[tree] = links
        return links_by_tree[tree].get(socket, ())

    def properties_for(node):
        if node not in properties:
            properties[node] = _properties(node, _NODE_UI)
        return properties[node]

    def visit(tree, path=(), trees=()):
        if tree is None or tree in trees:
            return
        for node in tree.nodes:
            if node.bl_idname == _PASS and (channel is None or channel[0] == node):
                scope = _walk(scene, node, path, incoming, properties_for, channel[1] if channel else None)
                if node in all_scopes:
                    scope = Scope(*(left | right for left, right in zip(all_scopes[node], scope, strict=True)))
                all_scopes[node] = scope
            elif node.bl_idname == "CompositorNodeGroup":
                visit(node.node_tree, path + (node,), trees + (tree,))

    visit(scene.compositing_node_group)
    return all_scopes


def _collections(layer):
    pending = [layer.layer_collection]
    while pending:
        collection = pending.pop()
        yield collection
        pending.extend(collection.children)


def _shader_state(tree):
    """Compare plain static shaders. Unknown node-specific state stays conservative."""
    if tree.animation_data or any(node.bl_idname not in _STATIC_SHADER_NODES for node in tree.nodes):
        return None
    values = tuple((
        node, _properties(node, _NODE_UI),
        tuple((socket.identifier, socket.enabled, _value(getattr(socket, "default_value", None)))
              for socket in (*node.inputs, *node.outputs)),
    ) for node in tree.nodes)
    links = tuple((link.from_socket, link.to_socket, link.is_muted, link.is_valid) for link in tree.links)
    interface = tuple(
        (item.identifier, item.in_out, item.socket_type, _value(getattr(item, "default_value", None)))
        for item in tree.interface.items_tree if item.item_type == "SOCKET"
    )
    layout = tuple((node, tuple(node.location), node.select, node.hide, node.label, node.width)
                   for node in tree.nodes)
    return (values, links, interface), (tree.nodes.active, layout)


def _asset_state(asset):
    # Changes to shader datablock presentation fields are not material colors.
    return _properties(asset, {"name", "name_full", "tag", "use_fake_user", "use_extra_user"})


def _remember_shader_asset(asset):
    _asset_states[asset] = _asset_state(asset)
    pending = [asset.node_tree] if asset.node_tree else []
    seen = set()
    while pending:
        tree = pending.pop()
        if tree in seen:
            continue
        seen.add(tree)
        _shader_owners[tree].add(asset)
        _shader_states[tree] = _shader_state(tree)
        pending.extend(node.node_tree for node in tree.nodes
                       if node.bl_idname == "ShaderNodeGroup" and node.node_tree)


def track_shader_sources(sources):
    """Seed layout comparisons once for each source used by an observed cache."""
    for source in sources - _tracked_sources:
        scene, name = source
        layer = scene.view_layers.get(name)
        if layer is None:
            continue
        _tracked_sources.add(source)
        assets = {slot.material for obj in layer.objects for slot in obj.material_slots if slot.material}
        if scene.world:
            assets.add(scene.world)
        for asset in assets - _asset_states.keys():
            _remember_shader_asset(asset)


def reset_shader_tracking():
    global _shader_prune_after

    _shader_states.clear()
    _asset_states.clear()
    _shader_owners.clear()
    _tracked_sources.clear()
    _shader_prune_after = 0.0


def _id_alive(item):
    try:
        return bool(item.as_pointer())
    except ReferenceError:
        return False


def prune_shader_tracking():
    """Drop snapshots of datablocks that Blender removed from the file."""
    global _shader_prune_after, _asset_states, _shader_states, _shader_owners, _tracked_sources

    now = monotonic()
    if now < _shader_prune_after:
        return
    _shader_prune_after = now + 2.0
    # Blender invalidates the RNA wrappers and can change their hashes.
    # Rebuild these tables using the surviving keys.
    _asset_states = {asset: state for asset, state in _asset_states.items() if _id_alive(asset)}
    _shader_states = {tree: state for tree, state in _shader_states.items() if _id_alive(tree)}
    _shader_owners = defaultdict(set, {
        tree: {asset for asset in owners if asset in _asset_states}
        for tree, owners in _shader_owners.items() if _id_alive(tree)
    })
    _tracked_sources = {
        (scene, layer) for scene, layer in _tracked_sources if _id_alive(scene) and layer in scene.view_layers
    }


def _layout_only_ids(updates):
    trees = {event.id.original for event in updates if isinstance(event.id.original, bpy.types.ShaderNodeTree)}
    observed_assets = {
        event.id.original for event in updates if isinstance(event.id.original, (bpy.types.Material, bpy.types.World))
    }
    if not trees:
        for asset in observed_assets:
            _remember_shader_asset(asset)
        return set()
    before = {tree: _shader_states.get(tree) for tree in trees}
    after = {tree: _shader_state(tree) for tree in trees}
    _shader_states.update(after)
    unchanged_assets = {asset for asset in observed_assets
                        if not asset.animation_data and _asset_states.get(asset) == _asset_state(asset)}
    for asset in observed_assets:
        _remember_shader_asset(asset)
    if any(not before[tree] or not after[tree] or before[tree][0] != after[tree][0] for tree in trees):
        return set()
    if not any(before[tree][1] != after[tree][1] for tree in trees):
        return set()
    owners = {asset for tree in trees for asset in _shader_owners[tree]}
    if observed_assets - (owners & unchanged_assets):
        return set()

    ignored = trees | observed_assets
    for event in updates:
        item = event.id.original
        if event.is_updated_transform or event.is_updated_geometry or not event.is_updated_shading:
            continue
        if isinstance(item, bpy.types.Object):
            materials = {slot.material for slot in item.material_slots if slot.material}
        elif isinstance(item, bpy.types.Mesh):
            materials = set(item.materials) - {None}
        else:
            continue
        # A single known material and shading-only propagation cannot mask a
        # transform, deformation, or a change between polygon materials.
        if len(materials) == 1 and materials <= observed_assets:
            ignored.add(item)
    return ignored - {event.id.original for event in updates
                      if event.is_updated_transform or event.is_updated_geometry}


def source_settings(scope, memo=None):
    if memo is None:
        memo = {}
    for source in scope.sources:
        if source in memo:
            continue
        scene, name = source
        layer = scene.view_layers.get(name)
        memo[source] = None if layer is None else (
            scene, name, scene.camera, scene.world,
            _properties(scene.render, {"filepath", "use_file_extension"}),
            # This add-on property is handled by the cache resolution setter.
            # Including it would invalidate the new frame again on a delayed notification.
            _properties(layer, {"compositor_cache_resolution_percentage", "compositor_cache_keep_resolution"}),
            tuple((aov.name, aov.type, aov.is_valid) for aov in layer.aovs),
            _properties(getattr(layer, "eevee", layer)),
            _properties(getattr(scene, "eevee", scene)),
            _properties(getattr(scene, "cycles", scene)),
            tuple((item.collection, item.exclude, item.holdout, item.indirect_only, item.hide_viewport,
                   item.collection.hide_render, item.collection.hide_viewport) for item in _collections(layer)),
        )
    return frozenset(memo[source] for source in scope.sources if memo[source] is not None)


class UpdateSearch:
    """Share the source check among caches only for the current notification."""

    def __init__(self, updates):
        self.ids = set()
        self.objects = set()
        self.sources = {}
        ignored = _layout_only_ids(updates)
        for update in updates:
            item = update.id.original
            if item in ignored:
                continue
            if isinstance(item, bpy.types.Scene):
                # Blender uses the same Scene tag for selection and settings.
                # Compare the semantic settings separately for source scenes.
                continue
            if isinstance(item, bpy.types.Object):
                if not (update.is_updated_transform or update.is_updated_geometry or update.is_updated_shading):
                    continue
                self.objects.add(item)
            self.ids.add(item)
        self.other = self.ids - self.objects
        self.animation = any(isinstance(item, bpy.types.Action) for item in self.other)

    def affects(self, scope):
        if self.ids & scope.ids:
            return True
        for source in scope.sources:
            if source not in self.sources:
                self.sources[source] = self._source(*source)
            if self.sources[source]:
                return True
        return False

    def _source(self, scene, name):
        layer = scene.view_layers.get(name)
        if layer is None:
            return False
        for item in self.objects:
            found = layer.objects.get(item.name)
            if item == scene.camera or found == item:
                return True
            # Linked datablocks can share a name across libraries.
            if found is not None and any(candidate == item for candidate in layer.objects):
                return True
        if not self.other:
            return False
        if self.animation:
            # An action may affect drivers, NLA and multiple source frames.
            return True
        data = {scene.camera, scene.world, scene.collection}
        if scene.world:
            data.add(scene.world.node_tree)
        data.update(item.collection for item in _collections(layer))
        objects = set(layer.objects)
        if scene.camera:
            objects.add(scene.camera)
        for obj in objects:
            data.add(obj.data)
            for slot in obj.material_slots:
                material = slot.material
                if material:
                    data.update((material, material.node_tree))
            for modifier in obj.modifiers:
                group = getattr(modifier, "node_group", None)
                if group:
                    data.add(group)
        # Nested shader and geometry trees can report only their own update ID.
        trees = [item for item in data if isinstance(item, bpy.types.NodeTree)]
        while trees:
            for node in trees.pop().nodes:
                group = getattr(node, "node_tree", None)
                if group and group not in data:
                    data.add(group)
                    trees.append(group)
                image = getattr(node, "image", None)
                if image:
                    data.add(image)
        return bool(self.other & data)
