# SPDX-License-Identifier: GPL-3.0-or-later

"""Poll a range capture without rendering in the editor process."""

from time import monotonic

import bpy
from bpy.app.handlers import persistent
from bpy.props import StringProperty

from .i18n import CONTEXT, interface_text, report_text


_modal = None
_STEP_INTERVAL = 0.08


def active_bake():
    from .bake import active_bake as active

    return active()


class NODE_OT_bake_compositor_cache(bpy.types.Operator):
    bl_idname = "node.bake_compositor_cache"
    bl_label = "Cache Project Frame Range"
    bl_description = "Refresh this node's cache over the project frame range, skipping frames with a valid cache"
    bl_translation_context = CONTEXT
    bl_options = {"INTERNAL", "UNDO"}

    node_name: StringProperty(options={"HIDDEN", "SKIP_SAVE"})

    _job = None
    _timer = None
    _manager = None
    _window = None
    _next_step = 0.0

    @classmethod
    def description(cls, context, properties):
        from .ui import _context_cache

        job = active_bake()
        if job and _context_cache(context, properties.node_name) == job.cache:
            return bpy.app.translations.pgettext_tip("Stop background caching and keep the frames already cached")
        return bpy.app.translations.pgettext_tip(cls.bl_description)

    @classmethod
    def poll(cls, context):
        tree = getattr(context.space_data, "edit_tree", None)
        return bool(context.window and context.scene and tree and tree.bl_idname == "CompositorNodeTree"
                    and tree.is_editable)

    def execute(self, context):
        from .bake import begin_bake
        from .ui import _context_cache, redraw

        global _modal
        cache = _context_cache(context, self.node_name)
        if cache is None or cache.bl_idname != "CompositorNodeRenderPassCache":
            self.report({"ERROR"}, report_text("Cache node was not found in the current group"))
            return {"CANCELLED"}
        running = active_bake()
        if cache.mode == "BYPASS" and running is None:
            return {"CANCELLED"}
        if running is not None:
            if _modal is not None and _modal._job is running and running.cache == cache:
                _modal.finish(cancel=True)
                return {"FINISHED"}
            self.report({"WARNING"}, report_text("Wait for the current caching job to finish"))
            return {"CANCELLED"}
        try:
            self._job = begin_bake(cache, scene=context.scene)
            self._job.start_background()
            self._manager = context.window_manager
            self._window = context.window
            self._next_step = monotonic() + _STEP_INTERVAL
            self._timer = self._manager.event_timer_add(_STEP_INTERVAL, window=self._window)
            self._manager.modal_handler_add(self)
        except Exception as error:
            return self.finish(cancel=True, error=error)
        _modal = self
        if not bpy.app.timers.is_registered(_watch_window):
            bpy.app.timers.register(_watch_window, first_interval=0.25)
        redraw()
        return {"RUNNING_MODAL"}

    def modal(self, context, event):
        if self._job is None:
            return {"CANCELLED"}
        if active_bake() is not self._job or (event.type == "ESC" and event.value == "PRESS"):
            return self.finish(cancel=True)
        if event.type != "TIMER" or context.window != self._window:
            return {"PASS_THROUGH"}
        if monotonic() < self._next_step:
            return {"RUNNING_MODAL"}
        try:
            more = self._job.step()
        except Exception as error:
            return self.finish(cancel=True, error=error)
        if not more:
            return self.finish(cancel=False)
        # Leave time for Esc and redraw between imports.
        self._next_step = monotonic() + _STEP_INTERVAL
        from .ui import redraw
        redraw()
        return {"RUNNING_MODAL"}

    def finish(self, *, cancel, error=None, notify=True):
        from .ui import redraw

        global _modal
        job, self._job = self._job, None
        try:
            if job is not None:
                if cancel:
                    job.cancel()
                else:
                    job.close()
        except Exception as cleanup_error:
            if error is None:
                error = cleanup_error
        finally:
            if self._timer is not None:
                try:
                    self._manager.event_timer_remove(self._timer)
                except (ReferenceError, RuntimeError, ValueError):
                    # Blender may already have removed the timer with its window.
                    pass
            self._timer = self._manager = self._window = None
            if _modal is self:
                _modal = None
            redraw()
        if notify:
            if error is not None:
                frame = getattr(error, "frame", None)
                key = "Caching failed at frame {frame}: {error}" if frame is not None else "Caching failed: {error}"
                message = report_text(key).format(frame=frame, error=report_text(str(error)))
                self.report({"ERROR"}, message)
            elif job is not None:
                completed, skipped = len(job.completed), len(job.skipped)
                if cancel:
                    key = "Caching cancelled. Kept {completed} of {total} frames"
                    completed += skipped
                elif not completed:
                    key = "Frame range already cached ({total}/{total})"
                elif skipped:
                    key = "Cached {completed} of {total} frames ({skipped} reused)"
                else:
                    key = "Cached {completed} of {total} frames"
                self.report({"INFO"}, report_text(key).format(completed=completed, skipped=skipped, total=len(job.frames)))
        return {"CANCELLED"} if cancel or error is not None else {"FINISHED"}

    def cancel(self, _context):
        self.finish(cancel=True, notify=False)


def _watch_window():
    current = _modal
    if current is None:
        return None
    try:
        exists = any(window == current._window for window in current._manager.windows)
    except ReferenceError:
        exists = False
    if not exists:
        current.finish(cancel=True, notify=False)
        return None
    return 0.25


@persistent
def _cancel_modal(_unused=None):
    if _modal is not None:
        _modal.finish(cancel=True, notify=False)


def draw_progress(cache, context, layout, job):
    from .ui import _draw_status

    if job is None or job.cache != cache:
        return
    processed, total = len(job.completed) + len(job.skipped), len(job.frames)
    if total:
        layout.progress(factor=processed / total, type="BAR", text=f"{processed} / {total}")
    if job.next_frame is not None:
        key = "Caching frame {frame}. Esc to cancel"
        message = interface_text(key).format(frame=job.next_frame)
        _draw_status(cache, context, layout, message, "TIME")


def draw_button(cache, layout, job, caption):
    from . import capture, manual_refresh

    own_job = job is not None and job.cache == cache
    row = layout.row()
    row.enabled = (own_job and _modal is not None) or (
        cache.mode != "BYPASS" and job is None and not manual_refresh.working()
        and not capture.render_paused() and not bpy.app.is_job_running("RENDER")
    )
    button = row.operator(NODE_OT_bake_compositor_cache.bl_idname, text=caption, translate=False,
                          icon="X" if own_job else "RENDER_ANIMATION")
    button.node_name = cache.name


_INTERRUPTS = (bpy.app.handlers.load_pre, bpy.app.handlers.undo_pre, bpy.app.handlers.redo_pre)


def register():
    bpy.utils.register_class(NODE_OT_bake_compositor_cache)
    for handlers in _INTERRUPTS:
        handlers.append(_cancel_modal)


def unregister():
    _cancel_modal()
    if bpy.app.timers.is_registered(_watch_window):
        bpy.app.timers.unregister(_watch_window)
    for handlers in _INTERRUPTS:
        handlers.remove(_cancel_modal)
    bpy.utils.unregister_class(NODE_OT_bake_compositor_cache)
