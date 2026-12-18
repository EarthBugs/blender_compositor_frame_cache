# SPDX-License-Identifier: GPL-3.0-or-later

"""Prove both Cryptomatte families can be reselected after a packed blend round trip."""

from hashlib import sha256
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy
import numpy as np

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, direct_source, file_output, new_tree, pixels
from extension import cryptomatte, storage


def configure(scene):
    scene.render.engine = "BLENDER_EEVEE"
    scene.render.resolution_x, scene.render.resolution_y = 96, 64
    scene.render.resolution_percentage = 100
    scene.eevee.taa_render_samples = 1


def setup():
    source = bpy.context.scene
    source.name = "Original source"
    configure(source)
    if "--test-crypto-cycles" in sys.argv:
        source.render.engine = "CYCLES"
        source.cycles.device = "CPU"
        source.cycles.samples = 1
    source.camera.location = (0, 0, 10)
    source.camera.rotation_euler = (0, 0, 0)
    source.camera.data.type = "ORTHO"
    source.camera.data.ortho_scale = 5
    left = source.objects["Cube"]
    left.name = "Left proof object"
    left.location.x = -1.15
    right = left.copy()
    right.data = left.data.copy()
    right.name = "Right proof object"
    right.location.x = 1.15
    source.collection.objects.link(right)
    for obj, name in ((left, "Left proof material"), (right, "Right proof material")):
        obj.data.materials.clear()
        obj.data.materials.append(bpy.data.materials.new(name))

    layer = source.view_layers[0]
    layer.name = "Proof.View.Layer"
    layer.use_pass_cryptomatte_object = layer.use_pass_cryptomatte_material = True
    reader_scene = bpy.data.scenes.new("Compositing only")
    configure(reader_scene)
    reader_scene.collection.objects.link(source.camera)
    reader_scene.camera = source.camera
    tree = reader_scene.compositing_node_group = new_tree("Raw Cryptomatte proof")
    layers = direct_source(tree, source, layer.name)
    cache = tree.nodes.new(addon.PASS_CACHE_NODE_ID)
    tree.links.new(layers.outputs["CryptoObject00"], cache.inputs[0])
    material = addon.add_cache_channel(cache)
    tree.links.new(layers.outputs["CryptoMaterial00"], material)
    return source, reader_scene, tree, cache


def render_matte(scene, tree, reader, name, directory):
    reader.matte_id = name
    tree.links.new(reader.outputs["Matte"], tree.nodes["Group Output"].inputs[0])
    file_output(tree, reader.outputs["Matte"], directory)
    writer = next(node for node in tree.nodes if node.bl_idname == "CompositorNodeOutputFile")
    try:
        assert bpy.ops.render.render(scene=scene.name) == {"FINISHED"}
        path, = directory.glob("*.exr")
        image = bpy.data.images.load(str(path), check_existing=False)
        try:
            return pixels(image)[:, :, 0].copy()
        finally:
            bpy.data.images.remove(image, do_unlink=False)
    finally:
        tree.nodes.remove(writer)


def main(folder):
    source, scene, tree, cache = setup()
    fmt = source.render.image_settings
    if "--test-crypto-cycles" in sys.argv:
        fmt.media_type = "VIDEO"
        source.render.ffmpeg.format = "MKV"
        source.render.ffmpeg.codec = "FFV1"
    else:
        fmt.file_format = "JPEG"
    previous_format = tuple(getattr(fmt, name) for name in cryptomatte._IMAGE_SETTINGS)
    previous_video = source.render.ffmpeg.format, source.render.ffmpeg.codec
    source.view_layers[0].use = False
    renders = []

    def track(s):
        renders.append(s.name)

    bpy.app.handlers.render_init.append(track)
    cache_name = cache.name
    first = cryptomatte.capture_archive(cache, scene=scene)
    assert not source.view_layers[0].use
    assert previous_format == tuple(getattr(fmt, name) for name in cryptomatte._IMAGE_SETTINGS)
    assert previous_video == (source.render.ffmpeg.format, source.render.ffmpeg.codec)
    data = first.packed_file.data
    assert all(tag in data for tag in (
        b"cryptomatte/", b"manifest", b"CryptoObject00", b"CryptoMaterial00",
        b"Left proof object", b"Right proof material",
    ))
    source.frame_set(2)
    second = cryptomatte.capture_archive(cache, scene=scene)
    assert second != first and set(cryptomatte.archives(cache)) == {1, 2}
    object_reader = cryptomatte.add_reader(cache, frame=1, family="OBJECT")
    material_reader = cryptomatte.add_reader(cache, frame=1, family="MATERIAL")
    object_name, material_name = object_reader.name, material_reader.name
    expected_budget = first.packed_file.size + second.packed_file.size
    assert expected_budget == cryptomatte.packed_bytes()
    limit = addon.ui.cache_limit_bytes
    try:
        addon.ui.cache_limit_bytes = lambda: 1
        try:
            cryptomatte.capture_archive(cache, scene=scene)
        except ValueError as error:
            assert "budget" in str(error)
        else:
            raise AssertionError("Expected budget rejection")
        assert cryptomatte.archives(cache) == {1: first, 2: second}
    finally:
        addon.ui.cache_limit_bytes = limit
    blend = folder / "Packed Crypto.blend"
    bpy.ops.wm.save_as_mainfile(filepath=str(blend))
    bpy.ops.wm.open_mainfile(filepath=str(blend), use_scripts=False)
    scene = bpy.data.scenes["Compositing only"]
    tree = scene.compositing_node_group
    cache = tree.nodes[cache_name]
    packed = cryptomatte.archives(cache)[1]
    assert packed.packed_file.data == data and packed.type == "MULTILAYER"
    assert not (blend.parent / "Packed Cryptomatte.exr").exists()
    assert cryptomatte.packed_bytes() == expected_budget
    assert tree.nodes[object_name].image == tree.nodes[material_name].image == packed
    rendered = []
    bpy.app.handlers.render_init.append(track)
    renders.clear()
    for node_name, family in ((object_name, "object"), (material_name, "material")):
        masks = [
            render_matte(scene, tree, tree.nodes[node_name], f"{side} proof {family}", folder / f"{family}-{side}")
            for side in ("Left", "Right")
        ]
        assert all((mask > 0.9).sum() > 300 for mask in masks)
        assert not np.any((masks[0] > 0.9) & (masks[1] > 0.9))
        rendered.append(masks)
    assert renders == [scene.name] * 4, renders
    assert all(np.array_equal(obj, mat) for obj, mat in zip(*rendered))
    storage.clear(cache)
    assert not cryptomatte.archives(cache) and tree.nodes[object_name].image == packed
    assert cryptomatte.packed_bytes() == packed.packed_file.size
    print("RAW_CRYPTOMATTE_PACKED_ROUNDTRIP_AND_RESELECT_OK", sha256(data).hexdigest(), flush=True)


if __name__ == "__main__":
    with TemporaryDirectory(prefix="cache-crypto-proof-") as directory:
        main(Path(directory))
