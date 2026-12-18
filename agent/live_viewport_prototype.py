# SPDX-License-Identifier: GPL-3.0-or-later

"""Experimental EEVEE viewport readback, kept outside the released extension."""

from dataclasses import dataclass

import bpy
import gpu
import numpy as np


_MIB = 1024 * 1024
MEMORY_NOTICE = "离屏预览可用显存不足，请降低缓存分辨率。"


class ViewportMemoryError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class PreviewMemory:
    width: int
    height: int
    channels: int
    reserve_mib: int = 256

    @property
    def estimated_floor_mib(self):
        # One floating-point output, one staging texture, and one image
        # texture per channel. EEVEE's internal resources are additional.
        pixels = self.width * self.height
        return ((self.channels + 2) * pixels * 16 + _MIB - 1) // _MIB + self.reserve_mib

    def can_begin(self, available_mib):
        return available_mib is None or available_mib >= self.estimated_floor_mib


class OffscreenViewport:
    """Own one GPU viewport target for one window context and fixed size."""

    def __init__(self, width, height):
        self.width = width
        self.height = height
        self.target = None

    def read(self, scene, layer, space, region, view, projection, pass_name):
        # Call from a Blender draw handler with the window context bound.
        # RNA images are published later on the main event loop.
        try:
            if self.target is None:
                self.target = gpu.types.GPUOffScreen(self.width, self.height, format="RGBA32F")
            with bpy.context.temp_override(view_layer=layer):
                space.shading.render_pass = pass_name
                self.target.draw_view3d(
                    scene, layer, space, region, view, projection, do_color_management=False,
                )
            raw = self.target.texture_color.read()
            return np.frombuffer(raw, dtype=np.float32).copy()
        except RuntimeError as error:
            if "out of memory" in str(error).lower():
                raise ViewportMemoryError(MEMORY_NOTICE) from error
            raise

    def close(self):
        if self.target is not None:
            self.target.free()
            self.target = None
