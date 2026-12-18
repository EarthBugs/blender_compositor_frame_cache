# SPDX-License-Identifier: GPL-3.0-or-later

"""Generate a fixture with an older extension, then verify it with the current one."""

from hashlib import sha256
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

import bpy

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from verify_cache import addon, set_up_synthetic


LEGACY = "CompositorNodeVolumeCache"
NAME = "Original Volume"


def digest(image):
    return sha256(image.packed_file.data).hexdigest()


def assert_cannot_add(tree):
    try:
        tree.nodes.new(LEGACY)
    except RuntimeError:
        return
    raise AssertionError("The retired legacy type permits creation")


def create_fixture(path):
    scene, _display, reference, tree, source, sink = set_up_synthetic()
    scene.frame_set(4)
    cache = addon.insert_cache(tree, source.outputs["Volume Direct"], sink.inputs[0])
    assert cache.bl_idname == LEGACY, "Create the fixture with a release before v1.2.6"
    frame = tree.nodes.new("NodeFrame")
    frame.label = "Existing explanatory frame"
    cache.parent = frame
    cache.name = NAME
    cache.label = "Existing user label"
    cache.location = (53, -71)
    cache.width = 274
    cache.use_custom_color = True
    cache.color = (0.2, 0.3, 0.4)
    cache.select = False
    tree.nodes.active = cache
    cache["probe"] = {"text": "retained", "values": [1, 2]}
    reroute = tree.nodes.new("NodeReroute")
    reroute.name = "Second downstream link"
    link = tree.links.new(cache.outputs[0], reroute.inputs[0])
    link.is_muted = True
    reference.use = False
    packed = addon.refresh_cache(cache)
    scene["volume_digest"] = digest(packed)
    scene["volume_dims"] = list(packed.size)
    if hasattr(addon, "insert_pass_cache"):
        reroute = tree.nodes.new("NodeReroute")
        tree.links.new(source.outputs["Image"], reroute.inputs[0])
        generic = addon.insert_pass_cache(tree, ((source.outputs["Image"], reroute.inputs[0]),))
        generic.name = "Untouched generic"
        addon.set_pass_cache_mode(generic, "CACHE")
        images = addon.refresh_pass_cache(generic)
        scene["generic_digest"] = digest(next(iter(images.values())))
    assert bpy.ops.wm.save_as_mainfile(filepath=str(path)) == {"FINISHED"}
    print("LEGACY_VOLUME_FIXTURE_CREATED", path, flush=True)


def verify_loaded():
    scene = bpy.context.scene
    tree = bpy.data.node_groups["Nested"]
    cache = tree.nodes[NAME]
    assert cache.bl_idname == addon.PASS_CACHE_NODE_ID and cache.mode == "MANUAL"
    assert cache.captured_frame == 4 and addon.storage.frames(cache, scene) == (4,)
    assert cache.parent.label == "Existing explanatory frame"
    assert cache.label == "Existing user label" and cache.width == 274
    assert cache.use_custom_color and cache.color[0] > 0.19
    assert cache["probe"]["text"] == "retained" and list(cache["probe"]["values"]) == [1, 2]
    assert cache.inputs[0].name == "Volume Direct" and cache.outputs[0].name == "Image"
    assert cache.inputs[0].links[0].from_socket.identifier == "Volume Direct"
    links = {link.to_node.name: link.is_muted for link in cache.outputs[0].links}
    assert len(links) == 2 and links["Second downstream link"]
    image = cache.playback_nodes()[0].image
    assert cache.as_pointer() != 0 and image is not None
    assert tuple(image.size) == tuple(scene["volume_dims"]) and digest(image) == scene["volume_digest"]
    assert image == next(iter(addon.storage.images_at(cache, scene, 31).values()))
    if "generic_digest" in scene:
        generic = tree.nodes["Untouched generic"]
        images = addon.storage.images_at(generic, scene, 4)
        assert generic.mode == "MANUAL" and digest(next(iter(images.values()))) == scene["generic_digest"]
    assert bpy.types.Node.bl_rna_get_subclass_py(LEGACY) is None
    assert_cannot_add(tree)


def verify_fixture(path):
    assert bpy.ops.wm.open_mainfile(filepath=str(path), use_scripts=False) == {"FINISHED"}
    verify_loaded()
    with TemporaryDirectory(prefix="volume-migration-proof-") as temporary:
        migrated = Path(temporary) / "migrated.blend"
        assert bpy.ops.wm.save_as_mainfile(filepath=str(migrated)) == {"FINISHED"}
        assert bpy.ops.wm.open_mainfile(filepath=str(migrated), use_scripts=False) == {"FINISHED"}
        verify_loaded()
        print("LEGACY_VOLUME_LINKS_FRAME_EXR_AND_SAVE_REOPEN_OK", flush=True)

        original_digest = bpy.context.scene["volume_digest"]
        with bpy.data.libraries.load(str(path), link=True) as (_stock, linked):
            linked.node_groups = ["Nested"]
        tree = linked.node_groups[0]
        assert not tree.is_editable
        old = tree.nodes[NAME]
        assert old.bl_idname == LEGACY and digest(old.playback_node().image) == original_digest
        assert addon.migration.migrate_volume_caches(tree=tree) == ()
        assert_cannot_add(bpy.data.node_groups.new("Linked proof", "CompositorNodeTree"))
        assert bpy.ops.wm.open_mainfile(filepath=str(migrated), use_scripts=False) == {"FINISHED"}
        verify_loaded()
        print("LINKED_VOLUME_READER_CANNOT_CREATE_LEGACY_TYPE_OK", flush=True)


if __name__ == "__main__":
    action, path = sys.argv[sys.argv.index("--") + 1:]
    path = Path(path).resolve()
    if action == "--create":
        assert os.getenv("COMPOSITOR_FRAME_CACHE_TEST_MODULE") or os.getenv("VOLUME_CACHE_TEST_MODULE")
        create_fixture(path)
    elif action == "--verify":
        verify_fixture(path)
    else:
        raise ValueError(action)
