# SPDX-License-Identifier: GPL-3.0-or-later

"""Plan compositor cache requests and schedule interactive captures."""

from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, perf_counter
import json

import bpy
from bpy.app.handlers import persistent
from bpy.props import BoolProperty

from . import (
    NODE_ID, PASS_CACHE_NODE_ID, _Pass, _capture_file_output, _load_packed_exr,
    _render_passes, _socket_kind, sync_cache_channels,
)
from . import bake, interaction, storage, viewport_domain, viewport_follow, viewport_status
from .i18n import CONTEXT, report_text
from .ui import log, redraw


_GROUP = "CompositorNodeGroup"
_RENDER_LAYERS = "CompositorNodeRLayers"
_SOURCE_PERCENT = "render_pass_cache_preview_percentage"
_SCENE_PERCENT = "render_pass_cache_scene_preview_percentage"
_RENDER_SIZE_PROPERTIES = (
    "resolution_x", "resolution_y", "resolution_percentage", "pixel_aspect_x", "pixel_aspect_y",
)
_RENDER_BORDER_PROPERTIES = (
    "use_border", "use_crop_to_border", "border_min_x", "border_min_y", "border_max_x", "border_max_y",
)
_queues = {}
_edits = {}
_scrub = {}
_viewport_deferred = set()
_EDIT_SETTLE_SECONDS = 0.20
_errors = {}
_failed = {}
_keymaps = []
_busy = False
_preparing = False
_formal = False
_finishing = False
_formal_restore = None
_copying_compositor = False


def _inputs(socket):
    links = [link for link in socket.links if link.is_valid and not link.is_muted]
    if socket.is_multi_input:
        links.sort(key=lambda link: link.multi_input_sort_id)
    return tuple(link.from_socket for link in links)


def _socket(sockets, identifier):
    return next((socket for socket in sockets if socket.identifier == identifier), None)


def _group_output(tree):
    return next((node for node in tree.nodes if node.bl_idname == "NodeGroupOutput"
                 and node.is_active_output), None)


@dataclass(frozen=True)
class Port:
    path: tuple
    socket: object

    @property
    def node(self):
        return self.socket.node


def viewport_compositor_enabled(space):
    mode = space.shading.use_compositor
    view = space.region_3d
    return mode == "ALWAYS" or (mode == "CAMERA" and view is not None and view.view_perspective == "CAMERA")


def live_context(scene, windows=None):
    """Find compositor viewports and open node previews that can use Live output."""
    manager = bpy.context.window_manager
    if bpy.app.background or manager is None:
        return frozenset(), frozenset()
    views, previews = set(), set()
    for window in manager.windows if windows is None else windows:
        if window.scene != scene or window.screen is None:
            continue
        for area in window.screen.areas:
            space = area.spaces.active
            if area.type == "NODE_EDITOR":
                if space.edit_tree and space.overlay.show_overlays and space.overlay.show_previews:
                    previews.add(space.edit_tree)
            elif area.type == "VIEW_3D":
                if space.shading.type in {"MATERIAL", "RENDERED"} and viewport_compositor_enabled(space):
                    views.add((window.view_layer, space.shading.type))
    return frozenset(views), frozenset(previews)


class Graph:
    """Address a socket by its group instance path and RNA socket."""

    def __init__(self, scene, root=None):
        self.scene = scene
        self.root = root or scene.compositing_node_group
        self.occurrences = defaultdict(list)
        self.sources = []
        self._consumer_sources = None
        self._resolution_scenes = {}
        self._live_selection = None
        if self.root is not None:
            self._index(self.root, ())

    def _index(self, tree, path):
        for node in tree.nodes:
            if node.bl_idname == _GROUP and node.node_tree:
                self._index(node.node_tree, (*path, node))
            elif node.bl_idname == PASS_CACHE_NODE_ID and node.id_data.is_editable:
                self.occurrences[node].append(path)
            elif node.bl_idname == _RENDER_LAYERS and not node.mute:
                self.sources.extend(Port(path, s) for s in node.outputs if s.enabled and s.is_linked)

    def path(self, cache):
        paths = self.occurrences.get(cache, ())
        if len(paths) == 1:
            return paths[0]
        if paths and len({self._exterior_bindings(cache, path) for path in paths}) == 1:
            # Do not share pixels when an instance can receive different data.
            return paths[0]
        raise ValueError("A shared group uses different instance inputs. Make the cache group single-user")

    def _exterior_bindings(self, cache, path):
        todo = [Port(path, s) for s in cache.inputs]
        seen = set()
        bindings = set()
        while todo:
            port = todo.pop()
            if port in seen:
                continue
            seen.add(port)
            if port.node.bl_idname == "NodeGroupInput" and port.path and len(port.path) <= len(path):
                for exterior in self.predecessors(port):
                    sources = self.predecessors(exterior)
                    if sources:
                        bound = tuple(sources)
                    else:
                        default = getattr(exterior.socket, "default_value", None)
                        bound = tuple(default) if hasattr(default, "__iter__") and not isinstance(default, str) else default
                    bindings.add((port.node, port.socket.identifier, bound))
            else:
                todo.extend(self.predecessors(port))
        return frozenset(bindings)

    def predecessors(self, port):
        path, socket = port.path, port.socket
        node = socket.node
        if not socket.is_output:
            return [Port(path, source) for source in _inputs(socket)]
        if node.mute:
            return [Port(path, link.from_socket) for link in node.internal_links
                    if link.to_socket == socket]
        if node.bl_idname == "NodeGroupInput" and path:
            external = _socket(path[-1].inputs, socket.identifier)
            return [Port(path[:-1], external)] if external else []
        if node.bl_idname == _GROUP and node.node_tree:
            output = _group_output(node.node_tree)
            internal = _socket(output.inputs, socket.identifier) if output else None
            return [Port((*path, node), internal)] if internal else []
        if node.bl_idname == PASS_CACHE_NODE_ID:
            for playback in node.playback_nodes():
                if playback["cache_output"] == socket.identifier:
                    input_socket = _socket(node.inputs, playback["cache_input"])
                    return [Port(path, input_socket)] if input_socket else []
        if node.bl_idname in (_RENDER_LAYERS, NODE_ID, "NodeGroupInput"):
            return []
        return [Port(path, item) for item in node.inputs if item.enabled]

    def live_channels(self, cache, *, context=None):
        """Return the capture and native viewport channels for automatic Live refresh."""
        if self._live_selection is None:
            self._live_selection = self._select_live_channels(live_context(self.scene) if context is None else context)
        return self._live_selection.get(cache, (frozenset(), frozenset()))

    def _live_ancestors(self, roots):
        todo = list(roots)
        seen = set()
        while todo:
            port = todo.pop()
            if port in seen:
                continue
            seen.add(port)
            if (port.socket.is_output and port.node.bl_idname == PASS_CACHE_NODE_ID
                    and port.node.mode == "MANUAL" and not port.node.mute):
                continue
            todo.extend(self.predecessors(port))
        return seen

    def _select_live_channels(self, context):
        from .render_layers import _roots

        if self.root is None:
            return {}
        views, previews = context
        roots = list(_roots(self, _group_output(self.root)))
        primary = self._live_ancestors(port for port in roots if port.node.bl_idname == "NodeGroupOutput")
        side_roots = [port for port in roots if port.node.bl_idname != "NodeGroupOutput"]
        # A cached result that feeds a second capture is needed outside the native viewport.
        side_roots.extend(port for port in primary if not port.socket.is_output
                          and port.node.bl_idname == PASS_CACHE_NODE_ID and port.node.mode == "LIVE"
                          and not port.node.mute)
        channels = {}
        for cache, paths in self.occurrences.items():
            if cache.mode != "LIVE" or cache.mute:
                continue
            linked = [(inlet, _socket(cache.outputs, playback["cache_output"]))
                      for inlet, playback in zip(cache.inputs, cache.playback_nodes(), strict=True) if _inputs(inlet)]
            channels[cache] = linked
            if linked and cache.show_output_preview and not cache.hide and cache.id_data in previews:
                side_roots.extend(Port(path, linked[0][1]) for path in paths)
        side = self._live_ancestors(side_roots)

        viewport_layer = None
        if self.scene.render.engine == "CYCLES" and len(views) == 1:
            layer, shading = next(iter(views))
            if shading == "RENDERED":
                viewport_layer = layer
        shared_trees = None
        selection = {}
        for cache, linked in channels.items():
            paths = self.occurrences[cache]
            requested, native = set(), set()
            for inlet, outlet in linked:
                ports = {Port(path, outlet) for path in paths}
                if ports & side:
                    requested.add(inlet.identifier)
                elif ports & primary:
                    if viewport_layer and all(self._native_viewport_input(Port(path, inlet), viewport_layer)
                                              for path in paths):
                        if shared_trees is None:
                            shared_trees = {tree for scene in bpy.data.scenes if scene != self.scene
                                            for tree in storage._scene_trees(scene)}
                        # The same private playback tree cannot bypass in one scene and cache in another.
                        if cache.id_data not in shared_trees:
                            native.add(inlet.identifier)
                            continue
                    requested.add(inlet.identifier)
            selection[cache] = frozenset(requested), frozenset(native)
        return selection

    def _native_viewport_input(self, port, viewport_layer):
        seen = set()
        while port not in seen:
            seen.add(port)
            node = port.node
            if port.socket.is_output and node.bl_idname == _RENDER_LAYERS and not node.mute:
                try:
                    source, layer = _source(self, node)
                except ValueError:
                    return False
                return (source == self.scene and layer == viewport_layer and port.socket.enabled
                        and port.socket.identifier in {"Image", "Alpha"})
            if port.socket.is_output and not node.mute and node.bl_idname not in {
                _GROUP, "NodeGroupInput", "NodeReroute",
            }:
                return False
            earlier = self.predecessors(port)
            if len(earlier) != 1:
                return False
            port, = earlier
        return False

    def consumers(self, wanted):
        """Walk from each render source along the flattened compositor links."""
        downstream = defaultdict(list)
        wanted_at = defaultdict(set)
        queue = []
        for cache in wanted:
            for path in self.occurrences.get(cache, ()):
                for socket in cache.inputs:
                    port = Port(path, socket)
                    wanted_at[port].add(cache)
                    queue.append(port)
        seen = set()
        while queue:
            port = queue.pop()
            if port in seen:
                continue
            seen.add(port)
            for source in self.predecessors(port):
                downstream[source].append(port)
                queue.append(source)
        result = defaultdict(set)
        for source in self.sources:
            queue = [source]
            seen = set()
            while queue:
                port = queue.pop()
                if port in seen:
                    continue
                seen.add(port)
                for cache in wanted_at[port]:
                    result[cache].add(source)
                queue.extend(downstream[port])
        return result

    def cache_sources(self, cache):
        if self._consumer_sources is None:
            self._consumer_sources = self.consumers(self.occurrences)
        return self._consumer_sources[cache]

    def resolution_scenes(self, cache):
        if cache not in self._resolution_scenes:
            self._resolution_scenes[cache] = tuple(dict.fromkeys(
                scene for scene, _layer in resolution_sources(cache, self.scene, graph=self)
            ))
        return self._resolution_scenes[cache]

    def split_resolution(self, cache):
        return different_resolutions(self.resolution_scenes(cache))

    def layer_base(self, cache, scene, layer):
        if scene != self.scene and self.split_resolution(cache) and layer.compositor_cache_keep_resolution:
            return scene
        return None

    def cache_percent(self, cache, scene):
        if self.split_resolution(cache):
            return split_percent(scene)
        return cache_resolution(cache, scene)

    def sampling_settings(self, cache):
        if self.split_resolution(cache):
            return tuple((scene.name_full, split_percent(scene)) for scene in self.resolution_scenes(cache))
        return cache_resolution(cache, self.scene)


def different_resolutions(scenes):
    return len({storage.render_output_size(scene, crop=False) for scene in scenes}) > 1


def split_percent(scene):
    return scene.get("compositor_cache_split_percent", scene_resolution(scene))


def _graph_for(cache, scene):
    graph = Graph(scene)
    if cache not in graph.occurrences:
        graph = Graph(scene, cache.id_data)
    return graph


def _source(graph, node):
    scene = node.scene or graph.scene
    layer = scene.view_layers.get(node.layer)
    if layer is None:
        raise ValueError("The source view layer does not exist")
    return scene, layer


def resolution_sources(cache, context, *, graph=None):
    scene = getattr(context, "scene", context)
    if graph is None:
        graph = _graph_for(cache, scene)
    sources = []
    for port in graph.cache_sources(cache):
        try:
            source = _source(graph, port.node)
        except ValueError:
            continue
        if source not in sources:
            sources.append(source)
    return tuple(sorted(sources, key=lambda item: (item[0].name, item[1].name)))


def scene_resolution(scene):
    """Read the shared percentage, migrating the lowest explicit layer value on read."""
    percent = scene.get(_SCENE_PERCENT)
    if percent is None:
        percent = min((layer[_SOURCE_PERCENT] for layer in scene.view_layers if _SOURCE_PERCENT in layer), default=100)
    return max(1, min(100, int(percent)))


def set_scene_resolution(scene, percent):
    percent = max(1, min(100, int(percent)))
    if scene.get(_SCENE_PERCENT) == percent:
        return
    previous = scene_resolution(scene)
    scene[_SCENE_PERCENT] = percent
    if percent == previous:
        return
    source_resolution_changed(scene)


def source_resolution_changed(scene, layer=None, *, split_only=False):
    for owner in bpy.data.scenes:
        if not owner.compositing_node_group:
            continue
        graph = Graph(owner)
        for cache in graph.occurrences:
            if scene not in graph.resolution_scenes(cache):
                continue
            if graph.split_resolution(cache):
                if layer is not None and (scene, layer) not in resolution_sources(cache, owner, graph=graph):
                    continue
            elif split_only or cache.is_property_set("resolution_percent"):
                continue
            storage.mark_stale(cache, owner, reload_preview=False)
            if cache.mode == "LIVE":
                storage.mark_consumers_stale(cache, owner)
    _failed.clear()
    redraw()


def source_resolution(scene, view_layer):
    """Compatibility entry point for the former per-layer setting."""
    return scene_resolution(scene)


def set_source_resolution(scene, view_layer, percent):
    """Compatibility entry point. The value now applies to all layers in the scene."""
    set_scene_resolution(scene, percent)


def cache_resolution(cache, source_scene):
    return cache.resolution_percent if cache.is_property_set("resolution_percent") else scene_resolution(source_scene)


def _render_geometry(owner, base):
    return (
        {name: getattr((base or owner).render, name) for name in _RENDER_SIZE_PROPERTIES}
        | {name: getattr(owner.render, name) for name in _RENDER_BORDER_PROPERTIES}
    )


@dataclass(frozen=True)
class RenderSource:
    scene: object
    layer: object
    owner: object
    frame: int
    subframe: float
    percent: int
    domain: viewport_domain.Domain | None = None
    base: object = None


@dataclass
class Request:
    cache: object
    graph: Graph
    frame: int
    subframe: float = 0.0
    final: bool = False
    viewport: viewport_follow.Viewport | None = None
    exact_manual_inputs: bool = False
    automatic: bool = False
    channels: frozenset | None = None
    domain: viewport_domain.Domain | None = None


class Plan:
    def __init__(self, request, *, require_prepared_inputs=False):
        self.request = request
        self.require_prepared_inputs = require_prepared_inputs
        self.path = request.graph.path(request.cache)
        self.channel_percent = {}
        self.channels = {}
        self.leaves = {}
        self.legacy_sizes = {}
        self._visited = set()
        requested = request.channels
        if requested is None and request.automatic:
            requested = request.graph.live_channels(request.cache)[0]
        for channel, playback in zip(request.cache.inputs, request.cache.playback_nodes(), strict=True):
            source = _inputs(channel)
            if not source or (requested is not None and channel.identifier not in requested):
                continue
            kind = playback["cache_type"]
            port = Port(self.path, source[0])
            self.channels[channel.identifier] = (port, _Pass(source[0].identifier, kind))
            self._trace(port)
        if not self.channels:
            raise ValueError("Connect at least one supported upstream compositor output")
        self.viewport_domains = self._viewport_domains()
        self.sample_percent = 100
        if not request.final and not self.viewport_domains:
            fallback = (100 if request.graph.split_resolution(request.cache)
                        else cache_resolution(request.cache, request.graph.scene))
            percentages = (value[0].percent for value in self.leaves.values() if isinstance(value, tuple))
            self.sample_percent = min(percentages, default=fallback)

    def _viewport_domains(self):
        req = self.request
        if req.final or (req.domain is None and (
            req.viewport is None or not storage.viewport_eligible(
                req.cache, req.graph.scene, graph=req.graph, channels=self.channels,
            )
        )):
            return {}

        sampled, domains_by_source = {}, {}
        for port, value in self.leaves.items():
            if not isinstance(value, tuple):
                return {}
            source, item = value
            if source not in domains_by_source:
                domains_by_source[source] = req.domain or viewport_domain.domain_for(req.viewport, source.percent)
            domain = domains_by_source[source]
            if domain is None:
                return {}
            sampled[port] = (replace(source, domain=domain), item)

        channel_domains = {}
        for key, (port, _item) in self.channels.items():
            domains, visited, pending = set(), set(), [port]
            while pending:
                current = pending.pop()
                if current in visited:
                    continue
                visited.add(current)
                if current in sampled:
                    domains.add(sampled[current][0].domain)
                else:
                    pending.extend(req.graph.predecessors(current))
            if len(domains) != 1:
                return {}
            channel_domains[key], = domains
        self.leaves.update(sampled)
        for port in sampled:
            self.legacy_sizes.pop(port, None)
        return channel_domains

    def _trace(self, port):
        if port in self._visited:
            return
        self._visited.add(port)
        req = self.request
        node = port.node
        if port.socket.is_output and node.bl_idname == PASS_CACHE_NODE_ID and not node.mute:
            if node.mode == "MANUAL" or (node.mode == "LIVE" and req.cache.mode == "LIVE" and not req.final):
                frame, record = storage._chosen(node, req.graph.scene, req.frame, final=req.final, subframe=req.subframe)
                index = list(node.outputs).index(port.socket)
                identifier = node.inputs[index].identifier
                if node.mode == "LIVE" and node.use_resident_renderer:
                    resident = storage.resident_record(node, req.graph.scene, req.frame, req.subframe)
                    if resident:
                        frame, record = resident.frame, resident
                image = record.images.get(identifier) if record else None
                if (self.require_prepared_inputs and req.exact_manual_inputs and node.mode == "MANUAL"
                    and node.auto_fill_render_frames and _inputs(node.inputs[index])
                    and not (frame == req.frame and record and record.valid and record.full_resolution
                             and record.subframe == req.subframe and image and image.packed_file)):
                    raise RuntimeError("A required upstream manual cache frame is unavailable")
                if image is not None:
                    self.leaves[port] = image
                    size = storage.legacy_output_size(node, req.graph.scene, identifier, image)
                    if size is not None and tuple(image.size) != size:
                        self.legacy_sizes[port] = size
                    return
                if node.mode == "MANUAL":
                    # The storage module configures Manual's typed missing output.
                    self.leaves[port] = None
                    return
        if (port.socket.is_output and node.bl_idname == _RENDER_LAYERS and not node.mute):
            scene, layer = _source(req.graph, node)
            kind = _socket_kind(port.socket)
            if not kind or not port.socket.enabled:
                raise ValueError("Capture supports color, value and 3D vector passes")
            if not scene.is_editable or scene.render.use_multiview:
                raise ValueError("Capture requires an editable single-view scene")
            aov = layer.aovs.get(port.socket.identifier)
            if aov is not None and not aov.is_valid:
                raise ValueError("Resolve the AOV name conflict on the source view layer")
            owner = req.graph.scene
            percent = 100 if req.final else req.graph.cache_percent(req.cache, scene)
            base = req.graph.layer_base(req.cache, scene, layer)
            self.leaves[port] = (RenderSource(scene, layer, owner, req.frame, req.subframe, percent, base=base),
                                 _Pass(port.socket.identifier, kind))
            if percent != 100:
                self.legacy_sizes[port] = storage.render_output_size(owner, base=base)
            return
        for source in req.graph.predecessors(port):
            self._trace(source)

    def direct(self, port, kind):
        """Follow transparent sockets to a captured source, checking its type."""
        seen = set()
        while port not in seen:
            seen.add(port)
            if port in self.leaves:
                value = self.leaves[port]
                return port if _socket_kind(port.socket) == kind and value is not None else None
            if port.socket.is_output and port.node.bl_idname not in (
                _GROUP, "NodeGroupInput", "NodeReroute", PASS_CACHE_NODE_ID,
            ) and not port.node.mute:
                return None
            earlier = self.request.graph.predecessors(port)
            if len(earlier) != 1 or _socket_kind(port.socket) not in (kind, None):
                return None
            port = earlier[0]
        return None

    def composite_key(self, port, kind, resolved, channel):
        """Describe one isolated output and the inputs that actually feed it."""
        req = self.request
        port = self._composite_origin(port, kind)
        seen = set()
        bindings = set()
        pending = [port]
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if current in self.leaves:
                bindings.add((current, self.leaves[current], resolved[current], self.legacy_sizes.get(current)))
            else:
                pending.extend(req.graph.predecessors(current))
        percent = self.sample_percent
        if req.graph.split_resolution(req.cache) and not self.viewport_domains:
            # Only the sources feeding this output determine its packed size.
            percent = min((value[0].percent for _, value, _, _ in bindings if isinstance(value, tuple)), default=100)
        self.channel_percent[channel] = percent
        return (
            req.graph.scene, req.graph.root, req.frame, req.subframe, req.final, percent,
            port, kind, frozenset(bindings),
        )

    def _composite_origin(self, start, kind):
        # Ignore exact pass-throughs, but never collapse a typed conversion or
        # conflate the same processing node in two different group instances.
        port = start
        seen = set()
        while port not in seen:
            seen.add(port)
            if _socket_kind(port.socket) not in (kind, None):
                return start
            if port in self.leaves or (port.socket.is_output and port.node.bl_idname not in (
                _GROUP, "NodeGroupInput", "NodeReroute",
            )):
                return port
            earlier = self.request.graph.predecessors(port)
            if len(earlier) != 1:
                return port
            port = earlier[0]
        return start


@contextmanager
def _at_frame(scene, frame, subframe):
    saved = scene.frame_current, scene.frame_subframe
    if saved != (frame, subframe):
        scene.frame_set(frame, subframe=subframe)
    try:
        yield
    finally:
        if saved != (frame, subframe):
            scene.frame_set(saved[0], subframe=saved[1])


def _read_passes(source, passes):
    scene = source.scene
    start = perf_counter()
    log("render_begin", scene=scene.name, layer=source.layer.name, frame=source.frame,
        percent=source.percent, viewport=source.domain is not None,
        passes=[item.identifier for item in passes])
    images = {}
    try:
        with ExitStack() as restore, TemporaryDirectory(prefix="blender-pass-cache-") as directory:
            owner = source.owner
            restore.enter_context(_at_frame(owner, source.frame, source.subframe))
            if scene != owner:
                restore.enter_context(_at_frame(scene, source.frame, source.subframe))
            render = scene.render
            target_size = None
            if source.domain is not None:
                settings = source.domain.render_settings()
                original_size = None
                domain = source.domain
                restore.enter_context(viewport_domain.projected_camera(
                    scene, domain.view, domain.projection, domain.camera_name, domain.clip,
                ))
            else:
                settings = _render_geometry(owner, source.base)
                original_size = storage.render_output_size(owner, base=source.base)
                if source.percent != 100:
                    full_size = storage.render_output_size(owner, base=source.base, crop=False)
                    width, height = storage.sample_size(full_size, source.percent)
                    settings.update(resolution_x=width, resolution_y=height, resolution_percentage=100)
                    if min(width, height) < 4:
                        if settings["use_border"] and settings["use_crop_to_border"]:
                            def cropped(axis, pixels):
                                return max(1, int(settings[f"border_max_{axis}"] * pixels)
                                           - int(settings[f"border_min_{axis}"] * pixels))
                            target_size = cropped("x", width), cropped("y", height)
                        else:
                            target_size = width, height
            for name, value in settings.items():
                before = getattr(render, name)
                if before != value:
                    restore.callback(setattr, render, name, before)
                    setattr(render, name, value)
            sample_size = storage.render_output_size(scene)
            sample_size = target_size or sample_size
            paths = _render_passes(scene, source.layer, Path(directory), passes)
            for item, path in zip(passes, paths, strict=True):
                options = {} if target_size is None else {"size": target_size}
                image = _load_packed_exr(path, source.frame, item, **options)
                images[item] = image
                if tuple(image.size) != sample_size:
                    if source.domain is not None:
                        raise RuntimeError("The captured pass did not match the viewport crop")
                    raise RuntimeError("The captured pass did not retain its source resolution")
                if source.domain is None:
                    image["cache_domain_restored"] = True
                    if tuple(image.size) != original_size:
                        image["cache_original_size"] = original_size
                    elif "cache_original_size" in image:
                        del image["cache_original_size"]
    except BaseException:
        storage._owned_remove(images.values())
        raise
    log("render_done", scene=scene.name, layer=source.layer.name, frame=source.frame,
        sampled=sample_size, output=original_size or sample_size, seconds=round(perf_counter() - start, 4))
    return images


def _hold_images(held, images):
    for image in images:
        if image in held or not image.is_editable or not image.get("volume_cache_owned"):
            continue
        held[image] = image.use_fake_user
        if not held[image]:
            # Storage may evict the first consumer before a later one uses this
            # image. A Python reference does not count as a Blender ID user.
            image.use_fake_user = True


def _release_images(held, retained=()):
    for image, had_fake_user in held.items():
        try:
            if not had_fake_user:
                image.use_fake_user = False
        except ReferenceError:
            continue
    storage._owned_remove(held.keys() - set(retained))


def _update_view_layer():
    # Each displayed layer can deliver its own delayed depsgraph update after
    # capture restores the scene. Drain these while storage.internal() holds.
    # Otherwise a second window can invalidate and free the new playback image
    # just as its viewport compositor starts drawing it.
    layer = getattr(bpy.context, "view_layer", None)
    layers = {layer} if layer is not None else set()
    manager = getattr(bpy.context, "window_manager", None)
    if manager is not None and not bpy.app.background:
        layers.update(window.view_layer for window in manager.windows)
    for layer in layers:
        try:
            layer.update()
        except RuntimeError as error:
            log("capture_dependency_update_failed", error=str(error))


def is_copying_compositor():
    """Temporary graph copies should share read-only cache playback trees."""
    return _copying_compositor


def _copy_tree(original):
    global _copying_compositor
    _copying_compositor = True
    try:
        return original.copy()
    finally:
        _copying_compositor = False


class IsolatedCompositor:
    """Copy only the group instances the requested branches use."""

    def __init__(self, plan, resolved, stack):
        self.plan = plan
        self.resolved = resolved
        self.stack = stack
        self.trees = {}
        self._side_effects = {}
        self.root = self.tree(())
        self._wire_sources()
        for tree in self.trees.values():
            for node in tuple(tree.nodes):
                if node.bl_idname == _RENDER_LAYERS:
                    tree.nodes.remove(node)

    def tree(self, path):
        if path not in self.trees:
            original = path[-1].node_tree if path else self.plan.request.graph.root
            tree = _copy_tree(original)
            self.trees[path] = tree
            self.stack.callback(bpy.data.node_groups.remove, tree)
            if path:
                self.tree(path[:-1]).nodes[path[-1].name].node_tree = tree
            for node in tree.nodes:
                if node.bl_idname in ("CompositorNodeOutputFile", "CompositorNodeViewer"):
                    node.mute = True
                elif (node.bl_idname == _GROUP and node.node_tree
                      and self._has_side_effects(node.node_tree)):
                    instance = original.nodes[node.name]
                    self.tree((*path, instance))
        return self.trees[path]

    def _has_side_effects(self, tree):
        if tree not in self._side_effects:
            self._side_effects[tree] = any(
                node.bl_idname in ("CompositorNodeOutputFile", "CompositorNodeViewer", _RENDER_LAYERS)
                or (node.bl_idname == _GROUP and node.node_tree and self._has_side_effects(node.node_tree))
                for node in tree.nodes
            )
        return self._side_effects[tree]

    def port(self, port):
        tree = self.tree(port.path)
        node = tree.nodes[port.node.name]
        sockets = node.outputs if port.socket.is_output else node.inputs
        index = list(port.node.outputs if port.socket.is_output else port.node.inputs).index(port.socket)
        return sockets[index]

    def _wire_sources(self):
        for port in self.plan._visited:
            self.tree(port.path)
        for port, image in self.resolved.items():
            if image is None:
                continue
            tree = self.tree(port.path)
            bound = self.port(port)
            substitute = self.image_port(tree, port, image)
            for link in tuple(bound.links):
                if link.is_valid and not link.is_muted:
                    self._replace(tree, substitute, link)

    @staticmethod
    def _replace(tree, source, link):
        target = link.to_socket
        if target.is_multi_input:
            replacement = tree.links.new(source, target)
            replacement.swap_multi_input_sort_id(link)
            tree.links.remove(link)
        else:
            tree.links.new(source, target)

    def export(self, port, image):
        path = port.path
        tree = self.tree(path)
        source = self.image_port(tree, port, image) if image else self.port(port)
        for depth in range(len(path), 0, -1):
            instance = path[depth - 1]
            output = _group_output(tree)
            if output is None:
                output = tree.nodes.new("NodeGroupOutput")
            item = tree.interface.new_socket(name="Capture", in_out="OUTPUT",
                                             socket_type=port.socket.bl_idname)
            tree.links.new(source, _socket(output.inputs, item.identifier))
            tree = self.tree(path[:depth - 1])
            source = _socket(tree.nodes[instance.name].outputs, item.identifier)
        return source

    def image_port(self, tree, port, image):
        return _image_output(tree, image, _socket_kind(port.socket),
                             output_size=self.plan.legacy_sizes.get(port))


def _image_output(tree, image, kind, *, output_size=None):
    node = tree.nodes.new("CompositorNodeImage")
    node.image = image
    output = node.outputs[0]
    if output_size is not None:
        output = storage.scale_color_output(tree, output, size=output_size)
    if kind == "RGBA":
        return output
    split = tree.nodes.new("CompositorNodeSeparateColor")
    tree.links.new(output, split.inputs[0])
    if kind == "VALUE":
        return split.outputs[0]
    vector = tree.nodes.new("ShaderNodeCombineXYZ")
    for index in range(3):
        tree.links.new(split.outputs[index], vector.inputs[index])
    return vector.outputs[0]


def _evaluate(plan, resolved, channels):
    """Evaluate nontransparent compositor branches with the captured source passes."""
    outputs = {}
    req = plan.request
    owner = req.graph.scene
    try:
        with ExitStack() as cleanup, TemporaryDirectory(prefix="blender-cache-composite-") as folder:
            cleanup.callback(storage.apply_scene, owner)
            cleanup.enter_context(_at_frame(owner, req.frame, req.subframe))
            storage.apply_scene(owner, final=req.final, viewport=False)
            isolated = IsolatedCompositor(plan, resolved, cleanup)
            scene = bpy.data.scenes.new("Cache Compositor Evaluation")
            camera = bpy.data.cameras.new("Cache Evaluation Camera")
            camera_object = bpy.data.objects.new("Cache Evaluation Camera", camera)
            cleanup.callback(bpy.data.cameras.remove, camera)
            cleanup.callback(bpy.data.objects.remove, camera_object)
            cleanup.callback(bpy.data.scenes.remove, scene)
            scene.collection.objects.link(camera_object)
            scene.camera = camera_object
            scene.render.engine = "BLENDER_EEVEE"
            scene.render.use_sequencer = False
            scene.render.compositor_precision = "FULL"
            scene.eevee.taa_render_samples = 1
            for name, value in _render_geometry(owner, None).items():
                setattr(scene.render, name, value)
            scene.render.fps = owner.render.fps
            scene.render.fps_base = owner.render.fps_base
            if plan.viewport_domains:
                sizes = [plan.viewport_domains[channel].sample_size for channel in channels]
                scene.render.resolution_x = max(width for width, _height in sizes)
                scene.render.resolution_y = max(height for _width, height in sizes)
                scene.render.resolution_percentage = 100
                scene.render.pixel_aspect_x = scene.render.pixel_aspect_y = 1.0
                scene.render.use_border = scene.render.use_crop_to_border = False
            scene.frame_set(req.frame, subframe=req.subframe)
            scene.compositing_node_group = isolated.root
            output = _group_output(isolated.root)
            if output is None:
                output = isolated.root.nodes.new("NodeGroupOutput")
            paths = {}
            for index, key in enumerate(channels):
                port, item = plan.channels[key]
                source = isolated.export(port, resolved.get(port))
                directory = Path(folder) / str(index)
                directory.mkdir()
                _capture_file_output(isolated.root, source, directory, item)
                paths[key] = (directory, item)
                if index == 0:
                    # Force the root output to use the branch under capture as well.
                    slot = isolated.root.interface.new_socket(name="Cache Evaluation", in_out="OUTPUT",
                                                               socket_type="NodeSocketColor")
                    isolated.root.interface.move(slot, 0)
                    isolated.root.links.new(source, _socket(output.inputs, slot.identifier))
            if "FINISHED" not in bpy.ops.render.render(scene=scene.name, write_still=False):
                raise RuntimeError("The capture compositor did not finish")
            for key, (directory, item) in paths.items():
                files = list(directory.glob("*.exr"))
                if len(files) != 1:
                    raise RuntimeError("The capture render did not write all requested EXRs")
                percent = plan.channel_percent[key]
                options = {} if percent == 100 else {"percent": percent}
                outputs[key] = _load_packed_exr(files[0], req.frame, item, **options)
                if not plan.viewport_domains:
                    outputs[key]["cache_domain_restored"] = True
    except BaseException:
        storage._owned_remove(outputs.values())
        raise
    return outputs


def _pass_union(plans):
    requested_passes = defaultdict(dict)
    for plan in plans:
        for value in plan.leaves.values():
            if isinstance(value, tuple):
                requested_passes[value[0]][value[1]] = None
    return requested_passes


def _capture_plans(requests, continue_on_error, *, require_prepared_inputs=False):
    plans = []
    for req in requests:
        try:
            sync_cache_channels(req.cache)
            plan = Plan(req, require_prepared_inputs=require_prepared_inputs)
            if (req.viewport is not None or req.domain is not None) and not plan.viewport_domains:
                storage.clear_viewport(req.cache, scene=req.graph.scene)
                continue
            plans.append(plan)
        except (RuntimeError, ValueError, ReferenceError) as error:
            if not continue_on_error:
                raise
            _record_error(req, error)
    return plans


def _capture_batch(requests, owned, *, continue_on_error=False, rendered=None, all_passes=None):
    plans = _capture_plans(requests, continue_on_error, require_prepared_inputs=True)
    requested_passes = _pass_union(plans)
    if rendered is None:
        rendered = {}
    failures = {}
    for source, passes in requested_passes.items():
        try:
            existing = rendered.setdefault(source, {})
            union = all_passes.get(source, ()) if all_passes is not None else ()
            missing = tuple(item for item in dict.fromkeys((*union, *passes)) if item not in existing)
            if missing:
                additional = _read_passes(source, missing)
                _hold_images(owned, additional.values())
                existing.update(additional)
        except (RuntimeError, ValueError, ReferenceError) as error:
            if not continue_on_error:
                raise
            failures[source] = error
    evaluated = {}
    completed = []
    for plan in plans:
        req = plan.request
        try:
            resolved = {}
            for port, value in plan.leaves.items():
                if isinstance(value, tuple):
                    if value[0] in failures and value[1] not in rendered[value[0]]:
                        raise failures[value[0]]
                    resolved[port] = rendered[value[0]][value[1]]
                else:
                    resolved[port] = value
            captured = {}
            composite = defaultdict(list)
            for key, (port, item) in plan.channels.items():
                direct = plan.direct(port, item.socket_type)
                if direct is not None and resolved[direct].packed_file and (
                    direct not in plan.legacy_sizes or isinstance(plan.leaves[direct], tuple)
                ):
                    captured[key] = resolved[direct]
                    continue
                identity = plan.composite_key(port, item.socket_type, resolved, key)
                if identity in evaluated:
                    captured[key] = evaluated[identity]
                else:
                    composite[identity].append(key)
            if composite:
                processed = _evaluate(plan, resolved, [keys[0] for keys in composite.values()])
                _hold_images(owned, processed.values())
                for identity, keys in composite.items():
                    image = evaluated[identity] = processed[keys[0]]
                    captured.update((key, image) for key in keys)
            _hold_images(owned, captured.values())
            completed.append((plan, captured))
        except (RuntimeError, ValueError, ReferenceError) as error:
            if not continue_on_error:
                raise
            _record_error(req, error)
    # A ready wave observes one graph state. Publishing any cache earlier
    # could change upstream playback or invalidate a sibling before evaluation.
    yield from completed


def _record_error(req, error):
    pointer = req.cache.as_pointer()
    now = monotonic()
    for key, until in tuple(_failed.items()):
        if until <= now:
            del _failed[key]
    _errors[pointer] = str(error)
    _failed[(pointer, req.frame)] = now + 15.0
    log("capture_failed", node=req.cache.name, scene=req.graph.scene.name, frame=req.frame,
        error=str(error))


def capture_error(cache):
    return _errors.get(cache.as_pointer())


def forget_cache_error(cache):
    pointer = cache.as_pointer()
    _errors.pop(pointer, None)
    for key in tuple(_failed):
        if key[0] == pointer:
            del _failed[key]


def _capture_and_store(requests, *, continue_on_error=False, bake_job=None):
    global _busy
    if bake.active_bake() is not bake_job:
        raise RuntimeError("Wait for the current caching job to finish")
    if _busy or (_formal and not _preparing) or bpy.app.is_job_running("RENDER"):
        raise RuntimeError("Wait for the current render to finish")
    _busy = True
    owned = {}
    outputs = {}
    rendered = {}
    try:
        with storage.internal(), viewport_status.computing():
            all_passes = _pass_union(_capture_plans(requests, continue_on_error))
            for ready in _ordered_batches(requests):
                for plan, images in _capture_batch(
                    ready, owned, continue_on_error=continue_on_error, rendered=rendered, all_passes=all_passes,
                ):
                    req = plan.request
                    try:
                        if plan.viewport_domains:
                            storage.store_viewport(req.cache, req.graph.scene, req.frame, req.subframe, req.viewport,
                                                   images, plan.viewport_domains)
                        else:
                            storage.store(req.cache, req.graph.scene, req.frame, images,
                                          full_resolution=_is_full(plan),
                                          resolution_signature=_resolution_signature(req),
                                          bake_signature=bake._signature(req.cache, req.graph), subframe=req.subframe,
                                          protected=bake_job._protected if bake_job else ())
                    except (RuntimeError, ValueError, ReferenceError) as error:
                        if not continue_on_error:
                            raise
                        _record_error(req, error)
                        continue
                    outputs[req.cache] = (plan, images)
                    _errors.pop(req.cache.as_pointer(), None)
                    _failed.pop((req.cache.as_pointer(), req.frame), None)
            for scene in {req.graph.scene for req in requests}:
                storage.apply_scene(scene)
    finally:
        try:
            with storage.internal():
                storage.prune_backing_trees()
                _release_images(owned, storage.viewport_images())
                _update_view_layer()
        finally:
            _busy = False
            redraw()
    return outputs


def _is_full(plan):
    req = plan.request
    if req.final:
        return True
    for port, value in plan.leaves.items():
        if port.node.bl_idname != PASS_CACHE_NODE_ID or value is None:
            continue
        if not isinstance(value, tuple) and value.get("cache_viewport_image"):
            return False
        for record in storage.records(port.node, req.graph.scene).values():
            if value in record.images.values():
                if not record.full_resolution:
                    return False
    return plan.sample_percent == 100 and not plan.viewport_domains


def _resolution_signature(request):
    settings = []
    original = []
    owner = request.graph.scene
    for scene, layer in resolution_sources(request.cache, owner, graph=request.graph):
        base = request.graph.layer_base(request.cache, scene, layer)
        size = storage.render_output_size(owner, base=base)
        settings.append((scene.name, layer.name, size))
        if base is not None:
            original.append((scene.name, layer.name, _render_geometry(owner, base)))
    signature = settings or [(owner.name, "", storage.render_output_size(owner))]
    if request.graph.split_resolution(request.cache):
        signature = {"sources": signature, "geometry": _render_geometry(owner, None), "original": original}
    return json.dumps(signature, ensure_ascii=False, separators=(",", ":"))


def _upstream_requirements(request, pending):
    graph = request.graph
    inputs = [item for item in request.cache.inputs if request.channels is None
              or item.identifier in request.channels]
    todo = [Port(path, item) for path in graph.occurrences[request.cache] for item in inputs]
    seen = set()
    required = set()
    while todo:
        port = todo.pop()
        if port in seen:
            continue
        seen.add(port)
        node = port.node
        if (port.socket.is_output and node.bl_idname == PASS_CACHE_NODE_ID
            and not node.mute and node.mode != "BYPASS"):
            if node.mode == "MANUAL":
                if request.exact_manual_inputs and node.auto_fill_render_frames:
                    frame = request.frame
                else:
                    frames = storage.frames(node, graph.scene)
                    frame = min(frames, key=lambda candidate: (abs(request.frame - candidate), candidate)) if frames else None
                if frame is not None:
                    key = node, frame
                    if request.final and (pending is None or key in pending):
                        required.add(key)
                continue
            key = node, request.frame
            if not request.final and key in pending:
                required.add(key)
                continue
        todo.extend(graph.predecessors(port))
    return required


def _ordered_batches(requests):
    pending = {(req.cache, req.frame): req for req in requests}
    dependencies = {key: _upstream_requirements(req, pending) for key, req in pending.items()}
    while pending:
        ready = [key for key in pending if not dependencies[key] & pending.keys()]
        if not ready:
            raise ValueError("Resolve the cyclic dependencies between compositor caches")
        yield tuple(pending.pop(key) for key in ready)


def refresh(cache, *, scene=None):
    owner = scene or bpy.context.scene
    graph = _graph_for(cache, owner)
    viewport = viewport_follow.reference(cache, owner)
    if viewport is not None and not storage.viewport_eligible(cache, owner, viewport, graph=graph):
        viewport = None
    request = Request(cache, graph, owner.frame_current, owner.frame_subframe, viewport=viewport)
    plan, images = _capture_and_store((request,))[cache]
    result = {}
    for key, (port, item) in plan.channels.items():
        direct = plan.direct(port, item.socket_type)
        identifier = direct.socket.identifier if direct is not None else item.identifier
        result[identifier if identifier not in result else key] = images[key]
    return result


def render_paused(*, include_bake=True):
    return (
        (include_bake and bake.active_bake() is not None) or _formal
        or _preparing or _formal_restore is not None
        or (not _busy and bpy.app.is_job_running("RENDER"))
    )


def live_viewports_paused(scene, windows=None):
    """Pause auto-capture only when this scene has exclusively Solid/Wireframe views."""
    if bpy.app.background or scene is None:
        return False
    if windows is None:
        manager = getattr(bpy.context, "window_manager", None)
        windows = manager.windows if manager else ()
    modes = {
        area.spaces.active.shading.type
        for window in windows if window.scene == scene and window.screen is not None
        for area in window.screen.areas if area.type == "VIEW_3D"
    }
    return bool(modes) and modes <= {"SOLID", "WIREFRAME"}


def _defer_viewport_capture(scene):
    if scene.compositing_node_group is not None:
        _viewport_deferred.add(scene)
    _queues.pop(scene, None)
    _edits.pop(scene, None)
    _scrub.pop(scene, None)


def request(scene):
    viewport_follow.mark_dirty()
    if live_viewports_paused(scene):
        _defer_viewport_capture(scene)
    else:
        _edits[scene] = monotonic()


def _timeline_moving(screens):
    return any(screen.is_scrubbing or screen.is_animation_playing for screen in screens)


def hold_live(cache):
    """Keep the displayed image while a release-triggered Live refresh is deferred."""
    if bpy.app.background or cache.mode != "LIVE" or cache.mute or not cache.on_mouse_up:
        return False
    manager = getattr(bpy.context, "window_manager", None)
    windows = tuple(manager.windows) if manager else ()
    return (interaction.mouse_held() is not False or interaction.transforming(windows)
            or _timeline_moving(window.screen for window in windows if window.screen))


@persistent
def _frame_changed(scene, _depsgraph=None):
    if storage.is_internal() or _busy or render_paused() or scene.compositing_node_group is None:
        return
    if live_viewports_paused(scene):
        _defer_viewport_capture(scene)
    else:
        _queues.setdefault(scene, {})[(scene.frame_current, scene.frame_subframe)] = None


def _tick():
    from . import live_refresh, manual_refresh, resident

    if _busy or storage.history_pending() or render_paused():
        return 0.15
    windows = tuple(bpy.context.window_manager.windows) if bpy.context.window_manager else ()
    manual_refresh.poll()
    graphs = {}

    def graph_for(scene):
        if scene not in graphs:
            graphs[scene] = Graph(scene)
        return graphs[scene]

    viewport_follow.poll(windows, graph_for)
    live_refresh.poll(windows)
    resident.resume_rendered_views(windows, graph_for)
    resident.pump(windows)
    if live_refresh.working() or manual_refresh.working():
        return 0.04
    if not (_queues or _edits or _scrub or _viewport_deferred or viewport_follow.watching()):
        return 0.04 if resident.working() else 0.15
    viewport_scenes = viewport_follow.pending_scenes()
    held = interaction.mouse_held()
    transforming = interaction.transforming(windows)
    for scene in set(_queues) | set(_edits) | set(_scrub) | _viewport_deferred | viewport_scenes:
        screens = [window.screen for window in windows if window.scene == scene and window.screen is not None]
        if not screens or scene.compositing_node_group is None:
            _queues.pop(scene, None)
            _edits.pop(scene, None)
            _scrub.pop(scene, None)
            _viewport_deferred.discard(scene)
            continue
        if live_viewports_paused(scene, windows):
            _defer_viewport_capture(scene)
            continue
        resumed = scene in _viewport_deferred
        _viewport_deferred.discard(scene)
        edit_time = _edits.pop(scene, None)
        settle_until = _scrub.get(scene, 0)
        # Platforms without a physical mouse query still coalesce edits from
        # continuous controls. Blender reports Timeline gestures independently.
        if held is None and edit_time is not None:
            settle_until = edit_time + _EDIT_SETTLE_SECONDS
        moving = held is True or transforming or _timeline_moving(screens) or monotonic() < settle_until
        queued = _queues.setdefault(scene, {})
        now = scene.frame_current, scene.frame_subframe
        landing = not moving and scene in _scrub
        if landing:
            _scrub.pop(scene)
        # Changes to the scene are evaluated at the newest state of the current
        # frame. The separate frame queue keeps per-frame Timeline behavior.
        if resumed:
            queued.clear()
        when = now if edit_time is not None or landing or resumed else next(iter(queued), None)
        queued.pop(when, None)
        if not queued:
            _queues.pop(scene, None)
        if when is None:
            if scene not in viewport_scenes or not tuple(viewport_follow.ready(scene, moving, monotonic())):
                continue
        graph = graph_for(scene)
        live = [cache for cache in graph.occurrences if cache.mode == "LIVE" and not cache.mute]
        if resumed:
            # A stored current frame may already be valid. Switch to it without
            # rendering, even though paused playback kept a different image.
            for cache in live:
                if storage.has_valid_frame(cache, scene, now[0]):
                    storage.apply(cache, scene, graph=graph)
        if when is not None and moving and any(cache.on_mouse_up for cache in live):
            _scrub[scene] = settle_until
        if when == now:
            viewport_follow.request_frame(scene)
        candidates = [cache for cache in live
                      if when is not None and (not cache.on_mouse_up or (when == now and not moving))]
        release_time = monotonic()
        followed = set()
        tasks = []
        for cache, viewport in viewport_follow.ready(scene, moving, release_time):
            viewport_follow.complete(cache)
            requested, _native = graph.live_channels(cache)
            if not requested:
                storage.apply(cache, scene, graph=graph)
                continue
            if not storage.viewport_eligible(cache, scene, viewport, graph=graph, channels=requested):
                storage.clear_viewport(cache, scene=scene)
                continue
            followed.add(cache)
            if (not resident.queue(cache, graph, *now, viewport=viewport)
                    and not storage.viewport_valid(cache, scene, now[0], viewport, channels=requested)
                    and _failed.get((cache.as_pointer(), now[0]), 0) < release_time):
                tasks.append(Request(cache, graph, *now, viewport=viewport, automatic=True))
        for cache in candidates:
            if cache in followed:
                continue
            requested, _native = graph.live_channels(cache)
            if not requested:
                storage.apply(cache, scene, graph=graph)
                continue
            viewport = viewport_follow.reference(cache, scene)
            if viewport and storage.viewport_eligible(cache, scene, viewport, graph=graph, channels=requested):
                # A following cache only captures the current view and time.
                continue
            if (not resident.queue(cache, graph, *now)
                    and not storage.has_valid_frame(cache, scene, when[0], channels=requested, subframe=when[1])
                    and _failed.get((cache.as_pointer(), when[0]), 0) < release_time):
                tasks.append(Request(cache, graph, *when, automatic=True))
        if tasks:
            live_refresh.start(tasks)
            return 0.05
    return 0.04 if resident.working() else 0.10


def _clear_requests():
    _queues.clear()
    _edits.clear()
    _scrub.clear()
    _viewport_deferred.clear()
    _errors.clear()
    _failed.clear()


@persistent
def _reset(_dummy):
    _clear_requests()
    viewport_follow.reset()
    if not bpy.app.background and bpy.context.scene:
        request(bpy.context.scene)


@persistent
def _render_init(scene):
    global _formal
    if _busy or _preparing:
        return
    from . import live_refresh, resident

    live_refresh.cancel(requeue=True)
    resident.stop()
    _formal = True
    storage.apply_scene(scene, final=True)
    redraw()


@persistent
def _render_pre(scene):
    if _formal and not _busy and not _preparing:
        storage.apply_scene(scene, final=True)


def _finish():
    global _formal, _finishing, _formal_restore
    if bpy.app.is_job_running("RENDER"):
        return 0.1
    with storage.internal():
        if _formal_restore is not None:
            _formal_restore.close()
            _formal_restore = None
        storage.clear_temporary()
        _update_view_layer()
    _formal = _finishing = False
    if not bpy.app.background:
        for scene in {window.scene for window in bpy.context.window_manager.windows}:
            request(scene)
    redraw()
    return None


@persistent
def _render_done(_scene):
    global _finishing
    if _busy or _preparing or not _formal or _finishing:
        return
    _finishing = True
    if not bpy.app.background:
        bpy.app.timers.register(_finish, first_interval=0.1)
    else:
        _finish()


def formal_animation_frames(scene):
    return range(scene.frame_start, scene.frame_end + 1, scene.frame_step)


def _ready_for_exact_frame(scene, record, *, subframe, signature, channels):
    if not (record and record.valid and record.full_resolution and record.subframe == subframe and channels):
        return False
    if record.resolution_signature and record.resolution_signature != signature:
        return False
    size = None if record.resolution_signature else storage.render_output_size(scene)
    return all(
        (image := record.images.get(channel)) is not None and image.packed_file and image.packed_file.size > 0
        and (size is None or tuple(image.size) == size)
        for channel in channels
    )


def _manual_upgrades(graph, cache_scope, output_times):
    scene = graph.scene
    exact_manual_inputs = output_times is not None
    pending = [
        (cache, time)
        for cache in graph.occurrences
        if cache.mode == "MANUAL" and not cache.mute and (cache_scope is None or cache in cache_scope)
        for time in (output_times if exact_manual_inputs and cache.auto_fill_render_frames else (None,))
    ]
    visited, metadata, planned, subframes = set(), {}, {}, {}
    while pending:
        cache, time = pending.pop()
        key = cache, time
        if key in visited or cache not in graph.occurrences:
            continue
        visited.add(key)
        if cache not in metadata:
            records = storage.records(cache, scene)
            signature = _resolution_signature(Request(cache, graph, scene.frame_current))
            channels = {socket.identifier for socket in cache.inputs if _inputs(socket)}
            metadata[cache] = records, signature, channels
        records, signature, channels = metadata[cache]
        if time is None:
            times = ((frame, record.subframe) for frame, record in records.items()
                     if not record.full_resolution or
                     (record.resolution_signature and record.resolution_signature != signature))
        else:
            frame, subframe = time
            if subframes.setdefault((cache, frame), subframe) != subframe:
                raise ValueError("Manual cache requires different subframes for the same frame")
            times = () if _ready_for_exact_frame(scene, records.get(frame), subframe=subframe,
                                                signature=signature, channels=channels) else (time,)
        for frame, subframe in times:
            previous = planned.get((cache, frame))
            if previous:
                if previous.subframe != subframe:
                    raise ValueError("Manual cache requires different subframes for the same frame")
                continue
            request = Request(cache, graph, frame, subframe, final=True, exact_manual_inputs=exact_manual_inputs)
            planned[cache, frame] = request
            if cache_scope is not None or exact_manual_inputs:
                # Packed downstream frames cut off this search. Only an
                # actual rebuild may request additional upstream snapshots.
                for upstream, source_frame in _upstream_requirements(request, None):
                    source_time = ((source_frame, subframe)
                                   if exact_manual_inputs and upstream.auto_fill_render_frames else None)
                    pending.append((upstream, source_time))
    return tuple(planned.values())


def prepare_final(scene, *, cache_scope=None, output_times=None, defer_promotion=False):
    """Build missing project-resolution Manual snapshots for the requested caches."""
    global _preparing
    if bake.active_bake() is not None:
        raise RuntimeError("Wait for the current caching job to finish")
    if _busy or render_paused():
        raise RuntimeError("Wait for the current render to finish")
    requests = _manual_upgrades(Graph(scene), cache_scope, output_times)
    owned = {}
    retained = set()
    upgrades = []
    rendered = {}
    _preparing = True
    try:
        with storage.internal(), viewport_status.computing(bool(requests), clear_before_render=True):
            all_passes = _pass_union(_capture_plans(requests, False))
            for ready in _ordered_batches(requests):
                for plan, images in _capture_batch(ready, owned, rendered=rendered, all_passes=all_passes):
                    req = plan.request
                    upgrades.append((req.cache, scene, req.frame, images))
                    storage.store(req.cache, scene, req.frame, images, full_resolution=True,
                                  temporary=True, resolution_signature=_resolution_signature(req), subframe=req.subframe)
            temporary = not storage.can_store_upgrades(upgrades)
            storage.apply_scene(scene, final=True)
            if not temporary and not defer_promotion:
                storage.promote_upgrades(upgrades)
                storage.clear_temporary()
                storage.apply_scene(scene, final=True)
            else:
                retained.update(image for _, _, _, images in upgrades for image in images.values())
        log("formal_prepare", scene=scene.name, upgrades=len(upgrades), temporary=temporary)
        if defer_promotion:
            return upgrades if not temporary else ()
    except BaseException:
        retained.clear()
        with storage.internal():
            storage.clear_temporary()
            storage.apply_scene(scene)
        raise
    finally:
        try:
            with storage.internal():
                storage.prune_backing_trees()
                _release_images(owned, retained)
                _update_view_layer()
        finally:
            _preparing = False


def _enable_live_sources(scene, restore):
    from .render_layers import final_cache_outputs

    graph = Graph(scene)
    sources = set()
    outputs = final_cache_outputs(graph)
    if outputs is None:
        todo = [Port(path, socket)
                for cache, paths in graph.occurrences.items() if cache.mode == "LIVE" and not cache.mute
                for path in paths for socket in cache.inputs]
    else:
        todo = [port for port in outputs if port.node.mode == "LIVE"]
    seen = set()
    while todo:
        port = todo.pop()
        if port in seen:
            continue
        seen.add(port)
        node = port.node
        if port.socket.is_output and not node.mute:
            if node.bl_idname == _RENDER_LAYERS:
                sources.add(_source(graph, node))
                continue
            if node.bl_idname == PASS_CACHE_NODE_ID and node.mode == "MANUAL":
                continue
        todo.extend(graph.predecessors(port))
    with storage.internal():
        for owner, layer in sources:
            if not layer.use:
                restore.callback(setattr, layer, "use", False)
                layer.use = True
            if owner.render.use_single_layer:
                restore.callback(setattr, owner.render, "use_single_layer", True)
                owner.render.use_single_layer = False


def render_final(*, animation=False, write_still=False, invoke=False, use_viewport=False):
    """Prepare Manual snapshots, then use Blender's normal render operator."""
    from .render_layers import final_manual_caches, skip_cached_layers, use_safe_compositor_device
    from . import batch_render, live_refresh, resident
    from .ui import preferences

    global _formal_restore, _preparing
    scene = bpy.context.scene
    if not render_paused():
        live_refresh.cancel(requeue=True)
        resident.stop()
    times = (tuple((frame, 0.0) for frame in formal_animation_frames(scene)) if animation
             else ((scene.frame_current, scene.frame_subframe),))
    space = bpy.context.space_data
    local_camera = (use_viewport and space and space.type == "VIEW_3D" and space.use_local_camera
                    and space.camera != scene.camera)
    prefs = preferences()
    batch = bool(prefs and prefs.batch_render_by_view_layer)
    if batch and local_camera:
        raise ValueError("Turn off Render Each View Layer Before Compositing the Animation when rendering with a local viewport camera.")
    upgrades = prepare_final(scene, cache_scope=final_manual_caches(Graph(scene)), output_times=times,
                             defer_promotion=True)
    _formal_restore = ExitStack()
    try:
        with ExitStack() as playback:
            if animation:
                from . import animation as animated_playback
                with storage.internal():
                    animated_playback.prepare(scene, playback if batch else _formal_restore)
            else:
                storage.apply_scene(scene, final=True)
            if batch:
                _preparing = True
                try:
                    with storage.internal(), viewport_status.computing():
                        batch_render.prepare(scene, times, _formal_restore)
                finally:
                    _preparing = False
        if not batch:
            _enable_live_sources(scene, _formal_restore)
            skip_cached_layers(scene, _formal_restore, animation=animation)
        if upgrades:
            storage.promote_upgrades(upgrades)
        use_safe_compositor_device(scene, _formal_restore)
        result = bpy.ops.render.render("INVOKE_DEFAULT" if invoke else "EXEC_DEFAULT",
                                       animation=animation, write_still=write_still, use_viewport=use_viewport)
    except BaseException:
        _finish()
        raise
    if "RUNNING_MODAL" not in result:
        _finish()
    return result


class RENDER_OT_pass_cache_render(bpy.types.Operator):
    bl_idname = "render.pass_cache_render"
    bl_label = "Render with Compositor Caches"
    bl_translation_context = CONTEXT
    bl_options = {"INTERNAL"}

    animation: BoolProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, context):
        from .ui import preferences

        prefs = preferences(context)
        if prefs is not None and prefs.batch_render_by_view_layer and context.scene.compositing_node_group:
            return True
        graph = Graph(context.scene)
        return any(cache.mode != "BYPASS" and not cache.mute
                   for cache in graph.occurrences)

    def invoke(self, context, event):
        try:
            status = render_final(animation=self.animation, invoke=True, use_viewport=True)
            return {"FINISHED"} if "RUNNING_MODAL" in status else status
        except (RuntimeError, ValueError) as error:
            self.report({"ERROR"}, report_text(str(error)))
            return {"CANCELLED"}

    def execute(self, context):
        try:
            return render_final(animation=self.animation)
        except (RuntimeError, ValueError) as error:
            self.report({"ERROR"}, report_text(str(error)))
            return {"CANCELLED"}


def _draw_render_menu(menu, context):
    if not RENDER_OT_pass_cache_render.poll(context):
        return
    operator = RENDER_OT_pass_cache_render.bl_idname
    menu.layout.operator(operator, text="Render Image with Caches", text_ctxt=CONTEXT,
                         icon="RENDER_STILL").animation = False
    menu.layout.operator(operator, text="Render Animation with Caches", text_ctxt=CONTEXT,
                         icon="RENDER_ANIMATION").animation = True
    menu.layout.separator()


_HANDLERS = (
    (bpy.app.handlers.frame_change_post, _frame_changed),
    (bpy.app.handlers.load_post, _reset),
    (bpy.app.handlers.render_init, _render_init),
    (bpy.app.handlers.render_pre, _render_pre),
    (bpy.app.handlers.render_complete, _render_done),
    (bpy.app.handlers.render_cancel, _render_done),
)


def register():
    bpy.utils.register_class(RENDER_OT_pass_cache_render)
    for handlers, callback in _HANDLERS:
        handlers.append(callback)
    if bpy.app.background:
        return
    bpy.app.timers.register(viewport_follow.reset)
    viewport_status.register()
    bpy.types.TOPBAR_MT_render.prepend(_draw_render_menu)
    window_manager = getattr(bpy.context, "window_manager", None)
    keyconfig = window_manager.keyconfigs.addon if window_manager else None
    if keyconfig is not None:
        keymap = keyconfig.keymaps.new(name="Screen", space_type="EMPTY")
        for animation in (False, True):
            item = keymap.keymap_items.new(RENDER_OT_pass_cache_render.bl_idname, "F12", "PRESS",
                                           ctrl=animation, head=True)
            item.properties.animation = animation
            _keymaps.append((keymap, item))
    bpy.app.timers.register(_tick, persistent=True)
    scene = getattr(bpy.context, "scene", None)
    if scene:
        request(scene)


def unregister():
    from .render_layers import restore_render_settings

    restore_render_settings()
    viewport_status.unregister()
    for timer in (_tick, _finish, viewport_follow.reset):
        if bpy.app.timers.is_registered(timer):
            bpy.app.timers.unregister(timer)
    for keymap, item in _keymaps:
        keymap.keymap_items.remove(item)
    _keymaps.clear()
    if not bpy.app.background:
        bpy.types.TOPBAR_MT_render.remove(_draw_render_menu)
    for handlers, callback in _HANDLERS:
        if callback in handlers:
            handlers.remove(callback)
    bpy.utils.unregister_class(RENDER_OT_pass_cache_render)
    _reset(None)
