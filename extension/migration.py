# SPDX-License-Identifier: GPL-3.0-or-later

"""Replace the retired single-frame Volume Cache without recapturing its image."""

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty, IntProperty

from . import storage


LEGACY_TYPE = "CompositorNodeVolumeCache"


class CompositorNodeVolumeCache(bpy.types.CompositorNodeCustomGroup):
    bl_idname = LEGACY_TYPE
    bl_label = "Volume Cache"
    captured_frame: IntProperty(options={"HIDDEN"})
    show_output_preview: BoolProperty(default=True, options=set())

    @classmethod
    def poll(cls, _tree):
        return False

    def playback_node(self):
        return next(node for node in self.node_tree.nodes if node.bl_idname == "CompositorNodeImage")


def _trees():
    trees = set(bpy.data.node_groups)
    trees.update(scene.compositing_node_group for scene in bpy.data.scenes)
    return tuple(tree for tree in trees if tree and tree.bl_idname == "CompositorNodeTree")


def _clone_link(tree, link, source, target):
    replacement = tree.links.new(source, target, verify_limits=False)
    replacement.is_valid = link.is_valid
    replacement.is_muted = link.is_muted
    if link.to_socket == target and target.is_multi_input:
        replacement.swap_multi_input_sort_id(link)
    return replacement


def _copy_value(value):
    if hasattr(value, "to_dict"):
        return value.to_dict()
    if hasattr(value, "to_list"):
        return value.to_list()
    return value


def _replace(old, owners):
    from . import _add_channel, _remove_channel

    tree = old.id_data
    original_input, = old.inputs
    original_output, = old.outputs
    links = tuple(dict.fromkeys((*original_input.links, *original_output.links)))
    backing = old.node_tree
    playback = old.playback_node()
    image = playback.image
    active = tree.nodes.active
    was_active = active == old
    name = old.name
    replacement = tree.nodes.new(storage.PASS_CACHE)
    recreated = []
    try:
        private = replacement.node_tree
        _remove_channel(private, replacement.playback_nodes()[0])
        _add_channel(private, "RGBA", original_input.name, auto_name=False)
        for socket in private.interface.items_tree:
            if socket.in_out == "OUTPUT":
                socket.name = original_output.name
        inlet, = replacement.inputs
        outlet, = replacement.outputs
        inlet.default_value = original_input.default_value
        for src, dst in ((original_input, inlet), (original_output, outlet)):
            dst.hide = src.hide
            dst.hide_value = src.hide_value
        for key, value in old.items():
            replacement[key] = _copy_value(value)
        replacement.parent = old.parent
        replacement.location = old.location
        for attribute in ("label", "width", "height", "hide", "mute", "use_custom_color",
                          "color", "show_options", "show_output_preview", "select"):
            setattr(replacement, attribute, getattr(old, attribute))
        replacement.captured_frame = old.captured_frame
        for link in links:
            source = outlet if link.from_socket == original_output else link.from_socket
            target = inlet if link.to_socket == original_input else link.to_socket
            recreated.append((link, _clone_link(tree, link, source, target)))
        storage.import_volume_snapshot(replacement, owners, old.captured_frame, image,
                                       old.get("frame_cache_serial", 0))
        replacement.mode = "MANUAL"
        if owners:
            storage.apply(replacement, owners[0])
    except Exception:
        for original, added in reversed(recreated):
            if original.to_socket == added.to_socket and added.to_socket.is_multi_input:
                added.swap_multi_input_sort_id(original)
        private = replacement.node_tree
        tree.nodes.remove(replacement)
        bpy.data.node_groups.remove(private)
        tree.nodes.active = active
        raise
    tree.nodes.remove(old)
    replacement.name = name
    tree.nodes.active = replacement if was_active else active
    if not backing.users:
        bpy.data.node_groups.remove(backing)
    return replacement


def migrate_volume_caches(*, tree=None, node_name=None):
    """Replace editable old nodes in place. Return their new Manual Cache nodes."""
    if node_name is not None and tree is None:
        raise ValueError("A node name requires an explicit compositor tree")
    all_trees = _trees()
    selected = all_trees if tree is None else (tree,)
    candidates = [
        (item, node.name) for item in selected if item.is_editable
        for node in item.nodes if (node_name is None or node.name == node_name)
        and node.bl_idname in {"NodeUndefined", LEGACY_TYPE}
    ]
    if not candidates and (tree is not None or not any(
        node.bl_idname in {"NodeUndefined", LEGACY_TYPE} for item in all_trees for node in item.nodes
    )):
        if tree is None and CompositorNodeVolumeCache.is_registered:
            bpy.utils.unregister_class(CompositorNodeVolumeCache)
        return ()
    own_type = bpy.types.Node.bl_rna_get_subclass_py(LEGACY_TYPE) is None
    if own_type:
        bpy.utils.register_class(CompositorNodeVolumeCache)
    migrated = []
    try:
        scene = getattr(bpy.context, "scene", None)
        owners = {}
        for owner in bpy.data.scenes:
            for item in storage._scene_trees(owner):
                owners.setdefault(item, []).append(owner)
        with storage.internal():
            for item, name in candidates:
                node = item.nodes.get(name)
                if node.bl_idname == LEGACY_TYPE:
                    scenes = sorted(owners.get(node.id_data, (scene,) if scene else tuple(bpy.data.scenes)),
                                    key=lambda owner: owner != scene)
                    migrated.append(_replace(node, scenes))
    finally:
        # A library-linked group cannot be rewritten here. Keep its original
        # image playback valid without making this reader available to add.
        has_old = any(node.bl_idname == LEGACY_TYPE for item in _trees() for node in item.nodes)
        if not has_old and CompositorNodeVolumeCache.is_registered:
            bpy.utils.unregister_class(CompositorNodeVolumeCache)
    return tuple(migrated)


@persistent
def _migrate(_unused=None):
    try:
        migrate_volume_caches()
    except Exception as error:
        from .ui import log
        log("legacy-volume-migration-failed", error=str(error))
        print(f"Compositor Frame Cache: legacy migration failed: {error}", flush=True)


_HANDLERS = (bpy.app.handlers.load_post, bpy.app.handlers.blend_import_post)


def register():
    for handlers in _HANDLERS:
        handlers.append(_migrate)
    if hasattr(bpy.data, "node_groups"):
        _migrate()
    else:
        bpy.app.timers.register(_migrate)


def unregister():
    for handlers in _HANDLERS:
        handlers.remove(_migrate)
    if bpy.app.timers.is_registered(_migrate):
        bpy.app.timers.unregister(_migrate)
    if CompositorNodeVolumeCache.is_registered:
        bpy.utils.unregister_class(CompositorNodeVolumeCache)
