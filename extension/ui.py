# SPDX-License-Identifier: GPL-3.0-or-later

"""Cache preferences, node controls and frame markers for Blender 5.2."""

from datetime import datetime
from os import getpid
from pathlib import Path
from tempfile import gettempdir

import blf
import bpy
from bpy.props import BoolProperty, IntProperty, StringProperty

from .i18n import CONTEXT, KEEP_RESOLUTION_TIP, interface_text, usage_text


_PASS_CACHE = "CompositorNodeRenderPassCache"
_VOLUME_CACHE = "CompositorNodeVolumeCache"
_CACHE_TYPES = {_PASS_CACHE, _VOLUME_CACHE}
_CACHE_LIMIT_MIB = 1024
_MIB = 1024 * 1024
_LOG_PATH = Path(gettempdir()) / "blender-compositor-cache.log"
_LOG_BYTES = 2 * _MIB
_LOG_LINE_CHARS = 2048
_LOG_PID = getpid()
_DEBUG_LOG_DEFAULT = False
_VIEW_LAYER_RESOLUTION = "compositor_cache_resolution_percentage"
_SCENE_RESOLUTION = "compositor_cache_resolution_percentage"
_RESOLUTION_DESCRIPTION = "Render the cache at the scene resolution multiplied by the scene resolution percentage and this scale, then resample for output. When Follow Viewport Zoom is enabled, render at the viewport resolution multiplied by this scale"
_draw_handlers = []
_last_selection = ()
_draw_dependencies = None


def preferences(context=None):
    context = context or bpy.context
    user_preferences = getattr(context, "preferences", None)
    addon = user_preferences.addons.get(__package__) if user_preferences is not None else None
    return addon.preferences if addon is not None else None


def cache_limit_bytes():
    prefs = preferences()
    return (prefs.cache_limit_mib if prefs is not None else _CACHE_LIMIT_MIB) * _MIB


def debug_log_enabled():
    prefs = preferences()
    return prefs.debug_log if prefs is not None else _DEBUG_LOG_DEFAULT


def log(event, **fields):
    """Append and close the log before returning to the caller."""
    if not debug_log_enabled():
        return
    values = " ".join(f"{key}={value!r}" for key, value in fields.items())
    timestamp = datetime.now().isoformat(timespec="milliseconds")
    line = f"{timestamp} {event} pid={_LOG_PID} {values}"
    line = (line[:_LOG_LINE_CHARS] + "\n").encode("utf-8", errors="backslashreplace")
    try:
        if _LOG_PATH.exists() and _LOG_PATH.stat().st_size + len(line) > _LOG_BYTES:
            _LOG_PATH.replace(_LOG_PATH.with_suffix(".log.1"))
        with _LOG_PATH.open("ab") as output:
            output.write(line)
    except OSError:
        # Logging can fail independently of caching.
        pass


def _timeline_area(area):
    if area.type == "DOPESHEET_EDITOR":
        return area.spaces.active.mode == "TIMELINE"
    return area.type == "GRAPH_EDITOR" and area.spaces.active.mode == "FCURVES"


def redraw():
    """Refresh the cache UI when a cache or the preview preference changes."""
    window_manager = getattr(bpy.context, "window_manager", None)
    if window_manager is None:
        return
    for window in window_manager.windows:
        if window.screen is None:
            continue
        for area in window.screen.areas:
            if _timeline_area(area) or area.type == "NODE_EDITOR":
                area.tag_redraw()


def _overlays_changed(_self, _context):
    redraw()


def _budget_changed(_self, _context):
    from . import storage

    storage.trim_to_limit()


def _preferences_text(layout, context, message, *, translate=True):
    pending = interface_text(message) if translate else message
    scale = context.preferences.system.ui_scale or context.preferences.view.ui_scale or 1.0
    style = next(iter(context.preferences.ui_styles), None)
    blf.size(0, (style.widget.points if style is not None else 11) * scale)
    width = max(40 * scale, getattr(context.region, "width", 700) - 88 * scale)
    column = layout.column(align=True)
    while pending:
        end = max(1, _fitting_prefix(pending, width))
        if end < len(pending):
            boundary = pending.rfind(" ", 0, end + 1)
            if boundary > end * 0.75:
                end = boundary
        column.label(text=pending[:end].rstrip(), translate=False)
        pending = pending[end:].lstrip()




class CACHE_Preferences(bpy.types.AddonPreferences):
    bl_idname = __package__

    cache_limit_mib: IntProperty(
        name="Cache Budget (MiB)",
        description="Maximum cache size shared by all cache nodes in this file",
        translation_context=CONTEXT,
        min=1,
        soft_max=32768,
        default=_CACHE_LIMIT_MIB,
        update=_budget_changed,
    )
    show_cache_overlay: BoolProperty(
        name="Show Compositor Cache Frames",
        description="Show the selected cache node’s cached frames on the Timeline",
        translation_context=CONTEXT,
        default=True,
        update=_overlays_changed,
    )
    debug_log: BoolProperty(
        name="Debug Log",
        description="Write a bounded plain-text log of cache activity",
        translation_context=CONTEXT,
        default=_DEBUG_LOG_DEFAULT,
    )
    batch_render_by_view_layer: BoolProperty(
        name="Render Each View Layer Before Compositing the Animation",
        description="Render all required frames of each view layer in sequence, then composite frame by frame. This reduces scene and layer switches and reuses render data.\nThis can speed up animations with multiple scenes or view layers, long setup times or mostly static objects.\nIt may slow down single frames, simple scenes, fast renders, scenes with extensive geometry changes, high resolutions, many passes or slow disk I/O.\nIntermediate renders require extra temporary disk space.",
        translation_context=CONTEXT,
        default=False,
    )

    def draw(self, context):
        layout = self.layout
        layout.prop(self, "cache_limit_mib", text_ctxt=CONTEXT)
        layout.prop(self, "show_cache_overlay", text_ctxt=CONTEXT)
        layout.prop(self, "batch_render_by_view_layer", text_ctxt=CONTEXT)
        layout.prop(self, "debug_log", text_ctxt=CONTEXT)
        if self.debug_log:
            path = layout.operator("wm.path_open", icon="FILE_FOLDER", text="Open Log Folder", text_ctxt=CONTEXT)
            path.filepath = str(_LOG_PATH.parent)
            layout.label(text=_LOG_PATH.name, translate=False)
        layout.separator()

        guide = layout.box()
        guide.label(text="Using Compositor Frame Cache", icon="INFO", text_ctxt=CONTEXT)
        for paragraph in usage_text().splitlines():
            _preferences_text(guide, context, paragraph, translate=False)

        layout.separator()
        layout.label(text="Author: 地球虫子 (EarthBugs)", text_ctxt=CONTEXT)
        homepage = layout.operator("wm.url_open", text="Bilibili Homepage", icon="URL", text_ctxt=CONTEXT)
        homepage.url = "https://space.bilibili.com/4708292"
        github = layout.operator("wm.url_open", text="GitHub Repository", icon="URL", text_ctxt=CONTEXT)
        github.url = "https://github.com/EarthBugs/blender_compositor_frame_cache"
        artstation = layout.operator("wm.url_open", text="ArtStation (EarthBugs)", icon="URL", text_ctxt=CONTEXT)
        artstation.url = "https://www.artstation.com/earthbugs"
        layout.label(text="Xiaohongshu @地球虫子", text_ctxt=CONTEXT)


def _context_cache(context, node_name):
    tree = getattr(context.space_data, "edit_tree", None)
    node = tree.nodes.get(node_name) if tree is not None and tree.is_editable else None
    return node if node is not None and node.bl_idname in _CACHE_TYPES else None


def bake_in_progress():
    from .bake import active_bake

    return active_bake() is not None


class NODE_OT_clear_compositor_cache(bpy.types.Operator):
    bl_idname = "node.clear_compositor_cache"
    bl_label = "Clear This Node's Cache"
    bl_description = "Delete all stored frames from this cache node"
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    @classmethod
    def poll(cls, _context):
        return not bake_in_progress()

    def execute(self, context):
        from . import storage

        cache = _context_cache(context, self.node_name)
        if cache is None:
            return {"CANCELLED"}
        storage.clear(cache)
        redraw()
        return {"FINISHED"}


class NODE_OT_clear_all_compositor_caches(bpy.types.Operator):
    bl_idname = "node.clear_all_compositor_caches"
    bl_label = "Clear All Node Caches"
    bl_description = "Delete stored frames from all compositor cache nodes in this project file"
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    @classmethod
    def poll(cls, _context):
        return not bake_in_progress()

    def invoke(self, context, event):
        return context.window_manager.invoke_confirm(self, event)

    def execute(self, context):
        from . import storage

        storage.clear_all()
        redraw()
        return {"FINISHED"}


def _keep_resolution_changed(layer, context):
    from . import capture

    capture.source_resolution_changed(layer.id_data, layer, split_only=True)


def _set_split_percent(scene, value):
    from . import capture

    scene["compositor_cache_split_percent"] = value
    capture.source_resolution_changed(scene, split_only=True)


def _layer_resolution(view_layer):
    from . import capture

    return capture.source_resolution(view_layer.id_data, view_layer)


def _set_layer_resolution(view_layer, value):
    from . import capture

    capture.set_source_resolution(view_layer.id_data, view_layer, value)


def _scene_resolution(scene):
    from . import capture

    return capture.scene_resolution(scene)


def _set_scene_resolution(scene, value):
    from . import capture

    capture.set_scene_resolution(scene, value)


class NODE_OT_set_cache_resolution(bpy.types.Operator):
    bl_idname = "node.set_cache_resolution"
    bl_label = "Cache Resolution Scale"
    bl_description = _RESOLUTION_DESCRIPTION
    bl_translation_context = CONTEXT
    bl_options = {"UNDO", "INTERNAL"}

    scene_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    view_layer_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})
    percentage: IntProperty(
        name="Resolution Percentage",
        translation_context=CONTEXT,
        subtype="PERCENTAGE",
        min=1,
        max=100,
        default=100,
        options={"SKIP_SAVE"},
    )

    def execute(self, context):
        scene = bpy.data.scenes.get(self.scene_name)
        layer = scene.view_layers.get(self.view_layer_name) if scene is not None else None
        if layer is None:
            return {"CANCELLED"}
        setattr(layer, _VIEW_LAYER_RESOLUTION, self.percentage)
        return {"FINISHED"}


def _render_status(cache):
    from . import bake_ui, capture, manual_refresh

    if manual_refresh.working(cache):
        return interface_text("Refreshing manual cache…"), "TIME"

    job = bake_ui.active_bake()
    if job is not None:
        if job.cache != cache:
            return interface_text("Another cache node is caching frames"), "TIME"
        return

    if capture.render_paused() or bpy.app.is_job_running("RENDER"):
        return interface_text("Cache paused for final render"), "TIME"
    error = capture.capture_error(cache)
    if error:
        message = interface_text("Cache refresh failed: {error}").format(error=interface_text(error))
        return message, "ERROR"


def _node_text_width(cache, context, *, icon=False):
    preferences = context.preferences
    scale = preferences.system.ui_scale or preferences.view.ui_scale
    style = next(iter(preferences.ui_styles), None)
    blf.size(0, (style.widget.points if style is not None else 11) * scale)
    # Node UI and its font zoom together. Reserve the content gutters and icon
    # in node units, then measure the localized text at the same UI scale.
    return max(0.0, (cache.width - (42 if icon else 22)) * scale), scale


def _text_width(value):
    return blf.dimensions(0, value)[0]


def _fitting_prefix(text, width):
    first, last = 0, len(text)
    while first < last:
        midpoint = (first + last + 1) // 2
        if _text_width(text[:midpoint]) <= width:
            first = midpoint
        else:
            last = midpoint - 1
    return first


def _status_lines(message, width):
    pending = " ".join(message.split())
    for row in range(3):
        if _text_width(pending) <= width:
            yield pending
            return
        if row == 2:
            ellipsis = "…"
            remainder = width - _text_width(ellipsis)
            if remainder >= 0:
                end = _fitting_prefix(pending, remainder)
                yield pending[:end].rstrip() + ellipsis
            return
        end = _fitting_prefix(pending, width)
        if end == 0:
            return
        boundary = pending.rfind(" ", 0, end + 1)
        end = boundary if boundary > 0 else end
        yield pending[:end]
        pending = pending[end:].lstrip()


def _draw_status(cache, context, layout, message, icon, *, inset=0):
    width, scale = _node_text_width(cache, context, icon=icon != "NONE")
    width = max(0, width - inset * scale)
    column = layout.column(align=True)
    for index, line in enumerate(_status_lines(message, width)):
        column.label(text=line, translate=False, icon=icon if index == 0 or icon == "NONE" else "BLANK1")


def draw_cache_actions(cache, context, layout):
    from . import bake_ui

    job = bake_ui.active_bake()
    bake_ui.draw_progress(cache, context, layout, job)
    width, scale = _node_text_width(cache, context)
    bake = interface_text("Cancel Caching" if job is not None and job.cache == cache else "Cache Project Frame Range")
    clear = interface_text("Clear This Node's Cache")
    clear_all = interface_text("Clear All Node Caches")
    padding = 34 * scale
    if 3 * (max(_text_width(label) for label in (bake, clear, clear_all)) + padding) <= width:
        controls = layout.row(align=True)
    else:
        controls = layout.column(align=True)
        if _text_width(clear) + padding > width:
            clear = interface_text("Clear Node")
        if _text_width(clear_all) + padding > width:
            clear_all = interface_text("Clear All")
    bake_ui.draw_button(cache, controls, job, bake)
    controls.operator(NODE_OT_clear_compositor_cache.bl_idname, text=clear, translate=False,
                      icon="X").node_name = cache.name
    controls.operator(NODE_OT_clear_all_compositor_caches.bl_idname, text=clear_all, translate=False, icon="TRASH")

    timeline = interface_text("Show Cached Frames")
    if _text_width(timeline) + padding > width:
        timeline = interface_text("Frames")
    layout.operator("node.show_compositor_cache_frames", text=timeline, translate=False, icon="TIME").node_name = cache.name

def _node_draw_key(context):
    region = context.region
    tree = getattr(context.space_data, "edit_tree", None)
    scene = context.scene
    if region is not None and scene is not None and tree is not None and tree.bl_idname == "CompositorNodeTree":
        return region, scene, scene.compositing_node_group, tree
    return None


class _NodeDrawDependencies:
    """Analyze graph structure once for the synchronous layout of one editor region."""

    def __init__(self, key):
        self.key = key
        self.scene = key[1]
        self.graph = None
        self.detached_graphs = {}
        self.scopes = None

    def graph_for(self, cache):
        from .capture import Graph

        if self.graph is None:
            self.graph = Graph(self.scene)
        if cache in self.graph.occurrences:
            return self.graph
        tree = cache.id_data
        if tree not in self.detached_graphs:
            self.detached_graphs[tree] = Graph(self.scene, tree)
        return self.detached_graphs[tree]

    def upstream_scopes(self):
        from .dependency import scopes

        if self.scopes is None:
            self.scopes = scopes(self.scene)
        return self.scopes


def _begin_node_draw():
    global _draw_dependencies
    key = _node_draw_key(bpy.context)
    _draw_dependencies = _NodeDrawDependencies(key) if key is not None else None


def _end_node_draw():
    global _draw_dependencies
    _draw_dependencies = None


def _draw_resolution(cache, layout, graph, context):
    from . import capture, storage

    if not graph.split_resolution(cache):
        layout.prop(cache, "resolution_percent", text_ctxt=CONTEXT, slider=True)
        return

    expanded = cache.show_resolution_settings
    width, scale = _node_text_width(cache, context)
    title_width = _text_width(interface_text("Resolution")) + 33 * scale
    row = layout.split(factor=min(0.6, title_width / max(1, width)), align=True)
    row.prop(cache, "show_resolution_settings", icon="TRIA_DOWN" if expanded else "TRIA_RIGHT",
             emboss=False, text_ctxt=CONTEXT)
    hint = row.column(align=True)
    hint.active = False
    message = interface_text("(Input render layers have different resolutions)")
    for line in _status_lines(message, width - title_width - 6 * scale):
        hint.label(text=line, translate=False)
    if not expanded:
        return

    sources = capture.resolution_sources(cache, graph.scene, graph=graph)
    for scene in graph.resolution_scenes(cache):
        box = layout.box()
        width, height = storage.render_output_size(scene, crop=False)
        _draw_status(cache, context, box, f"{scene.name} · {width} × {height}", "SCENE_DATA", inset=12)
        box.prop(scene, "compositor_cache_split_percent", slider=True, text_ctxt=CONTEXT)
        for source, layer in sources:
            if source != scene or (scene == graph.scene and layer == context.view_layer):
                continue
            box.label(text=layer.name, icon="RENDERLAYERS", translate=False)
            box.prop(layer, "compositor_cache_keep_resolution", text_ctxt=CONTEXT)


def draw_cache_header(cache, context, layout):
    from . import storage

    row = layout.row()
    eye = row.row()
    eye.alignment = "LEFT"
    eye.prop(cache, "show_output_preview", text="", icon="HIDE_OFF" if cache.show_output_preview else "HIDE_ON",
             icon_only=True, toggle=True, text_ctxt=CONTEXT)
    status = row.column(align=True)
    if cache.mode != "BYPASS":
        message, fields = storage.status(cache, context.scene)
        if message:
            icon = "TIME" if message == "Rendering live preview for frame {frame}" else (
                "NONE" if message == "Cached frame {frame}" else "ERROR"
            )
            _draw_status(cache, context, status, interface_text(message).format(**fields), icon, inset=26)
        shared = _draw_dependencies
        scopes = shared.upstream_scopes() if shared is not None and shared.key == _node_draw_key(context) else None
        message, fields = storage.upstream_status(cache, context.scene, scopes=scopes)
        if message:
            _draw_status(cache, context, status, interface_text(message).format(**fields), "INFO", inset=26)
    notice = _render_status(cache)
    if notice:
        _draw_status(cache, context, status, *notice, inset=26)


def draw_cache_settings(cache, context, layout):
    from . import capture

    if cache.mode != "BYPASS":
        settings = layout.column()
        settings.enabled = not bake_in_progress()
        if cache.mode == "LIVE":
            from . import resident

            settings.prop(cache, "on_mouse_up", text_ctxt=CONTEXT)
            settings.prop(cache, "follow_viewport", text_ctxt=CONTEXT)
            settings.prop(cache, "resident_preview_checkbox", text_ctxt=CONTEXT)
            if cache.use_resident_renderer and not resident.active(cache):
                settings.label(text="Paused. Switch to a rendered compositor view or click to resume",
                               icon="PAUSE", text_ctxt=CONTEXT)
            if (issue := resident.status(cache)):
                settings.label(text=interface_text(issue), icon="ERROR", translate=False)
        elif cache.mode == "MANUAL":
            settings.prop(cache, "freeze_render_frames", text_ctxt=CONTEXT)
        shared = _draw_dependencies
        if shared is not None and shared.key != _node_draw_key(context):
            shared = None
        graph = shared.graph_for(cache) if shared is not None else capture._graph_for(cache, context.scene)
        _draw_resolution(cache, settings, graph, context)

    draw_cache_actions(cache, context, layout)


def _draw_cache_toggle(menu, context):
    prefs = preferences(context)
    if prefs is not None:
        menu.layout.prop(prefs, "show_cache_overlay", text_ctxt=CONTEXT)


class OUTPUT_PT_compositor_frame_cache(bpy.types.Panel):
    bl_label = "Compositor Frame Cache"
    bl_translation_context = CONTEXT
    bl_space_type = "PROPERTIES"
    bl_region_type = "WINDOW"
    bl_context = "output"
    bl_options = {"DEFAULT_CLOSED"}
    bl_order = 1

    def draw(self, context):
        prefs = preferences(context)
        if prefs is not None:
            self.layout.prop(prefs, "batch_render_by_view_layer", text_ctxt=CONTEXT)


class GRAPH_MT_compositor_cache(bpy.types.Menu):
    bl_idname = "GRAPH_MT_compositor_cache"
    bl_label = "Cache"
    bl_translation_context = CONTEXT

    def draw(self, context):
        _draw_cache_toggle(self, context)


def _draw_graph_view(menu, context):
    if context.space_data.mode == "FCURVES":
        menu.layout.menu(GRAPH_MT_compositor_cache.bl_idname)


def _selected_cache(screen):
    if screen is None:
        return None
    selected = None
    for area in screen.areas:
        if area.type != "NODE_EDITOR" or area.spaces.active.tree_type != "CompositorNodeTree":
            continue
        tree = area.spaces.active.edit_tree
        if tree is None:
            continue
        node = tree.nodes.active
        if node is not None and node.select and node.bl_idname in _CACHE_TYPES:
            return node
        if selected is None:
            selected = next((item for item in tree.nodes if item.select and item.bl_idname in _CACHE_TYPES), None)
    return selected


def _window_cache(window):
    from . import timeline

    return (timeline.selected_cache(window) or _selected_cache(window.screen)) if window else None


def _selection_poll():
    # Node selection in Blender's editor can bypass Python RNA notifications.
    global _last_selection
    prefs = preferences()
    windows = getattr(bpy.context.window_manager, "windows", ())
    selection = []
    if prefs is not None and prefs.show_cache_overlay:
        for window in windows:
            screen = window.screen
            if any(_timeline_area(area) for area in screen.areas):
                cache = _window_cache(window)
                selection.append(cache.as_pointer() if cache is not None else 0)
    selection = tuple(selection)
    if selection != _last_selection:
        _last_selection = selection
        redraw()
    return 0.25


def _frame_runs(frames):
    """Coalesce adjacent frames so zoomed-out ranges do not flicker or overlap."""
    first = previous = None
    for frame in sorted(set(frames)):
        if previous is None:
            first = frame
        elif frame > previous + 1:
            yield first, previous
            first = frame
        previous = frame
    if previous is not None:
        yield first, previous


def _draw_overlay():
    from . import timeline

    context = bpy.context
    if context.area is None or not _timeline_area(context.area):
        return
    timeline.remember_window(context.window)
    prefs = preferences(context)
    if prefs is None or not prefs.show_cache_overlay:
        return
    cache = _window_cache(context.window)
    if cache is None:
        return
    if cache.bl_idname == _VOLUME_CACHE:
        frames = (cache.captured_frame,) if cache.playback_node().image is not None else ()
    else:
        from . import storage

        frames = storage.frames(cache, context.scene, valid_only=cache.mode == "LIVE")

    region = context.region
    view = region.view2d
    left_edge = view.region_to_view(0, 0)[0]
    right_edge = view.region_to_view(region.width - 1, 0)[0]
    if right_edge <= left_edge:
        return
    pixels_per_frame = (region.width - 1) / (right_edge - left_edge)
    scale = max(0.5, context.preferences.system.ui_scale)
    top = min(region.height - 2 * scale, max(5 * scale, region.height - 24 * scale))
    bottom = top - 4 * scale
    if bottom < 0:
        return
    vertices = []
    for first, last in _frame_runs(frames):
        x1 = max(0, (first - 0.5 - left_edge) * pixels_per_frame)
        x2 = min(region.width, (last + 0.5 - left_edge) * pixels_per_frame)
        if x1 < x2:
            x2 = min(region.width, max(x2, x1 + 1))
            vertices.extend(((x1, bottom), (x2, bottom), (x2, top), (x1, bottom), (x2, top), (x1, top)))
    if not vertices:
        return

    import gpu
    from gpu_extras.batch import batch_for_shader

    shader = gpu.shader.from_builtin("UNIFORM_COLOR")
    batch = batch_for_shader(shader, "TRIS", {"pos": vertices})
    shader.bind()
    shader.uniform_float("color", (0.25, 0.79, 0.65, 1.0))
    batch.draw(shader)


_CLASSES = (
    CACHE_Preferences,
    OUTPUT_PT_compositor_frame_cache,
    NODE_OT_clear_compositor_cache,
    NODE_OT_clear_all_compositor_caches,
    NODE_OT_set_cache_resolution,
    GRAPH_MT_compositor_cache,
)


def register():
    from . import bake_ui, capture, timeline

    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    setattr(bpy.types.Scene, _SCENE_RESOLUTION, IntProperty(
        name="Cache Resolution Scale",
        description=_RESOLUTION_DESCRIPTION,
        translation_context=CONTEXT,
        subtype="PERCENTAGE",
        min=1,
        max=100,
        default=100,
        options=set(),
        get=_scene_resolution,
        set=_set_scene_resolution,
    ))
    bpy.types.Scene.compositor_cache_split_percent = IntProperty(
        name="Cache Resolution Scale", min=1, max=100, default=100, subtype="PERCENTAGE",
        options=set(), description=_RESOLUTION_DESCRIPTION, translation_context=CONTEXT,
        get=capture.split_percent, set=_set_split_percent,
    )
    bpy.types.ViewLayer.compositor_cache_keep_resolution = BoolProperty(
        name="Keep Scene Resolution", default=False, options=set(), translation_context=CONTEXT,
        description=KEEP_RESOLUTION_TIP, update=_keep_resolution_changed,
    )
    setattr(bpy.types.ViewLayer, _VIEW_LAYER_RESOLUTION, IntProperty(
        name="Cache Resolution Scale",
        description=_RESOLUTION_DESCRIPTION,
        translation_context=CONTEXT,
        subtype="PERCENTAGE",
        min=1,
        max=100,
        default=100,
        options=set(),
        get=_layer_resolution,
        set=_set_layer_resolution,
    ))
    timeline.register()
    bake_ui.register()
    bpy.types.DOPESHEET_MT_cache.append(_draw_cache_toggle)
    bpy.types.GRAPH_MT_view.append(_draw_graph_view)
    if not bpy.app.background:
        editor = bpy.types.SpaceNodeEditor
        for action, phase in ((_begin_node_draw, "PRE_VIEW"), (_end_node_draw, "POST_VIEW")):
            _draw_handlers.append((editor, editor.draw_handler_add(action, (), "WINDOW", phase)))
        for editor in (bpy.types.SpaceDopeSheetEditor, bpy.types.SpaceGraphEditor):
            _draw_handlers.append((editor, editor.draw_handler_add(_draw_overlay, (), "WINDOW", "POST_PIXEL")))
        bpy.app.timers.register(_selection_poll, persistent=True)


def unregister():
    global _last_selection
    from . import bake_ui, timeline

    bake_ui.unregister()

    if bpy.app.timers.is_registered(_selection_poll):
        bpy.app.timers.unregister(_selection_poll)
    for editor, handler in _draw_handlers:
        editor.draw_handler_remove(handler, "WINDOW")
    _draw_handlers.clear()
    _end_node_draw()
    _last_selection = ()
    bpy.types.GRAPH_MT_view.remove(_draw_graph_view)
    bpy.types.DOPESHEET_MT_cache.remove(_draw_cache_toggle)
    timeline.unregister()
    del bpy.types.ViewLayer.compositor_cache_keep_resolution
    del bpy.types.Scene.compositor_cache_split_percent
    delattr(bpy.types.ViewLayer, _VIEW_LAYER_RESOLUTION)
    delattr(bpy.types.Scene, _SCENE_RESOLUTION)
    for cls in reversed(_CLASSES):
        bpy.utils.unregister_class(cls)
