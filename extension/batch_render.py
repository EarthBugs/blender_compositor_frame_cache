# SPDX-License-Identifier: GPL-3.0-or-later

"""Stage source passes by view layer, then run the native compositor pass."""

from collections import defaultdict
from contextlib import ExitStack
from errno import ENOSPC
import os
import re
from pathlib import Path
from shutil import copyfile, disk_usage
from tempfile import TemporaryDirectory

import bpy

from . import storage
from .ui import log


_DISK_ERROR = "Not enough temporary disk space. Turn off Render Each View Layer Before Compositing the Animation and try again."
_UNSUPPORTED = "The render uses a feature that requires native layer rendering. Turn off Render Each View Layer Before Compositing the Animation."
_RESERVE = 64 * 1024 * 1024


def _outputs(graph, frame, subframe):
    from .render_layers import _packed_full_output

    covered = set()
    for cache in graph.occurrences:
        if cache.mode != "MANUAL" or cache.mute:
            continue
        try:
            graph.path(cache)
        except ValueError:
            continue
        selected, record = storage._chosen(cache, graph.scene, frame, final=True)
        if record is None or (cache.auto_fill_render_frames and (
            selected != frame or not record.valid or record.subframe != subframe
        )):
            continue
        for playback in cache.playback_nodes():
            if _packed_full_output(record, playback["cache_input"], graph.scene):
                covered.add((cache, playback["cache_output"]))
    return covered


def _plan(graph, times):
    from .capture import _RENDER_LAYERS, _Pass, _group_output, _socket_kind, _source
    from .render_layers import (
        _KNOWN_RENDER_ENGINES, _native_layers_required, _roots,
        _scene_settings_animated,
    )

    scene = graph.scene
    trees = tuple(storage._scene_trees(scene))
    if graph.root is None or _native_layers_required(scene, trees):
        raise ValueError(_UNSUPPORTED)
    roots = tuple(_roots(graph, _group_output(graph.root)))
    by_layer = defaultdict(lambda: defaultdict(dict))
    bindings = {}
    for frame, subframe in times:
        covered = _outputs(graph, frame, subframe)
        seen, pending = set(), [(port, False) for port in roots]
        disabled_direct, enabled_by_live = set(), set()
        while pending:
            port, via_live = pending.pop()
            if (port, via_live) in seen:
                continue
            seen.add((port, via_live))
            node, socket = port.node, port.socket
            if socket.is_output and not node.mute:
                if (node, socket.identifier) in covered:
                    continue
                via_live |= node.bl_idname == storage.PASS_CACHE and node.mode == "LIVE"
                if node.bl_idname == _RENDER_LAYERS:
                    source, layer = _source(graph, node)
                    kind = _socket_kind(socket)
                    if (kind is None or not socket.enabled or not source.is_editable or source.camera is None
                            or source.render.engine not in _KNOWN_RENDER_ENGINES
                            or source.render.use_multiview or _scene_settings_animated(source)):
                        raise ValueError(_UNSUPPORTED)
                    item = _Pass(socket.identifier, kind)
                    group = source, layer
                    if not layer.use:
                        (enabled_by_live if via_live else disabled_direct).add(group)
                    by_layer[group][frame, subframe][item] = None
                    bindings[node, socket.identifier] = group, item
                    continue
            pending.extend((earlier, via_live) for earlier in graph.predecessors(port))
        if disabled_direct - enabled_by_live:
            raise ValueError(_UNSUPPORTED)
    return by_layer, bindings


def _check_disk(folder, needed):
    if disk_usage(folder).free < needed + _RESERVE:
        raise OSError(ENOSPC, _DISK_ERROR)


def _exr_upper_bound(scene, passes):
    width, height = storage.render_output_size(scene)
    components = sum(1 if item.socket_type == "VALUE" else 4 for item in passes)
    return width * height * components * 5 + 1024 * 1024


def _segments(frames, step):
    """Never render through a skipped frame or request the union of unrelated passes."""
    run = []
    for time, items in sorted(frames.items()):
        frame, subframe = time
        passes = tuple(sorted(items))
        if run and (subframe or run[-1][1] or frame != run[-1][0] + step or passes != previous):
            yield previous, run
            run = []
        run.append(time)
        previous = passes
    if run:
        yield previous, run


def _set_temporary(stack, owner, name, value):
    original = getattr(owner, name)
    if original != value:
        stack.callback(setattr, owner, name, original)
        setattr(owner, name, value)


def _render_segment(scene, source, layer, passes, run, step, path):
    from . import _capture_setup
    from .cycles_passes import narrowed_source

    first, subframe = run[0]
    scene.frame_set(first, subframe=subframe)
    if source != scene:
        source.frame_set(first, subframe=subframe)
    with narrowed_source(source, layer, passes) as (owner, target), \
            _capture_setup(owner, target, path, passes) as (tree, restore):
        # Only short-lived intermediates use uncompressed 32-bit EXRs.
        for node in tree.nodes:
            if node.bl_idname == "CompositorNodeOutputFile":
                node.format.exr_codec = "NONE"
        animated = len(run) > 1
        if animated:
            render = owner.render
            start, end = owner.frame_start, owner.frame_end

            def restore_range():
                owner.frame_start, owner.frame_end = start, end

            restore.callback(restore_range)
            owner.frame_start, owner.frame_end = first, run[-1][0]
            _set_temporary(restore, owner, "frame_step", step)
            _set_temporary(restore, render, "save_output", False)
            _set_temporary(restore, render, "filepath", str(path / "unused-"))
            _set_temporary(restore, render, "use_overwrite", True)
            _set_temporary(restore, render, "use_placeholder", False)
            if render.engine == "CYCLES":
                _set_temporary(restore, render, "use_persistent_data", True)
        status = bpy.ops.render.render(scene=owner.name, layer=target.name,
                                       animation=animated, write_still=False)
        if "FINISHED" not in status:
            raise RuntimeError("The capture render did not finish")


def _stage(scene, by_layer, first, folder):
    outputs = defaultdict(dict)
    step = scene.frame_step
    with ExitStack() as restore:
        for owner in {scene} | {source for source, _ in by_layer}:
            restore.callback(owner.frame_set, owner.frame_current, subframe=owner.frame_subframe)
        for index, ((source, layer), frames) in enumerate(by_layer.items()):
            layer_dir = folder / f"layer-{index}"
            layer_dir.mkdir()
            names = dict.fromkeys(item for passes in frames.values() for item in passes)
            directories = {item: layer_dir / str(number) for number, item in enumerate(names)}
            for directory in directories.values():
                directory.mkdir()
            for passes, run in _segments(frames, step):
                _check_disk(folder, len(run) * _exr_upper_bound(source, passes))
                for frame, _ in run:
                    log("batch_layer_frame", scene=source.name, layer=layer.name, frame=frame,
                        passes=[item.identifier for item in passes])
                with TemporaryDirectory(dir=folder, prefix="pass-") as path:
                    path = Path(path)
                    _render_segment(scene, source, layer, passes, run, step, path)
                    for number, item in enumerate(passes):
                        files = list((path / str(number)).glob("*.exr"))
                        if len(files) != len(run):
                            raise RuntimeError("The capture render did not write all requested EXRs")
                        if len(run) > 1:
                            files.sort(key=lambda file: int(re.search(r"-?\d+$", file.stem)[0]))
                        for (frame, _), file in zip(run, files, strict=True):
                            if not file.stat().st_size:
                                raise RuntimeError("The capture render did not write all requested EXRs")
                            destination = directories[item] / f"Pass{frame - first + 1:08d}.exr"
                            file.replace(destination)
                            outputs[(source, layer), item][frame] = destination
    return outputs


def _read_sequence(item, files, times, folder, cleanup):
    first, last = times[0][0], times[-1][0]
    first_present = next(iter(files.values()))
    # A branch covered by a cache at a missing time never uses this pass.
    # Still provide a file to Blender's sequence reader when it prefetches.
    if len(times) > 1:
        for frame, _ in times:
            if frame in files:
                continue
            placeholder = first_present.with_name(f"Pass{frame - first + 1:08d}.exr")
            try:
                os.link(first_present, placeholder)
            except OSError as error:
                if error.errno == ENOSPC:
                    raise
                _check_disk(folder, first_present.stat().st_size)
                copyfile(first_present, placeholder)
            files[frame] = placeholder
    image = bpy.data.images.load(str(files[first]), check_existing=False)
    cleanup.callback(bpy.data.images.remove, image, do_unlink=False)
    if item.socket_type != "RGBA":
        image.colorspace_settings.is_data = True
        image.alpha_mode = "CHANNEL_PACKED"
    if len(times) > 1:
        image.source = "SEQUENCE"
    return image, last - first + 1


def _rewire(original, bindings, sequences, times, trees):
    from .capture import _GROUP, _RENDER_LAYERS, _copy_tree, _socket, IsolatedCompositor
    from .animation import _decode

    if original in trees:
        return trees[original]
    tree = _copy_tree(original)
    tree.use_fake_user = False
    trees[original] = tree
    for node in tuple(original.nodes):
        copy = tree.nodes[node.name]
        if node.bl_idname == _GROUP and node.node_tree is not None:
            copy.node_tree = _rewire(node.node_tree, bindings, sequences, times, trees)
        elif node.bl_idname == storage.PASS_CACHE and node.node_tree is not None:
            # The source graph can restore its normal animation wiring before
            # native compositing starts. Saving never serializes our selectors.
            backing = node.node_tree
            if backing not in trees:
                trees[backing] = _copy_tree(backing)
                trees[backing].use_fake_user = False
            copy.node_tree = trees[backing]
        if node.bl_idname != _RENDER_LAYERS:
            continue
        if not node.mute:
            for socket in node.outputs:
                key = bindings.get((node, socket.identifier))
                slot = _socket(copy.outputs, socket.identifier)
                if slot is None:
                    continue
                links = [link for link in slot.links if link.is_valid and not link.is_muted]
                if not key or not links:
                    continue
                image, duration = sequences[key]
                reader = tree.nodes.new("CompositorNodeImage")
                reader.image = image
                if len(times) > 1:
                    reader.frame_start = times[0][0]
                    reader.frame_duration = duration
                    reader.use_auto_refresh = True
                source = _decode(tree, [], reader.outputs[0], key[1].socket_type)
                for link in links:
                    IsolatedCompositor._replace(tree, source, link)
        tree.nodes.remove(copy)
    return tree


def _remove_replay_trees(trees):
    from .capture import _GROUP

    with storage.internal():
        for tree in trees.values():
            for instance in tree.nodes:
                if instance.bl_idname in {_GROUP, storage.PASS_CACHE}:
                    instance.node_tree = None
        for tree in trees.values():
            bpy.data.node_groups.remove(tree, do_unlink=False)


def prepare(scene, times, cleanup):
    """Run layer-major capture and temporarily install an EXR-backed tree."""
    from .capture import Graph
    from .render_layers import _temporary_render_settings

    graph = Graph(scene)
    by_layer, bindings = _plan(graph, times)
    folder = Path(cleanup.enter_context(TemporaryDirectory(prefix="blender-cache-batch-")))
    try:
        files = _stage(scene, by_layer, times[0][0], folder)
        sequences = {key: _read_sequence(key[1], paths, times, folder, cleanup)
                     for key, paths in files.items()}
    except (OSError, RuntimeError) as error:
        if (getattr(error, "errno", None) == ENOSPC or getattr(error, "winerror", None) == 112
                or "no space" in str(error).lower() or disk_usage(folder).free < _RESERVE):
            raise RuntimeError(_DISK_ERROR) from error
        raise

    # The copy shares the private cache backing groups already configured for
    # this render, so it must not rebind them when Blender calls render_pre.
    trees = {}
    cleanup.callback(_remove_replay_trees, trees)
    replay = _rewire(graph.root, bindings, sequences, times, trees)
    replay["layer_cache_formal_replay"] = True

    def use_replay():
        with storage.internal():
            scene.compositing_node_group = replay

    def use_original():
        with storage.internal():
            scene.compositing_node_group = graph.root

    _temporary_render_settings(cleanup, use_replay, use_original)
    log("batch_layer_composite", scene=scene.name, layers=len(by_layer), frames=len(times))
