# SPDX-License-Identifier: GPL-3.0-or-later

"""Restrict an isolated Cycles capture to the passes its compositor reads."""

from contextlib import contextmanager

import bpy


class _WithoutPass:
    def __init__(self, settings, owner, name):
        self.settings = settings
        self.owner = owner
        self.name = name

    def __getattr__(self, name):
        if self.owner == "layer" and name == self.name:
            return False
        if self.owner == "cycles" and name == "cycles":
            return _WithoutPass(self.settings.cycles, "layer", self.name)
        return getattr(self.settings, name)


@contextmanager
def _copy_source(scene, layer):
    window = bpy.context.window
    # COPY takes its source from the window's active layer. Changing only the
    # Python context copies the default layer when the requested layer is inactive.
    if window and window.scene == scene and window.view_layer == layer:
        before = set(scene.view_layers)
        with bpy.context.temp_override(scene=scene, view_layer=layer):
            if bpy.ops.scene.view_layer_add.poll():
                bpy.ops.scene.view_layer_add("EXEC_DEFAULT", False, type="COPY")
        if copies := set(scene.view_layers) - before:
            isolated, = copies
            try:
                if window.view_layer == isolated:
                    window.view_layer = layer
                yield scene, isolated
            finally:
                scene.view_layers.remove(isolated)
            return

    # Scene.copy preserves every layer by name without switching the user's
    # window to the source scene or rebuilding its original compositor links.
    copy = scene.copy()
    try:
        yield copy, copy.view_layers[layer.name]
    finally:
        bpy.data.scenes.remove(copy)


@contextmanager
def narrowed_source(scene, layer, passes):
    if scene.render.engine != "CYCLES" or not scene.is_editable:
        yield scene, layer
        return
    from cycles.engine import list_render_passes
    from bpy.app.translations import pgettext_n

    requested = {item.identifier for item in passes}
    requested.update(pgettext_n(item.identifier) for item in passes)
    if requested & {"Image", "Alpha"}:
        requested.add("Combined")
    registered = {name for name, _, _ in list_render_passes(scene, layer)}
    disable = []
    for owner, settings in (("layer", layer), ("cycles", layer.cycles)):
        for prop in settings.bl_rna.properties:
            name = prop.identifier
            if (prop.type != "BOOLEAN" or prop.is_readonly or not getattr(settings, name)
                    or not (name.startswith("use_pass_") or name in {
                        "pass_debug_sample_count", "pass_render_time", "denoising_store_passes",
                    }) or (name == "use_pass_shadow_catcher" and "Combined" in requested)):
                continue
            without = {key for key, _, _ in list_render_passes(scene, _WithoutPass(layer, owner, name))}
            if registered - without and not (registered - without) & requested:
                disable.append((owner, name))
    drop_aovs = [aov.name for aov in layer.aovs if aov.is_valid and aov.name not in requested]
    drop_groups = [group.name for group in layer.lightgroups
                   if group.name not in requested and f"Combined_{group.name}" not in requested]
    if not disable and not drop_aovs and not drop_groups:
        yield scene, layer
        return
    with _copy_source(scene, layer) as (source, isolated):
        for owner, name in disable:
            setattr(isolated if owner == "layer" else isolated.cycles, name, False)
        for aov in tuple(isolated.aovs):
            if aov.name in drop_aovs:
                isolated.aovs.remove(aov)
        for group in tuple(isolated.lightgroups):
            if group.name in drop_groups:
                isolated.lightgroups.remove(group)
        # Some render-engine settings or a name collision can affect several
        # registrations at once. Keep the original source if one was lost.
        remaining = {name for name, _, _ in list_render_passes(source, isolated)}
        yield (source, isolated) if registered & requested <= remaining else (scene, layer)
