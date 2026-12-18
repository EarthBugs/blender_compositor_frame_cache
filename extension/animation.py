# SPDX-License-Identifier: GPL-3.0-or-later

"""Select packed Manual frames inside Blender's animated render compositor."""

from . import storage


_active = set()


def owns(cache):
    return cache.as_pointer() in _active


def _restore(cache, tree, nodes, outputs):
    _active.discard(cache.as_pointer())
    for node in reversed(nodes):
        tree.nodes.remove(node)
    for target, source in outputs:
        if source is not None:
            tree.links.new(source, target)


def _add(tree, created, node_type):
    node = tree.nodes.new(node_type)
    created.append(node)
    return node


def _image(tree, created, image, size):
    node = _add(tree, created, "CompositorNodeImage")
    node.image = image
    if size is None or size == tuple(image.size):
        return node.outputs[0]
    existing = set(tree.nodes)
    try:
        return storage.scale_color_output(tree, node.outputs[0], size=size)
    finally:
        created.extend(node for node in tree.nodes if node not in existing)


def _decode(tree, created, source, kind):
    if kind == "RGBA":
        return source
    split = _add(tree, created, "CompositorNodeSeparateColor")
    tree.links.new(source, split.inputs[0])
    if kind == "VALUE":
        return split.outputs[0]
    combine = _add(tree, created, "ShaderNodeCombineXYZ")
    for component in range(3):
        tree.links.new(split.outputs[component], combine.inputs[component])
    return combine.outputs[0]


def _select(tree, created, clock, choices, selectors):
    if len(choices) == 1:
        return choices[0][1]
    middle = len(choices) // 2
    boundary = (choices[middle - 1][0] + choices[middle][0]) // 2
    condition = selectors.get(boundary)
    if condition is None:
        comparison = _add(tree, created, "ShaderNodeMath")
        comparison.operation = "GREATER_THAN"
        comparison.inputs[1].default_value = boundary
        tree.links.new(clock, comparison.inputs[0])
        condition = selectors[boundary] = comparison.outputs[0]
    switch = _add(tree, created, "CompositorNodeSwitch")
    tree.links.new(condition, switch.inputs["Switch"])
    tree.links.new(_select(tree, created, clock, choices[:middle], selectors), switch.inputs["Off"])
    tree.links.new(_select(tree, created, clock, choices[middle:], selectors), switch.inputs["On"])
    return switch.outputs[0]


def _frame_clock(tree, created):
    frame = _add(tree, created, "CompositorNodeSceneTime").outputs["Frame"]
    integer = _add(tree, created, "ShaderNodeMath")
    integer.operation = "FLOOR"
    tree.links.new(frame, integer.inputs[0])
    return integer.outputs[0]


def _prepare_cache(scene, cache, records, cleanup):
    backing = cache.node_tree
    created = []
    outputs = []
    cleanup.callback(_restore, cache, backing, created, outputs)
    _active.add(cache.as_pointer())
    output = next(node for node in backing.nodes
                  if node.bl_idname == "NodeGroupOutput" and node.is_active_output)
    clock = _frame_clock(backing, created) if len(records) > 1 else None
    selectors = {}
    frames = sorted(records)
    for playback in cache.playback_nodes():
        channel = playback["cache_input"]
        choices = []
        for frame in frames:
            image = records[frame].images.get(channel) or storage._placeholder(scene, playback)
            size = storage.legacy_output_size(cache, scene, channel, image)
            choices.append((frame, _image(backing, created, image, size)))
        selected = _select(backing, created, clock, choices, selectors)
        source = _decode(backing, created, selected, playback["cache_type"])
        target = next(socket for socket in output.inputs if socket.identifier == playback["cache_output"])
        previous = target.links[0].from_socket if target.links else None
        outputs.append((target, previous))
        backing.links.new(source, target)


def render_records(cache, scene):
    from .capture import formal_animation_frames

    records = storage.records(cache, scene, final=True)
    if cache.auto_fill_render_frames:
        return {frame: records[frame] for frame in formal_animation_frames(scene) if frame in records}
    return records


def prepare(scene, cleanup):
    """Switch evaluated animation frames without mutating any external links."""
    from .capture import Graph, formal_animation_frames
    from .render_layers import final_manual_caches

    graph = Graph(scene)
    cache_scope = final_manual_caches(graph)
    for tree in storage._scene_trees(scene):
        if not tree.is_editable:
            continue
        for cache in tree.nodes:
            if cache.bl_idname == storage.PASS_CACHE and cache.mode == "LIVE" and not cache.mute:
                storage.apply(cache, scene, final=True)
                continue
            if (cache.bl_idname != storage.PASS_CACHE or cache.mode != "MANUAL" or cache.mute
                or (cache_scope is not None and cache not in cache_scope)):
                continue
            records = render_records(cache, scene)
            if cache.auto_fill_render_frames:
                if len(records) != len(formal_animation_frames(scene)):
                    raise RuntimeError("A required manual cache frame is unavailable")
                if records:
                    _prepare_cache(scene, cache, records, cleanup)
            elif len(records) > 1:
                _prepare_cache(scene, cache, records, cleanup)
