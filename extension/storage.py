# SPDX-License-Identifier: GPL-3.0-or-later

"""Packed frame records and compositor playback for the cache nodes."""

from bisect import bisect_left
from contextlib import contextmanager
from itertools import chain
from typing import NamedTuple

import bpy
from bpy.app.handlers import persistent

from . import dependency


PASS_CACHE = "CompositorNodeRenderPassCache"
VOLUME_CACHE = "CompositorNodeVolumeCache"
_RECORDS = "frame_cache_records"
_LIVE_RECORDS = "frame_cache_live_records"
_VERSION = "frame_cache_version"
_temporary = {}
_depth = 0
_observed = {}
_trees = {}
_frame_update = set()
_viewport_topology = {}
_live_topology = {}
_settings_topology = {}
_scene_sizes = {}
_stale_buckets = set()
_held_live_frames = set()
_viewport_records = {}
_saving_viewports = False
_retire_pending = set()
_retire_ready = set()
_retire_trees = set()
_retire_trees_ready = set()
_pending_history_action = None
_RESTORE_ROLES = (
    "cache_restore_scale", "cache_restore_crop", "cache_restore_info", "cache_restore_dimensions",
    "cache_restore_split", "cache_restore_vector",
    "cache_viewport_fit", "cache_viewport_switch",
    "cache_viewport_canvas", "cache_viewport_translate", "cache_viewport_compose",
)
_CAMERA_COLOR_INPUTS = {
    "CompositorNodeBrightContrast": "Image",
    "CompositorNodeColorBalance": "Image",
    "CompositorNodeColorCorrection": "Image",
    "CompositorNodeExposure": "Image",
    "CompositorNodeHueSat": "Image",
    "CompositorNodeInvert": "Color",
}


class CacheRecord(NamedTuple):
    images: dict
    valid: bool
    full_resolution: bool
    serial: int
    resolution_signature: str = ""
    bake_signature: str = ""
    subframe: float = 0.0
    live: bool = False


class ViewportRecord(NamedTuple):
    frame: int
    subframe: float
    camera: object
    signature: tuple
    images: dict
    domains: dict
    resident: bool = False
    complete: bool = True
    stale: bool = False


def viewport_images():
    return {image for record in _viewport_records.values() for image in record.images.values()}


def viewport_valid(cache, scene, frame, viewport, *, channels=()):
    record = viewport_record(cache, scene, frame)
    return bool(record and record.complete and record.signature == viewport.signature
                and all(key in record.images for key in channels))


def viewport_record(cache, scene, frame=None, subframe=None, *, include_stale=False):
    time = (scene.frame_current if frame is None else frame,
            scene.frame_subframe if subframe is None else subframe)
    record = _viewport_records.get((cache, scene, *time))
    return record if record and (include_stale or not record.stale) else None


def clear_viewport(cache, *, scene=None, frame=None, subframe=None, restore=True, keep=None):
    """Discard matching preview frames and release their image buffers."""
    slots = [
        key for key in _viewport_records
        if key[0] == cache and (scene is None or key[1] == scene) and (frame is None or frame == key[2])
        and (subframe is None or subframe == key[3])
    ]
    if not slots:
        return False
    reconcile = restore and not is_internal() and not bpy.app.background
    if reconcile:
        from .capture import _update_view_layer
        # Report any pending user edits before changing the preview's private tree.
        _update_view_layer()
    with internal():
        records = {key: record for key in slots if key != keep
                   and (record := _viewport_records.pop(key, None)) is not None}
        held = _viewport_records.get(keep) if keep in slots else None
        if held and not held.stale:
            _viewport_records[keep] = held._replace(stale=True)
        if restore:
            for owner in {key[1] for key in records}:
                apply(cache, owner)
        _owned_remove(image for record in records.values() for image in record.images.values())
        if reconcile and records:
            # Blender can tag source objects for shading after this playback
            # change. Drain its own notification before normal invalidation.
            _update_view_layer()
    return bool(records or (held and not held.stale))


def detach_copied_viewport(cache):
    """Real user copies must start from ordinary playback, not a live ROI."""
    from .ui import debug_log_enabled

    with internal():
        changed = False
        for playback in cache.playback_nodes():
            image = playback.image
            if image and image.get("cache_viewport_image"):
                details = _playback_log_details(cache, playback, action="detach_copy") if debug_log_enabled() else None
                _set_playback_image(playback, image, None, details)
                changed = True
        if changed and bpy.context.scene:
            apply(cache, bpy.context.scene, viewport=False)


def _trim_viewport_budget():
    if not _viewport_records:
        return
    ordinary = set(_images(_entries()))
    remaining = _limit() - _byte_count(ordinary | viewport_images())
    if remaining >= 0:
        return
    references = {}
    for image in (image for record in _viewport_records.values() for image in set(record.images.values())):
        references[image] = references.get(image, 0) + 1
    removed = set()
    affected = set()
    for key in tuple(_viewport_records):
        if remaining >= 0:
            break
        record = _viewport_records.pop(key)
        affected.add(key[:2])
        for image in set(record.images.values()):
            references[image] -= 1
            if references[image] == 0 and image not in ordinary:
                removed.add(image)
                remaining += _image_bytes(image)
    for cache, scene in affected:
        apply(cache, scene)
    _owned_remove(removed)


def store_viewport(cache, scene, frame, subframe, viewport, images, domains):
    """Publish a viewport frame within the shared cache budget."""
    if not images or images.keys() != domains.keys() or any(
        not image.packed_file or tuple(image.size) != domains[key].sample_size
        for key, image in images.items()
    ):
        raise ValueError("Capture did not produce all expected packed cache images")
    for image in images.values():
        image["cache_viewport_image"] = True
    _store_preview(cache, scene, ViewportRecord(frame, subframe, viewport.camera, viewport.signature, images, domains))


def resident_record(cache, scene, frame=None, subframe=None, *, complete=True):
    record = viewport_record(cache, scene, frame, subframe)
    return record if record and record.resident and (record.complete or not complete) else None


def store_resident(cache, scene, frame, subframe, images, *, viewport=None, domain=None, complete=True):
    """Publish pixels in memory and count the frame only after its final update."""
    domains = dict.fromkeys(images, domain) if domain else {}
    signature = viewport.signature if viewport else ()
    _store_preview(cache, scene, ViewportRecord(
        frame, subframe, viewport.camera if viewport else scene.camera, signature, images, domains, True, complete,
    ))


def _store_preview(cache, scene, record):
    key = cache, scene, record.frame, record.subframe
    with internal():
        previous = _viewport_records.get(key)
        if previous is None or previous.images != record.images:
            if _byte_count(set(_images(_entries())) | set(record.images.values())) > _limit():
                raise ValueError("The frame exceeds the project cache size limit")
        _viewport_records.pop(key, None)
        _viewport_records[key] = record
        if previous is None or previous.images != record.images:
            _trim_viewport_budget()
        if (record.frame, record.subframe) == (scene.frame_current, scene.frame_subframe):
            apply(cache, scene)
        if previous:
            _owned_remove(set(previous.images.values()) - set(record.images.values()))


@contextmanager
def internal():
    """Keep capture's temporary settings and playback writes out of invalidation."""
    global _depth
    _depth += 1
    try:
        yield
    finally:
        _depth -= 1


def is_internal():
    return bool(_depth)


def all_caches():
    trees = set(bpy.data.node_groups)
    trees.update(scene.compositing_node_group for scene in bpy.data.scenes)
    for tree in trees - {None}:
        if tree.bl_idname == "CompositorNodeTree" and tree.is_editable:
            yield from (node for node in tree.nodes if node.bl_idname in (PASS_CACHE, VOLUME_CACHE))


def _scene_bucket(cache, scene, *, create=False, live=None):
    if live is None:
        live = cache.mode == "LIVE"
    name = _LIVE_RECORDS if live else _RECORDS
    data = cache.get(name)
    for bucket in data.values() if data else ():
        if bucket.get("scene") == scene:
            return bucket["frames"]
    if create:
        if data is None:
            cache[name] = {}
            data = cache[name]
        key = str(len(data))
        data[key] = {"scene": scene, "frames": {}}
        return data[key]["frames"]
    return {}


def _buckets(cache, *, live=False):
    data = cache.get(_LIVE_RECORDS if live else _RECORDS)
    for bucket in data.values() if data else ():
        yield bucket.get("scene"), bucket["frames"]


def _discard_saved(cache, live, images):
    for scene, bucket in _buckets(cache, live=live):
        if not live:
            _stale_buckets.discard((cache, scene))
        for frame, record in bucket.items():
            if live:
                _held_live_frames.discard((cache, scene, int(frame)))
            images.update(record["images"].values())
    name = _LIVE_RECORDS if live else _RECORDS
    if name in cache:
        del cache[name]


def discard_live(cache, scene):
    """Keep manual snapshots when a node returns to Manual Cache."""
    with internal():
        clear_viewport(cache, restore=False)
        images = set()
        _discard_saved(cache, True, images)
        apply(cache, scene)
        _owned_remove(images)


def _as_record(data, *, live=False):
    return CacheRecord(
        dict(data["images"].items()), bool(data.get("valid", True)),
        bool(data.get("full_resolution", False)), data.get("serial", 0),
        data.get("resolution_signature", ""),
        data.get("bake_signature", ""), float(data.get("subframe", 0.0)),
        live,
    )


def _saved_frame(cache, scene, frame):
    live = cache.mode == "LIVE"
    entry = _scene_bucket(cache, scene, live=live).get(str(frame))
    return _as_record(entry, live=live) if entry is not None else None


def _capture_images(cache):
    return {node["cache_input"]: node.image for node in cache.playback_nodes() if node.image}


def _put(bucket, frame, record):
    bucket[str(frame)] = {
        "images": record.images,
        "valid": record.valid,
        "full_resolution": record.full_resolution,
        "serial": record.serial,
        "resolution_signature": record.resolution_signature,
        "bake_signature": record.bake_signature,
        "subframe": record.subframe,
    }


def _migrate(cache, scene):
    if cache.bl_idname != PASS_CACHE or cache.get(_VERSION, 0) >= 2:
        return
    if cache.get(_VERSION) == 1:
        # Older files used one bucket. Its original capture mode is only
        # recoverable from the saved mode of the node.
        if cache.mode == "LIVE" and _RECORDS in cache:
            cache[_LIVE_RECORDS] = cache[_RECORDS].to_dict()
            del cache[_RECORDS]
        cache[_VERSION] = 2
        return
    images = _capture_images(cache)
    if images and scene is not None:
        render = scene.render
        size = (
            max(1, render.resolution_x * render.resolution_percentage // 100),
            max(1, render.resolution_y * render.resolution_percentage // 100),
        )
        full = all(tuple(image.size) == size for image in images.values())
        _put(_scene_bucket(cache, scene, create=True), cache.captured_frame, CacheRecord(images, True, full, 0))
    cache[_VERSION] = 2


def import_volume_snapshot(cache, scenes, frame, image, serial):
    """Adopt the original packed freeze frame without rendering or evicting."""
    cache[_VERSION] = 2
    if image is None:
        return
    channel = cache.inputs[0].identifier
    image["frame_cache_legacy_volume"] = True
    record = CacheRecord({channel: image}, True, True, serial)
    for scene in scenes:
        _put(_scene_bucket(cache, scene, create=True, live=False), frame, record)


def records(cache, scene, *, final=False):
    """Return saved frames, optionally including temporary final-render frames."""
    if cache.bl_idname != PASS_CACHE:
        return {}
    live = cache.mode == "LIVE"
    if final and live:
        return {}
    saved = {int(frame): _as_record(data, live=live) for frame, data in _scene_bucket(cache, scene).items()}
    if final:
        saved.update(_temporary.get((cache, scene), {}))
    return saved


def frames(cache, scene, valid_only=False):
    if cache.bl_idname == VOLUME_CACHE:
        return (cache.captured_frame,) if cache.playback_node().image else ()
    frames = {
        int(frame) for frame, data in _scene_bucket(cache, scene).items()
        if not valid_only or data.get("valid", True)
    }
    if cache.mode == "LIVE":
        frames.update(key[2] for key, record in _viewport_records.items()
                      if key[:2] == (cache, scene) and record.complete and not record.stale)
    return tuple(sorted(frames))


def has_valid_frame(cache, scene, frame, *, channels=(), subframe=None):
    contents = _scene_bucket(cache, scene).get(str(frame))
    return bool(contents and contents.get("valid", True)
                and (subframe is None or contents.get("subframe", 0.0) == subframe)
                and all(key in contents["images"] for key in channels))


def _bake_reusable_frames(cache, scene, frames, *, channels, signatures):
    """Read exact ordinary frames in one pass, without decoding packed images."""
    bucket = _scene_bucket(cache, scene)
    bake_signature, resolution_signature = signatures
    for frame in frames:
        record = bucket.get(str(frame))
        if not record or not record.get("valid", True) or record.get("subframe", 0.0):
            continue
        saved_bake = record.get("bake_signature", "")
        saved_resolution = record.get("resolution_signature", "")
        if (saved_bake and saved_bake != bake_signature
            or saved_resolution and saved_resolution != resolution_signature):
            continue
        images = record.get("images", {})
        if channels.issubset(images.keys()) and all(
            (image := images[channel]) and image.packed_file and image.packed_file.size > 0
            and not image.get("cache_viewport_image") for channel in channels
        ):
            yield frame


def full_resolution_frames(cache, scene):
    return tuple(sorted(frame for frame, data in records(cache, scene).items() if data.full_resolution))


def _chosen(cache, scene, frame, *, final=False, subframe=None):
    saved = _scene_bucket(cache, scene)
    if cache.mode == "MANUAL":
        temporary = _temporary.get((cache, scene), {}) if final else {}
        if frame in temporary:
            return frame, temporary[frame]
        exact = saved.get(str(frame))
        if exact is not None:
            return frame, _as_record(exact)
        source = min(chain(map(int, saved.keys()), temporary),
                     key=lambda value: (abs(value - frame), value), default=None)
        if source is not None:
            if source in temporary:
                return source, temporary[source]
            return source, _as_record(saved[str(source)])
    if cache.mode == "LIVE" and not final:
        exact = saved.get(str(frame))
        if (exact and (subframe is None or exact.get("subframe", 0.0) == subframe)
                and (exact.get("valid", True) or (cache, scene, frame) in _held_live_frames)):
            return frame, _as_record(exact, live=True)
    return None, None


def images_at(cache, scene, frame, *, final=False):
    _, record = _chosen(cache, scene, frame, final=final)
    return record.images if record else {}


def _owned_remove(images, *, defer=True):
    images = set(images) - {None}
    if not images:
        return
    viewport_refs = viewport_images()
    temporary_refs = {image for bucket in _temporary.values() for data in bucket.values()
                      for image in data.images.values()}
    for image in images:
        try:
            if (
                image.users == 0 and image.get("volume_cache_owned")
                and image not in temporary_refs
                and image not in viewport_refs
            ):
                if defer and not bpy.app.background:
                    _retire_pending.add(image)
                    _schedule_retirement()
                else:
                    # Global unlink can resync view layers and invalidate object bases.
                    bpy.data.images.remove(image, do_unlink=False)
        except ReferenceError:
            # A previous playback assignment may already have unlinked it.
            continue


def _schedule_retirement():
    if not bpy.app.timers.is_registered(_retire_images):
        bpy.app.timers.register(_retire_images, first_interval=0.0)


def _retire_images():
    from . import capture

    if is_internal() or history_pending() or capture._busy or capture.render_paused():
        return 0.1

    # Zero users only describes Main. A viewport can still be using the
    # previous evaluated playback tree. Update all displayed graphs before
    # releasing detached images, then let the event loop process the redraw.
    batch = _retire_pending.copy()
    ready = _retire_ready - batch
    trees = _retire_trees.copy()
    trees_ready = _retire_trees_ready - trees
    _retire_pending.clear()
    _retire_ready.clear()
    _retire_trees.clear()
    _retire_trees_ready.clear()
    with internal():
        if batch or trees:
            capture._update_view_layer()
            _retire_ready.update(batch)
            _retire_trees_ready.update(trees)
        ready.update(_remove_backing_trees(trees_ready))
        if ready:
            _owned_remove(ready, defer=False)
            # Deleting the detached IDs can itself tag a viewport's graph.
            # Process those notifications before Live handles the next edit.
            capture._update_view_layer()
    if _retire_ready or _retire_pending or _retire_trees_ready or _retire_trees:
        return 0.1


def _reset_image_retirement():
    if bpy.app.timers.is_registered(_retire_images):
        bpy.app.timers.unregister(_retire_images)
    _retire_pending.clear()
    _retire_ready.clear()
    _retire_trees.clear()
    _retire_trees_ready.clear()


def retire_node(cache):
    """Detach persisted image IDs before Blender frees the custom node."""
    tree = cache.node_tree
    images = set()
    _discard_saved(cache, True, images)
    _discard_saved(cache, False, images)
    if tree and tree.get("frame_cache_private"):
        _retire_trees.add(tree)
        images.update(_capture_images(cache).values())
    for key in tuple(_temporary):
        if key[0] == cache:
            images.update(image for record in _temporary.pop(key).values() for image in record.images.values())
    _retire_pending.update(images - {None})
    if not bpy.app.background and (_retire_pending or _retire_trees):
        _schedule_retirement()


def _remove_backing_trees(candidates):
    eligible = set()
    for tree in candidates:
        try:
            if tree.is_editable and not (tree.use_fake_user or tree.use_extra_user):
                eligible.add(tree)
        except ReferenceError:
            pass
    counted = tuple(tree for tree in eligible if tree.users)
    owners = bpy.data.user_map(subset=counted) if counted else {}
    images = set()
    for tree in eligible:
        if owners.get(tree):
            continue
        if tree.users:
            # Blender may retain a counted user after removing a custom
            # group node. Only clear it after checking for actual owners.
            tree.user_clear()
        images.update(node.image for node in tree.nodes if node.bl_idname == "CompositorNodeImage")
        bpy.data.node_groups.remove(tree, do_unlink=False)
    return images


def prune_backing_trees():
    """Release private playback trees detached by deletion or scratch copies."""
    with internal():
        unused = {tree for tree in bpy.data.node_groups if not tree.users and tree.get("frame_cache_private")}
        if bpy.app.background:
            images = _remove_backing_trees(unused | _retire_trees) | _retire_pending
            _retire_trees.clear()
            _retire_pending.clear()
            _owned_remove(images, defer=False)
        elif unused - _retire_trees_ready:
            _retire_trees.update(unused - _retire_trees_ready)
            _schedule_retirement()


def _image_bytes(image):
    packed = image.packed_file.size if image.packed_file else 0
    if image.get("cache_viewport_image"):
        width, height = image.size
        return max(packed, width * height * 16)
    return packed


def _byte_count(images):
    return sum(_image_bytes(image) for image in set(images) - {None})


def _entries():
    for cache in all_caches():
        if cache.bl_idname == VOLUME_CACHE:
            image = cache.playback_node().image
            if image:
                yield cache, None, cache.captured_frame, CacheRecord(
                    {"Volume": image}, True, True, cache.get("frame_cache_serial", 0),
                )
            continue
        for live in (False, True):
            for scene, bucket in _buckets(cache, live=live):
                for frame, data in bucket.items():
                    yield cache, scene, int(frame), _as_record(data, live=live)


def _images(entries):
    for _, _, _, record in entries:
        yield from record.images.values()


def _limit():
    from .ui import cache_limit_bytes
    return cache_limit_bytes()


def can_store_upgrades(upgrades):
    """Check the whole batch against scope and byte limit without evicting any frame."""
    upgrades = list(upgrades)
    replacements = {(cache, scene, frame) for cache, scene, frame, _ in upgrades}
    retained = (entry for entry in _entries() if entry[3].live or entry[:3] not in replacements)
    promoted = [image for _, _, _, images in upgrades for image in images.values()]
    return _byte_count([*_images(retained), *promoted]) <= _limit()


def promote_upgrades(upgrades):
    """Publish staged HD additions and replacements together, without eviction."""
    upgrades = list(upgrades)
    if not can_store_upgrades(upgrades):
        raise ValueError("The frames exceed the project cache size limit")
    staged = []
    serial = None
    for cache, scene, frame, images in upgrades:
        previous = _saved_frame(cache, scene, frame)
        record = _temporary.get((cache, scene), {}).get(frame)
        if record is None or record.images != images:
            raise ValueError("The staged cache no longer matches")
        if previous is None:
            serial = _next_serial() if serial is None else serial + 1
            record = record._replace(serial=serial)
        staged.append((cache, scene, frame, record, previous))

    published = []
    with internal():
        try:
            for cache, scene, frame, record, previous in staged:
                _put(_scene_bucket(cache, scene, create=True), frame, record)
                published.append((cache, scene, frame, previous))
        except BaseException:
            for cache, scene, frame, previous in reversed(published):
                bucket = _scene_bucket(cache, scene)
                if previous is None:
                    del bucket[str(frame)]
                else:
                    _put(bucket, frame, previous)
            raise
        protected = {(cache, scene, frame) for cache, scene, frame, _ in upgrades}
        changed = {(cache, scene) for cache, scene, _, _, _ in staged}
        for cache, scene in changed:
            _stale_buckets.discard((cache, scene))
            mark_consumers_stale(cache, scene, protected=protected)
        for cache, scene in changed:
            apply(cache, scene, final=True)
        _owned_remove(image for _, _, _, previous in published if previous for image in previous.images.values())
        _trim_viewport_budget()


def _eviction_plan(cache, scene, frame, images, entries=None, *, protected=()):
    limit = _limit()
    if _byte_count(images.values()) > limit:
        raise ValueError("The frame exceeds the project cache size limit")
    live = bool(cache and cache.bl_idname == PASS_CACHE and cache.mode == "LIVE")
    remaining = [
        entry for entry in (_entries() if entries is None else entries)
        if not (entry[:3] == (cache, scene, frame) and entry[3].live == live)
        and not (cache == entry[0] and scene is None)
    ]
    # Reference counts avoid double-charging images shared by a duplicated node.
    counts = {}
    for image in [*_images(remaining), *images.values()]:
        if image:
            counts[image] = counts.get(image, 0) + 1
    sizes = {image: image.packed_file.size if image.packed_file else 0 for image in counts}
    total = sum(sizes.values())
    if total <= limit:
        return []
    victims = []
    required = _capture_dependencies(cache, scene, frame) if cache and scene else set()
    remaining.sort(key=lambda entry: (entry[3].serial, entry[2], entry[0].name))
    for old_cache, old_scene, old_frame, record in remaining:
        if total <= limit:
            break
        key = old_cache, old_scene, old_frame
        if key in required or key in protected:
            continue
        victims.append((old_cache, old_scene, old_frame, record))
        for image in record.images.values():
            if image:
                counts[image] -= 1
                if counts[image] == 0:
                    total -= sizes[image]
    if total > limit:
        if protected:
            raise ValueError("The animation cache and its upstream caches exceed the project cache size limit")
        raise ValueError("The frame and its upstream caches exceed the project cache size limit")
    return victims


def _capture_dependencies(cache, scene, frame):
    return _capture_dependencies_for_frames(cache, scene, (frame,))


def _capture_dependencies_for_frames(cache, scene, frames):
    if not frames:
        return set()
    scopes = dependency.scopes(scene)
    protected = set()
    for upstream in scopes[cache].cutoffs if cache in scopes else ():
        if upstream.mute:
            continue
        if upstream.bl_idname == VOLUME_CACHE and upstream.playback_node().image:
            protected.add((upstream, None, upstream.captured_frame))
        elif upstream.bl_idname == PASS_CACHE:
            bucket = _scene_bucket(upstream, scene)
            if upstream.mode == "MANUAL" and bucket:
                if len(frames) == 1:
                    frame, = frames
                    source = min(map(int, bucket.keys()), key=lambda value: (abs(value - frame), value))
                    protected.add((upstream, scene, source))
                    continue
                saved = sorted(map(int, bucket.keys()))
                for frame in frames:
                    index = bisect_left(saved, frame)
                    candidates = saved[max(0, index - 1):index + 1]
                    source = min(candidates, key=lambda value: (abs(value - frame), value))
                    protected.add((upstream, scene, source))
            elif upstream.mode == "LIVE":
                for frame in frames:
                    entry = bucket.get(str(frame))
                    key = upstream, scene, frame
                    if entry and (entry.get("valid", True) or key in _held_live_frames):
                        protected.add(key)
    return protected


def _next_serial(entries=None):
    return max((entry[3].serial for entry in (_entries() if entries is None else entries)), default=0) + 1


def _evict(victims, *, protected=()):
    from .ui import log

    retired = set()
    for cache, scene, frame, record in victims:
        if cache.bl_idname == VOLUME_CACHE:
            if not cache.playback_node().image:
                continue
            cache.playback_node().image = None
        else:
            bucket = _scene_bucket(cache, scene, live=record.live)
            if str(frame) not in bucket:
                continue
            del bucket[str(frame)]
            _held_live_frames.discard((cache, scene, frame))
            if scene:
                apply(cache, scene)
        retired.update(record.images.values())
        mark_consumers_stale(cache, scene, frame=frame, protected=protected)
        log("cache-evicted", node=cache.name, frame=frame)
    _owned_remove(retired)


def trim_to_limit():
    from . import capture
    if capture.render_paused() or is_internal():
        return
    with internal():
        _evict(_eviction_plan(None, None, None, {}))
        _trim_viewport_budget()


def store(cache, scene, frame, images, *, full_resolution=False, temporary=False,
          resolution_signature="", bake_signature="", subframe=0.0, protected=()):
    """Publish the complete frame, or leave all prior frames intact on failure."""
    _migrate(cache, scene)
    entries = set(images)
    expected = {node["cache_input"] for node in cache.playback_nodes()}
    if not entries or not entries <= expected or any(not image.packed_file for image in images.values()):
        raise ValueError("Capture did not produce all expected packed cache images")
    current = _saved_frame(cache, scene, frame)
    existing = None if temporary else tuple(_entries())
    # Temporary replacements preserve their age; additions get an age when published.
    serial = (current.serial if current else 0) if temporary else _next_serial(existing)
    if temporary and current and not bake_signature:
        bake_signature = current.bake_signature
    record = CacheRecord(images, True, full_resolution, serial, resolution_signature, bake_signature,
                         subframe, cache.mode == "LIVE")
    if temporary:
        bucket = _temporary.setdefault((cache, scene), {})
        previous = bucket.get(frame)
        bucket[frame] = record
        with internal():
            if previous:
                _owned_remove(previous.images.values())
        return
    victims = _eviction_plan(cache, scene, frame, images, existing, protected=protected)
    with internal():
        _put(_scene_bucket(cache, scene, create=True), frame, record)
        view_record = viewport_record(cache, scene, frame, subframe, include_stale=True)
        if view_record and view_record.resident:
            from .resident import status as resident_status
            if resident_status(cache):
                clear_viewport(cache, scene=scene, frame=frame, restore=False)
            elif view_record.stale and not cache.use_resident_renderer:
                clear_viewport(cache, scene=scene, frame=frame, subframe=subframe, restore=False)
        _stale_buckets.discard((cache, scene))
        _held_live_frames.discard((cache, scene, frame))
        cache.captured_frame = frame
        _evict(victims, protected=protected)
        _trim_viewport_budget()
        apply(cache, scene)
        mark_consumers_stale(cache, scene, frame=frame, protected=protected)
        if current:
            _owned_remove(current.images.values())


def clear_temporary():
    with internal():
        images = [image for bucket in _temporary.values() for record in bucket.values() for image in record.images.values()]
        affected = {scene for _, scene in _temporary}
        _temporary.clear()
        active = bpy.context.scene
        for scene in affected - {active}:
            apply_scene(scene)
        if active:
            apply_scene(active)
        _owned_remove(images)


def _socket(sockets, identifier):
    return next((socket for socket in sockets if socket.identifier == identifier), None)


def _private_node(tree, key, role, node_type):
    node = next((node for node in tree.nodes if node.get(role) == key), None) if key else None
    if node is None:
        node = tree.nodes.new(node_type)
        if key:
            node[role] = key
    return node


def _connect(tree, source, target):
    if not target.is_linked or target.links[0].from_socket != source:
        tree.links.new(source, target)


def clear_channel_helpers(tree, channel):
    roles = ("cache_missing_domain", *_RESTORE_ROLES)
    for node in tuple(tree.nodes):
        if any(node.get(role) == channel for role in roles):
            tree.nodes.remove(node)


def scale_color_output(tree, source, *, size=None, domain=None, channel=None):
    """Resize an RGBA connection to an explicit size or another input's dimensions."""
    scale = _private_node(tree, channel, "cache_restore_scale", "CompositorNodeScale")
    for name, value in (("Type", "Absolute"), ("Frame Type", "Stretch"),
                        ("Extension X", "Extend"), ("Extension Y", "Extend")):
        socket = _socket(scale.inputs, name)
        if socket.default_value != value:
            socket.default_value = value
    _connect(tree, source, _socket(scale.inputs, "Image"))
    # Blender may realize a centered deferred Scale one pixel larger on odd
    # dimensions. Crop makes the compositor allocate the requested exact grid.
    crop = _private_node(tree, channel, "cache_restore_crop", "CompositorNodeCrop")
    _connect(tree, scale.outputs[0], _socket(crop.inputs, "Image"))
    sizes = tuple(
        (_socket(scale.inputs, axis), _socket(crop.inputs, bound))
        for axis, bound in (("X", "Width"), ("Y", "Height"))
    )
    if domain is not None:
        info = _private_node(tree, channel, "cache_restore_info", "CompositorNodeImageInfo")
        dimensions = _private_node(tree, channel, "cache_restore_dimensions", "ShaderNodeSeparateXYZ")
        _connect(tree, domain, info.inputs[0])
        _connect(tree, _socket(info.outputs, "Dimensions"), dimensions.inputs[0])
        for axis, targets in zip(("X", "Y"), sizes, strict=True):
            for target in targets:
                _connect(tree, _socket(dimensions.outputs, axis), target)
    else:
        for targets, length in zip(sizes, size, strict=True):
            for target in targets:
                for link in tuple(target.links):
                    tree.links.remove(link)
                if target.default_value != length:
                    target.default_value = length
    return crop.outputs[0]


def render_output_size(scene, percentage=None, *, base=None, crop=True):
    render = scene.render
    size = base.render if base is not None else render
    percentage = size.resolution_percentage if percentage is None else percentage
    width = max(1, size.resolution_x * percentage // 100)
    height = max(1, size.resolution_y * percentage // 100)
    if crop and render.use_border and render.use_crop_to_border:
        width = max(1, int(render.border_max_x * width) - int(render.border_min_x * width))
        height = max(1, int(render.border_max_y * height) - int(render.border_min_y * height))
    return width, height


def sample_size(size, percent):
    return tuple(max(1, pixels * percent // 100) for pixels in size)


def _static_domain(graph, port, seen):
    if port in seen:
        return None
    seen.add(port)
    node = port.node
    kind = node.bl_idname
    if not port.socket.is_output or node.mute or kind in {
        "NodeGroupInput", "CompositorNodeGroup", "NodeReroute", PASS_CACHE,
    }:
        upstream = graph.predecessors(port)
        return _static_domain(graph, upstream[0], seen) if len(upstream) == 1 else None
    if kind == "CompositorNodeRLayers":
        return render_output_size(graph.scene)
    if kind == "CompositorNodeImage" and node.image and all(node.image.size):
        return tuple(node.image.size)
    if kind in {"CompositorNodeScale", "CompositorNodeCrop"}:
        controls = {_input.identifier: _input for _input in node.inputs}
        if kind == "CompositorNodeScale" and not controls["Type"].is_linked:
            mode = controls["Type"].default_value
            if mode in {"Absolute", "Scene Size"}:
                if mode == "Scene Size":
                    return render_output_size(graph.scene)
                x, y = controls["X"], controls["Y"]
                if not (x.is_linked or y.is_linked):
                    return max(1, int(x.default_value)), max(1, int(y.default_value))
        if kind == "CompositorNodeCrop" and not controls["Alpha Crop"].is_linked:
            if not controls["Alpha Crop"].default_value:
                x, y = controls["Width"], controls["Height"]
                if not (x.is_linked or y.is_linked):
                    return max(1, x.default_value), max(1, y.default_value)
            else:
                from .capture import Port
                return _static_domain(graph, Port(port.path, controls["Image"]), seen)
    return None


def legacy_output_size(cache, scene, channel, image):
    """Recover the pre-sampling domain of an old record where it is statically known."""
    original_size = image.get("cache_original_size")
    if original_size is not None:
        return tuple(original_size)
    if image.get("cache_domain_restored") or image.get("frame_cache_legacy_volume"):
        return None
    from .capture import Graph, Port

    graph = Graph(scene)
    inlet = _socket(cache.inputs, channel)
    if inlet is None or cache not in graph.occurrences:
        return None
    try:
        path = graph.path(cache)
    except ValueError:
        return None
    return _static_domain(graph, Port(path, inlet), set())


def _placeholder(scene, playback):
    # Allocate at the compositing size. Blender needs an image input to preserve
    # the dimensions of a missing pass all the way through scalar/vector decode.
    width, height = render_output_size(scene)
    color = playback["cache_type"] == "RGBA"
    suffix = f"Missing {'Color' if color else 'Data'} {width}x{height}"
    key = f"Compositor Frame Cache {suffix}"
    legacy_key = f"Render Pass Cache {suffix}"
    image = next((
        item for item in bpy.data.images
        if item.get("frame_cache_placeholder") in (key, legacy_key)
    ), None)
    if image is None:
        image = bpy.data.images.new(key, width, height, alpha=True)
        image.generated_type = "BLANK"
        image.generated_color = (1.0, 0.0, 1.0, 1.0) if color else (0.0, 0.0, 0.0, 1.0)
        image.colorspace_settings.is_data = True
        image["volume_cache_owned"] = True
        image["frame_cache_placeholder"] = key
    return image


def _missing_domain(cache, scene, playback):
    scope = dependency.scopes(scene, (cache, playback["cache_input"])).get(cache)
    if scope is None:
        return False
    if not scope.sources:
        return bool(scope.cutoffs) or any(
            isinstance(item, (bpy.types.Image, bpy.types.Mask, bpy.types.MovieClip)) for item in scope.ids
        )
    view_layer = getattr(bpy.context, "view_layer", None)
    return (
        scene == bpy.context.scene and bool(view_layer) and view_layer.use
        and scope.sources == {(scene, view_layer.name)}
    )


def _missing_output(tree, playback, original):
    channel = playback["cache_input"]
    mix = next((node for node in tree.nodes if node.get("cache_missing_domain") == channel), None)
    if mix is None:
        mix = tree.nodes.new("ShaderNodeMix")
        mix["cache_missing_domain"] = channel
    kind = playback["cache_type"]
    data_type, suffix, value = {
        "RGBA": ("RGBA", "Color", (1.0, 0.0, 1.0, 1.0)),
        "VALUE": ("FLOAT", "Float", 0.0),
        "VECTOR": ("VECTOR", "Vector", (0.0, 0.0, 0.0)),
    }[kind]
    if mix.data_type != data_type:
        mix.data_type = data_type
    factor = _socket(mix.inputs, "Factor_Float")
    if factor.default_value != 1.0:
        factor.default_value = 1.0
    fill = _socket(mix.inputs, f"B_{suffix}")
    current = fill.default_value if kind == "VALUE" else tuple(fill.default_value)
    if current != value:
        fill.default_value = value
    domain = _socket(mix.inputs, f"A_{suffix}")
    if not domain.is_linked or domain.links[0].from_socket != original:
        tree.links.new(original, domain)
    return _socket(mix.outputs, f"Result_{suffix}")


def _legacy_playback(cache, scene, playback, original, image):
    if not image.get("cache_original_size") and (
        image.get("cache_domain_restored") or image.get("frame_cache_legacy_volume")
    ):
        return None
    channel = playback["cache_input"]
    size = legacy_output_size(cache, scene, channel, image)
    domain = None
    if size is None:
        if _missing_domain(cache, scene, playback):
            domain = original
        elif _socket(cache.inputs, channel).is_linked:
            size = render_output_size(scene)
    if domain is None and (size is None or size == tuple(image.size)):
        return None
    return scale_color_output(
        cache.node_tree, playback.outputs[0], size=size, domain=domain, channel=channel,
    )


def _camera_channel(graph, path, inlet, image=None):
    """Return the Render Size framing mode for a proven camera-domain channel."""
    source = _camera_source(graph, path, inlet)
    if source:
        return "Fit"
    if image is None or not image.packed_file:
        return False
    cache = inlet.node
    if cache.bl_idname != PASS_CACHE or graph.scene.render.use_border or graph.scene.render.use_multiview:
        return False
    size = tuple(image.get("cache_original_size", image.size))
    if size != render_output_size(graph.scene):
        from .capture import resolution_sources

        if cache.bl_idname != PASS_CACHE or not any(
            graph.layer_base(cache, scene, layer) and size == render_output_size(graph.scene, base=scene)
            for scene, layer in resolution_sources(cache, graph.scene, graph=graph)
        ):
            return False
    scenes = _camera_mixture(graph, path, inlet)
    if not scenes:
        return False
    # Local full-frame math is combined pixel-for-pixel with live camera
    # passes. Match both viewport axes, including rounding of its bounds.
    return "Stretch" if scenes == {graph.scene} else "Fit"


def _camera_mixture(graph, path, inlet):
    """Recognize full-frame render branches combined by per-pixel operations."""
    from .capture import Port

    pending = [Port(path, inlet)]
    seen = set()
    scenes = set()
    while pending:
        port = pending.pop()
        if port in seen:
            continue
        seen.add(port)
        node = port.node
        if port.socket.is_output and not node.mute:
            kind = node.bl_idname
            if kind == "CompositorNodeRLayers":
                if not port.socket.enabled:
                    return set()
                scenes.add(node.scene or graph.scene)
                continue
            if kind in {"ShaderNodeValue", "CompositorNodeRGB"}:
                continue
            if kind not in {
                "ShaderNodeMath", "ShaderNodeMix", "CompositorNodeGroup", "NodeGroupInput", "NodeReroute",
            } and kind not in _CAMERA_COLOR_INPUTS:
                # A crop, transform, external image, or another cache can
                # have its own domain even when the packed dimensions match.
                return set()
        pending.extend(graph.predecessors(port))
    return scenes


def _camera_source(graph, path, inlet, *, allow_cached=True):
    from .capture import Port

    if graph.scene.render.use_border and graph.scene.render.use_crop_to_border:
        return None
    port = Port(path, inlet)
    visited = set()
    while port not in visited:
        visited.add(port)
        if port.socket.is_output and not port.node.mute:
            node = port.node
            kind = node.bl_idname
            if kind == "CompositorNodeRLayers":
                return node if port.socket.enabled else None
            if kind == PASS_CACHE and not allow_cached:
                return None
            image_input = _CAMERA_COLOR_INPUTS.get(kind)
            if image_input is not None:
                image = _socket(node.inputs, image_input)
                # These operations preserve the single image domain. A
                # connected control can itself be an image with its own domain.
                if image is None or not image.enabled or any(
                    socket.enabled and socket != image and graph.predecessors(Port(port.path, socket))
                    for socket in node.inputs
                ):
                    return None
                port = Port(port.path, image)
                continue
            if kind not in {"NodeGroupInput", "CompositorNodeGroup", "NodeReroute", PASS_CACHE}:
                return None
        predecessors = graph.predecessors(port)
        if len(predecessors) != 1:
            return None
        port = predecessors[0]
    return None


def viewport_eligible(cache, scene, viewport=None, *, graph=None, channels=None):
    """Follow the viewport for scene-local full-domain compositor inputs."""
    from .capture import Graph, Port
    from .viewport_domain import domain_for

    if cache.mode != "LIVE" or cache.mute or not getattr(cache, "follow_viewport", False):
        return False
    if any(cache.id_data in _scene_trees(other) for other in bpy.data.scenes if other != scene):
        return False
    graph = graph or Graph(scene)
    try:
        path = graph.path(cache)
    except ValueError:
        return False
    sources = set()
    for socket in cache.inputs:
        if channels is not None and socket.identifier not in channels:
            continue
        if not graph.predecessors(Port(path, socket)):
            continue
        source = _camera_source(graph, path, socket, allow_cached=False)
        if source and (source.scene or scene) == scene and scene.view_layers.get(source.layer):
            sources.add(scene)
        elif _camera_mixture(graph, path, socket) == {scene}:
            sources.add(scene)
        else:
            return False
    return bool(sources) and (
        viewport is None or domain_for(viewport, graph.cache_percent(cache, scene)) is not None
    )


def _already_fitted(graph, cache, output_identifier):
    """Keep an existing Render Size scale when every live path already reaches one."""
    from .capture import Port

    output = _socket(cache.outputs, output_identifier)
    seen = set()
    pending = [Port(path, output) for path in graph.occurrences[cache]]
    fitted = False
    while pending:
        port = pending.pop()
        if port in seen:
            continue
        seen.add(port)
        for link in port.socket.links:
            if not link.is_valid or link.is_muted:
                continue
            node = link.to_node
            identifier = link.to_socket.identifier
            if node.mute:
                pending.extend(Port(port.path, item.to_socket) for item in node.internal_links
                               if item.from_socket == link.to_socket)
            elif node.bl_idname == "NodeReroute":
                pending.append(Port(port.path, node.outputs[0]))
            elif node.bl_idname == PASS_CACHE and node.mode == "BYPASS":
                channel = next((item for item in node.playback_nodes()
                                if item["cache_input"] == identifier), None)
                if channel is not None:
                    pending.append(Port(port.path, _socket(node.outputs, channel["cache_output"])))
            elif node.bl_idname == "CompositorNodeGroup" and node.node_tree:
                for inlet in node.node_tree.nodes:
                    if inlet.bl_idname == "NodeGroupInput":
                        socket = _socket(inlet.outputs, identifier)
                        if socket is not None:
                            pending.append(Port((*port.path, node), socket))
            elif node.bl_idname == "NodeGroupOutput" and port.path:
                socket = _socket(port.path[-1].outputs, identifier)
                if node.is_active_output and socket is not None:
                    pending.append(Port(port.path[:-1], socket))
            elif (
                node.bl_idname == "CompositorNodeScale" and identifier == "Image"
                and not node.inputs["Type"].is_linked and not node.inputs["Frame Type"].is_linked
                and node.inputs["Type"].default_value == "Render Size"
            ):
                # A bypassed Scale can retain its input after the editor replaces
                # its output link. It no longer supplies alignment to a consumer.
                fitted |= any(link.is_valid and not link.is_muted for link in node.outputs[0].links)
            else:
                return False
    return fitted


def _viewport_output(tree, playback, source, frame_type):
    channel = playback["cache_input"]
    switch = next((node for node in tree.nodes if node.get("cache_viewport_switch") == channel), None)
    if not frame_type:
        if switch is None:
            return source
        selector = _socket(switch.inputs, "Switch")
        if selector.default_value:
            selector.default_value = False
        if playback["cache_type"] == "VALUE":
            return source
        _connect(tree, source, _socket(switch.inputs, "Off"))
        return switch.outputs[0]
    if switch is None:
        switch = _private_node(tree, channel, "cache_viewport_switch", "CompositorNodeSwitch")
    selector = _socket(switch.inputs, "Switch")
    if not selector.default_value:
        selector.default_value = True
    _connect(tree, source, _socket(switch.inputs, "Off"))
    fit = _private_node(tree, channel, "cache_viewport_fit", "CompositorNodeScale")
    for name, value in (("Type", "Render Size"), ("Frame Type", frame_type)):
        control = _socket(fit.inputs, name)
        if control.default_value != value:
            control.default_value = value
    _connect(tree, source, _socket(fit.inputs, "Image"))
    _connect(tree, fit.outputs[0], _socket(switch.inputs, "On"))
    return switch.outputs[0]


def _viewport_canvas(tree, playback, source, domain):
    if not domain.clipped:
        return source
    channel = playback["cache_input"]
    canvas = _private_node(tree, channel, "cache_viewport_canvas", "CompositorNodeScale")
    translate = _private_node(tree, channel, "cache_viewport_translate", "CompositorNodeTranslate")
    blend = _private_node(tree, channel, "cache_viewport_compose", "ShaderNodeMix")
    if blend.data_type != "RGBA":
        blend.data_type = "RGBA"
    if blend.clamp_result:
        blend.clamp_result = False
    factor = _socket(blend.inputs, "Factor_Float")
    if factor.default_value != 1.0:
        factor.default_value = 1.0
    roi_width, roi_height = domain.sample_size
    for node, settings in (
        (canvas, {"Type": "Absolute", "X": domain.width, "Y": domain.height}),
        (translate, {
            "X": domain.x0 + (roi_width - domain.width) / 2,
            "Y": domain.y0 + (roi_height - domain.height) / 2,
            "Interpolation": "Nearest",
        }),
    ):
        for key, value in settings.items():
            socket = _socket(node.inputs, key)
            if socket.default_value != value:
                socket.default_value = value
        _connect(tree, source, _socket(node.inputs, "Image"))
    # A supplies only the full camera canvas domain. At factor one B supplies
    # the cropped pixels at their original camera position.
    _connect(tree, canvas.outputs[0], _socket(blend.inputs, "A_Color"))
    _connect(tree, translate.outputs[0], _socket(blend.inputs, "B_Color"))
    return _socket(blend.outputs, "Result_Color")


def _decode_playback(tree, playback, color):
    from . import _decoder_nodes

    if color == playback.outputs[0]:
        decoders = _decoder_nodes(playback)
        return (decoders[-1] if decoders else playback).outputs[0]
    kind = playback["cache_type"]
    if kind == "RGBA":
        return color
    channel = playback["cache_input"]
    split = _private_node(tree, channel, "cache_restore_split", "CompositorNodeSeparateColor")
    _connect(tree, color, split.inputs[0])
    if kind == "VALUE":
        return split.outputs[0]
    vector = _private_node(tree, channel, "cache_restore_vector", "ShaderNodeCombineXYZ")
    for index in range(3):
        _connect(tree, split.outputs[index], vector.inputs[index])
    return vector.outputs[0]


def _playback_log_details(cache, playback=None, **fields):
    details = {
        **fields,
        "project": bpy.path.basename(bpy.data.filepath) or None,
        "group": cache.id_data.name_full,
        "node": cache.name,
        "mode": cache.mode,
        "playback_group": getattr(cache.node_tree, "name_full", None),
    }
    if playback is not None:
        channel_id = playback["cache_input"]
        inlet = _socket(cache.inputs, channel_id)
        details.update(channel_id=channel_id, channel=getattr(inlet, "name", None), playback_node=playback.name)
    return details


def _image_address(image):
    try:
        return image.as_pointer() if image is not None else None
    except ReferenceError:
        return 0


def _log_image_references(*references):
    # Read names from Main's current images only. An undo can leave a node slot
    # with a pointer whose object no longer belongs to that list.
    addresses = [_image_address(image) for image in references]
    wanted = set(addresses) - {None, 0}
    names = {}
    if wanted:
        for image in bpy.data.images:
            address = image.as_pointer()
            if address in wanted:
                names[address] = image.name_full
                wanted.remove(address)
                if not wanted:
                    break
    return tuple(
        None if address is None else
        "invalid RNA" if not address else
        {"address": hex(address), "in_main": address in names, "name": names.get(address)}
        for address in addresses
    )


def _set_playback_image(playback, previous, image, details):
    from .ui import log

    if details is not None:
        previous_ref, target_ref = _log_image_references(previous, image)
        log("playback_image_write_begin", previous=previous_ref, target=target_ref, **details)
    playback.image = image
    if details is not None:
        log("playback_image_write_done", **details)


def apply(cache, scene, frame=None, *, final=False, viewport=None, graph=None, freeze_live=False,
          history_action=None):
    """Update the backing group to expose this frame without editing user links."""
    if cache.bl_idname != PASS_CACHE or scene is None:
        return
    from . import _node_by_type
    from .animation import owns
    from .preview import displayed_frame, set_displayed_frame
    from .ui import debug_log_enabled, log

    if owns(cache) or (freeze_live and cache.mode == "LIVE" and displayed_frame(cache, scene) is not None):
        return

    viewport = (not bpy.app.background and not final) if viewport is None else viewport
    frame = scene.frame_current if frame is None else frame
    details = None
    if debug_log_enabled():
        details = _playback_log_details(
            cache, action=history_action or "playback", scene=scene.name_full,
            frame=frame, subframe=scene.frame_subframe, final=final,
        )
    trace_history = details is not None and history_action is not None
    if trace_history:
        log("playback_select_begin", **details)
    with internal():
        _migrate(cache, scene)
        tree = cache.node_tree
        original = _node_by_type(tree, "NodeGroupInput")
        output = _node_by_type(tree, "NodeGroupOutput")
        use_input = cache.mode == "BYPASS" or (final and cache.mode == "LIVE")
        source_frame, record = (_chosen(cache, scene, frame, final=final, subframe=scene.frame_subframe)
                                if not use_input else (None, None))
        roi = None
        if viewport and not final and not _saving_viewports and cache.mode == "LIVE":
            record_for_view = viewport_record(cache, scene, frame, include_stale=True)
            if record_for_view and (
                (record_for_view.resident and (
                    cache.use_resident_renderer
                    or (record_for_view.stale and (record is None or not record.valid))
                ))
                or (not record_for_view.resident and cache.follow_viewport)
            ):
                source_frame, record = frame, record_for_view
                roi = record_for_view if record_for_view.domains else None
        if cache.mode == "LIVE" and not record:
            use_input = True
        path = None
        native = set()
        if viewport and record and not use_input:
            from .capture import Graph
            graph = graph or Graph(scene)
            try:
                path = graph.path(cache)
            except ValueError:
                pass
            if cache.mode == "LIVE" and scene.render.engine == "CYCLES" and cache in graph.occurrences:
                native = graph.live_channels(cache)[1]
        old_images = set()
        for playback in cache.playback_nodes():
            inlet = playback["cache_input"]
            target = _socket(output.inputs, playback["cache_output"])
            source = _socket(original.outputs, inlet)
            channel_details = None
            if details is not None:
                channel_details = dict(
                    details, channel_id=inlet, channel=getattr(source, "name", None), playback_node=playback.name,
                    source_frame=source_frame, source_subframe=record.subframe if record else None,
                )
            if trace_history:
                log("playback_channel_begin", **channel_details)
            image = record.images.get(inlet) if record and inlet not in native else None
            cached = image is not None
            dynamic_domain = False
            channel_uses_input = use_input or inlet in native
            if not channel_uses_input and image is None:
                dynamic_domain = _missing_domain(cache, scene, playback)
                image = _placeholder(scene, playback)
            previous = playback.image
            if previous != image:
                old_images.add(previous)
                _set_playback_image(playback, previous, image, channel_details)
            elif trace_history and image is not None:
                (target_ref,) = _log_image_references(image)
                log("playback_image_reused", target=target_ref, **channel_details)
            if dynamic_domain:
                source = _missing_output(tree, playback, source)
            elif not channel_uses_input:
                color = playback.outputs[0]
                if cached:
                    if roi:
                        color = _viewport_canvas(tree, playback, color, roi.domains[inlet])
                    else:
                        restored = _legacy_playback(cache, scene, playback, source, image)
                        if restored is not None:
                            color = restored
                    frame_type = ("Stretch" if roi else path is not None
                                  and _camera_channel(graph, path, _socket(cache.inputs, inlet), image))
                    if frame_type and path is not None and _already_fitted(graph, cache, playback["cache_output"]):
                        frame_type = False
                    # The external Scale samples a decoded scalar, converted
                    # to color by its native Image socket.
                    if playback["cache_type"] == "VALUE":
                        decoded = _decode_playback(tree, playback, color)
                        source = _viewport_output(tree, playback, decoded, frame_type)
                    else:
                        fitted = _viewport_output(tree, playback, color, frame_type)
                        source = _decode_playback(tree, playback, fitted)
                else:
                    source = _decode_playback(tree, playback, color)
            links = target.links
            if not links or links[0].from_socket != source:
                tree.links.new(source, target)
            if trace_history:
                log("playback_channel_done", **channel_details)
        _owned_remove(old_images)
        set_displayed_frame(cache, scene, None if use_input else source_frame)


def _scene_trees(scene):
    pending = [scene.compositing_node_group]
    visited = set()
    while pending:
        tree = pending.pop()
        if tree is None or tree in visited:
            continue
        visited.add(tree)
        yield tree
        for node in tree.nodes:
            if node.bl_idname == "CompositorNodeGroup":
                pending.append(node.node_tree)


def _viewport_graph_signature(trees):
    signature = []
    for tree in trees:
        states = []
        for node in tree.nodes:
            kind = node.bl_idname
            state = [node.as_pointer(), node.mute]
            if kind == "CompositorNodeScale":
                state.extend(node.inputs[name].default_value for name in ("Type", "Frame Type"))
            elif kind == "NodeGroupOutput":
                state.append(node.is_active_output)
            elif kind == "CompositorNodeGroup":
                state.append(node.node_tree.as_pointer() if node.node_tree else 0)
            elif kind == "CompositorNodeRLayers":
                state.extend((node.scene, getattr(node, "layer", ""), getattr(node, "source", "")))
            elif kind == PASS_CACHE:
                state.append(node.mode)
            states.append(tuple(state))
        links = tuple(
            (link.from_socket.as_pointer(), link.to_socket.as_pointer(), link.is_valid, link.is_muted)
            for link in tree.links
        )
        signature.append((tree.as_pointer(), tuple(states), links))
    return tuple(signature)


def _poll_live_topology(signatures, windows, *, topology_changed):
    from . import capture, resident

    owners = {window.scene for window in windows if window.screen and window.scene in signatures}
    for scene in _live_topology.keys() - owners:
        del _live_topology[scene]
    for scene in owners:
        context = capture.live_context(scene, windows)
        preview_flags = frozenset((node, node.hide, node.show_output_preview)
                                  for tree in context[1] for node in tree.nodes if node.bl_idname == PASS_CACHE)
        signature = signatures[scene], context, preview_flags, scene.render.engine
        previous_signature, before = _live_topology.get(scene, (None, {}))
        if not topology_changed and signature == previous_signature:
            continue
        graph = capture.Graph(scene)
        current = {cache: graph.live_channels(cache, context=context) for cache in graph.occurrences
                   if cache.mode == "LIVE" and not cache.mute}
        _live_topology[scene] = signature, current
        changed = [cache for cache, demand in current.items() if before.get(cache) != demand]
        if not changed:
            continue
        paused = capture.live_viewports_paused(scene, windows)
        for cache in changed:
            if cache in before:
                resident.changed(cache, reload=False)
                capture.forget_cache_error(cache)
            if before.get(cache, ((), frozenset()))[1] != current[cache][1]:
                apply(cache, scene, graph=graph, freeze_live=paused)
        capture.request(scene)


def _poll_scene_sizes():
    """Catch edits to an off-screen source even if its depsgraph isn't evaluated."""
    sizes = {scene: render_output_size(scene, crop=False) for scene in bpy.data.scenes}
    changed = {scene for scene, size in sizes.items() if scene in _scene_sizes and _scene_sizes[scene] != size}
    _scene_sizes.clear()
    _scene_sizes.update(sizes)
    if not changed:
        return False

    from . import capture, ui

    for owner in sizes:
        if not owner.compositing_node_group:
            continue
        graph = capture.Graph(owner)
        for cache in graph.occurrences:
            if owner not in changed and not changed.intersection(graph.resolution_scenes(cache)):
                continue
            mark_stale(cache, owner)
            if cache.mode == "LIVE":
                mark_consumers_stale(cache, owner)
    ui.redraw()
    return True


def _poll_viewport_topology():
    # A link replacement in the node editor does not always produce a
    # compositor NodeTree depsgraph update. Check the live viewport topology
    # without invalidating pixels or rebuilding unchanged playback.
    from . import cache_settings, capture

    global _settings_topology
    if is_internal() or history_pending() or capture.render_paused():
        return 0.25
    dependency.prune_shader_tracking()
    signatures = {
        scene: _viewport_graph_signature(_scene_trees(scene))
        for scene in bpy.data.scenes if scene.compositing_node_group
    }
    topology_changed = _poll_scene_sizes() or signatures != _settings_topology
    if topology_changed:
        _settings_topology = signatures
        cache_settings.reconcile()
    viewports = {}
    manager = getattr(bpy.context, "window_manager", None)
    windows = tuple(manager.windows) if manager else ()
    _poll_live_topology(signatures, windows, topology_changed=topology_changed)
    for window in windows:
        if not window.screen:
            continue
        areas = []
        for area in window.screen.areas:
            if area.type != "VIEW_3D":
                continue
            space = area.spaces.active
            if space.shading.type == "RENDERED" and capture.viewport_compositor_enabled(space):
                areas.append(area)
        if areas:
            viewports.setdefault(window.scene, []).extend(areas)
    for scene in set(_viewport_topology) - viewports.keys():
        _viewport_topology.pop(scene)
    for scene, areas in viewports.items():
        trees = tuple(_scene_trees(scene))
        has_cached_output = any(
            node.bl_idname == PASS_CACHE and node.mode != "BYPASS"
            and (node.get(_RECORDS) or node.get(_LIVE_RECORDS) or viewport_record(node, scene))
            for tree in trees if tree.is_editable for node in tree.nodes
        )
        if not has_cached_output:
            _viewport_topology.pop(scene, None)
            continue
        signature = (
            scene.render.use_border, scene.render.use_crop_to_border, signatures.get(scene),
        )
        if signature != _viewport_topology.get(scene):
            apply_scene(scene)
            _viewport_topology[scene] = signature
            for area in areas:
                area.tag_redraw()
    return 0.25


def apply_scene(scene, *, final=False, viewport=None, freeze_live=False, history_action=None):
    if final and scene.compositing_node_group and scene.compositing_node_group.get("layer_cache_formal_replay"):
        return
    viewport = (not bpy.app.background and not final) if viewport is None else viewport
    graph = None
    for tree in _scene_trees(scene):
        if tree.is_editable:
            for cache in tree.nodes:
                if cache.bl_idname == PASS_CACHE:
                    if viewport and graph is None:
                        from .capture import Graph
                        graph = Graph(scene)
                    apply(cache, scene, final=final, viewport=viewport, graph=graph, freeze_live=freeze_live,
                          history_action=history_action)


def status(cache, scene):
    if cache.bl_idname == VOLUME_CACHE:
        if cache.playback_node().image:
            return "Cached frame {frame}", {"frame": cache.captured_frame}
        return "Cache is empty", {}
    if scene is None or cache.mode == "BYPASS":
        return "Bypass", {}
    frame = scene.frame_current
    if cache.mode == "LIVE":
        from .preview import displayed_frame

        source = displayed_frame(cache, scene)
        viewport = viewport_record(cache, scene, include_stale=True) if source == frame else None
        if viewport:
            if viewport.stale:
                return "Cached frame {frame} may be out of date", {"frame": frame}
            if not viewport.complete:
                return "Rendering live preview for frame {frame}", {"frame": frame}
            return "Cached frame {frame}", {"frame": frame}
        record = _saved_frame(cache, scene, source) if source is not None else None
    else:
        source, record = _chosen(cache, scene, frame)
    if record is None:
        return "Cache is empty", {}
    if source != frame:
        return "Current: {frame}F · Output: cached {source}F", {"frame": frame, "source": source}
    if not record.valid:
        return "Cached frame {frame} may be out of date", {"frame": frame}
    return "Cached frame {frame}", {"frame": frame}


def upstream_status(cache, scene, *, scopes=None):
    if scene is None or cache.mode == "BYPASS":
        return "", {}
    scope = (dependency.scopes(scene) if scopes is None else scopes).get(cache)
    frame = scene.frame_current
    for upstream in sorted(scope.cutoffs if scope else (), key=lambda node: node.name):
        if upstream.bl_idname == PASS_CACHE and upstream.mode == "MANUAL":
            source, record = _chosen(upstream, scene, frame)
            if record is None:
                return "An upstream node has no cached image", {}
            if source != frame or not record.valid:
                return "Cached frame {source} used by an upstream node may be out of date", {"source": source}
    return "", {}


def clear(cache, *, notify=True):
    from . import bake, live_refresh, manual_refresh, resident

    with internal():
        live_refresh.invalidate(cache)
        manual_refresh.cancel(cache)
        resident.changed(cache)
        clear_viewport(cache, restore=False)
        if cache.bl_idname == VOLUME_CACHE:
            images = [cache.playback_node().image]
            cache.playback_node().image = None
        else:
            images = set(_capture_images(cache).values())
            _discard_saved(cache, True, images)
            _discard_saved(cache, False, images)
            bake._records_changed(cache)
            cache[_VERSION] = 2
            active = bpy.context.scene
            if active:
                apply(cache, active)
        if notify:
            mark_consumers_stale(cache)
        _owned_remove(images)
        if cache.bl_idname == PASS_CACHE and cache.mode == "LIVE":
            from . import capture
            if bpy.context.scene:
                capture.request(bpy.context.scene)


def clear_all():
    for cache in tuple(all_caches()):
        clear(cache, notify=False)


def _hold_cross_scene_refresh(cache, scene, frame):
    from .capture import resolution_sources

    if scene is None or (frame is not None and frame != scene.frame_current):
        return False
    observation = _observed.get(scene, {}).get(cache)
    if observation is not None:
        sources = tuple(observation[0].sources)
    else:
        try:
            sources = resolution_sources(cache, scene)
        except ValueError:
            return False
    return len(sources) == 1 and sources[0][0] != scene and sources[0][0].render.engine == "CYCLES"


def keep_resident_for_offline(cache, scene):
    """Hand the current cross-scene signal to the next ordinary Live refresh."""
    if scene is None or cache.mode != "LIVE" or cache.mute:
        return False
    record = viewport_record(cache, scene, include_stale=True)
    if (not record or not record.resident or has_valid_frame(cache, scene, scene.frame_current)
            or not _hold_cross_scene_refresh(cache, scene, None)):
        return False
    keep = cache, scene, scene.frame_current, scene.frame_subframe
    clear_viewport(cache, restore=False, keep=keep)
    apply(cache, scene)
    return True


def mark_stale(cache, scene=None, *, frame=None, protected=(), update_playback=True, reload_preview=True):
    """Evict affected Live frames. Manual snapshots remain available as fallback."""
    from . import bake, capture, live_refresh, resident
    from .preview import displayed_frame

    job = bake.active_bake()
    if job and job._process is not None and job.cache == cache and (scene is None or job.scene == scene):
        job.invalidated = True
    live = cache.bl_idname == PASS_CACHE and cache.mode == "LIVE"
    hold_live = live and capture.hold_live(cache)
    hold_cross_scene = live and not cache.mute and _hold_cross_scene_refresh(cache, scene, frame)
    # The old image is available for playback, but never counts as a fresh result.
    keep = (cache, scene, scene.frame_current, scene.frame_subframe) if hold_cross_scene else None
    with internal():
        images = set()
        if live:
            live_refresh.invalidate(cache, scene, frame)
            resident.changed(cache, frame=frame, reload=reload_preview)
        changed = clear_viewport(cache, scene=scene, frame=frame, restore=False, keep=keep)
        for owner, bucket in _buckets(cache, live=live):
            if scene is not None and owner != scene:
                continue
            whole_bucket = frame is None and not protected and not live
            if whole_bucket and (cache, owner) in _stale_buckets:
                continue
            frozen_frame = (
                displayed_frame(cache, owner)
                if live and capture.live_viewports_paused(owner) else None
            )
            for key, data in tuple(bucket.items()):
                number = int(key)
                marker = cache, owner, number
                if marker in protected:
                    continue
                if frame is not None and number != frame:
                    continue
                held = live and owner is not None and (
                    (hold_live and number == owner.frame_current)
                    or (hold_cross_scene and owner == scene
                        and (number, data.get("subframe", 0.0)) == (scene.frame_current, scene.frame_subframe))
                    or marker in _held_live_frames
                )
                preserve = held or number == frozen_frame
                if live and not preserve:
                    images.update(data["images"].values())
                    del bucket[key]
                    changed = True
                elif data.get("valid", True):
                    data["valid"] = False
                    changed = True
                    if held:
                        _held_live_frames.add(marker)
            if whole_bucket:
                _stale_buckets.add((cache, owner))
        active = scene or bpy.context.scene
        if active and cache.bl_idname == PASS_CACHE:
            if (live and changed) or (update_playback and (changed or cache.mode == "MANUAL")):
                apply(cache, active, freeze_live=live and capture.live_viewports_paused(active))
            if live:
                capture.request(active)
        _owned_remove(images)
        if changed:
            bake._records_changed(cache, scene)
        return changed


def _mark_downstream(owner, upstreams, scopes, *, frame=None, protected=()):
    routes = {}
    for consumer, scope in scopes.items():
        for producer in scope.cutoffs:
            routes.setdefault(producer, []).append(consumer)
    pending = set(upstreams)
    seen = set(upstreams)
    while pending:
        for consumer in routes.get(pending.pop(), ()):
            if consumer in seen:
                continue
            seen.add(consumer)
            mark_stale(consumer, owner, frame=frame, protected=protected)
            if consumer.mode != "MANUAL":
                pending.add(consumer)


def mark_consumers_stale(cache, scene=None, *, frame=None, protected=()):
    """Invalidate consumers of an output whose selected image changed."""
    # A changed manual frame can change the nearest result for many frames.
    affected_frame = frame if cache.bl_idname == PASS_CACHE and cache.mode == "LIVE" else None
    for owner in ((scene,) if scene else bpy.data.scenes):
        _mark_downstream(owner, (cache,), dependency.scopes(owner), frame=affected_frame, protected=protected)


@persistent
def _frame_pre(scene, depsgraph=None):
    if not is_internal() and scene.compositing_node_group:
        _frame_update.add(scene)
        if not bpy.app.background:
            from .resident import prefetch_frame
            prefetch_frame(scene)


@persistent
def _frame_post(scene, depsgraph=None):
    if is_internal():
        return
    _frame_update.discard(scene)
    if not scene.compositing_node_group:
        return
    if not _observed.get(scene) and scene.compositing_node_group in _trees.get(scene, ()):
        return
    # A formal render uses the full-resolution variant and manages playback
    # through its own handlers instead.
    from . import capture
    if capture.render_paused():
        return
    apply_scene(scene, freeze_live=capture.live_viewports_paused(scene))
    _observe(scene)


def _observe(scene, source_memo=None):
    scopes = dependency.scopes(scene)
    dependency.track_shader_sources({source for scope in scopes.values() for source in scope.sources})
    if source_memo is None:
        source_memo = {}
    current = {cache: (scope, dependency.source_settings(scope, source_memo)) for cache, scope in scopes.items()}
    previous = _observed.get(scene, {})
    _observed[scene] = current
    _trees[scene] = frozenset(_scene_trees(scene))
    return previous, current


@persistent
def _depsgraph_post(scene, depsgraph):
    from . import capture

    if is_internal() or history_pending() or scene in _frame_update or capture.render_paused(include_bake=False):
        return
    events = tuple(depsgraph.updates)
    updates = {update.id.original for update in events}
    if not updates or not any(owner.compositing_node_group for owner in bpy.data.scenes):
        return
    from .ui import log, redraw

    source_memo = {}
    search = dependency.UpdateSearch(events)
    changed = False
    for owner in bpy.data.scenes:
        if not owner.compositing_node_group:
            continue
        known = _observed.get(owner, {})
        watched = _trees.get(owner, ())
        graph_changed = updates.intersection(watched) or owner.compositing_node_group not in watched
        source_settings_changed = any(
            source in updates for scope, _ in known.values() for source, _ in scope.sources
        )
        if owner in updates or graph_changed or source_settings_changed:
            previous, current = _observe(owner, source_memo)
        else:
            previous = current = known
        viewport_graph = None
        freeze_live = False
        if graph_changed and current and not bpy.app.background and bpy.context.scene == owner:
            from .capture import Graph
            viewport_graph = Graph(owner)
            freeze_live = capture.live_viewports_paused(owner)
        propagated = set()
        for cache, (scope, settings) in current.items():
            if cache not in previous:
                if cache.mode == "LIVE":
                    capture.request(owner)
                continue
            changed_scope = previous[cache] != (scope, settings)
            if not changed_scope and not search.affects(scope):
                if viewport_graph is not None:
                    apply(cache, owner, graph=viewport_graph, freeze_live=freeze_live)
                continue
            stale = mark_stale(cache, owner, update_playback=changed_scope)
            if cache.mode != "MANUAL":
                propagated.add(cache)
            if stale:
                changed = True
                log("cache-invalidated", node=cache.name, scene=owner.name, reason="upstream edit")
        if propagated:
            _mark_downstream(owner, propagated, {cache: scope for cache, (scope, _) in current.items()})
    if changed:
        redraw()


@persistent
def _reset(_unused=None, *, history_action=None):
    global _saving_viewports
    _reset_image_retirement()
    _saving_viewports = False
    _viewport_records.clear()
    _temporary.clear()
    _observed.clear()
    _trees.clear()
    _frame_update.clear()
    _viewport_topology.clear()
    _live_topology.clear()
    _settings_topology.clear()
    _scene_sizes.clear()
    _stale_buckets.clear()
    _held_live_frames.clear()
    dependency.reset_shader_tracking()
    scene = getattr(bpy.context, "scene", None)
    for cache in all_caches():
        _migrate(cache, scene)
    from . import cache_settings
    cache_settings.reconcile()
    for owner in bpy.data.scenes:
        if owner != scene:
            apply_scene(owner, history_action=history_action)
        _observe(owner)
    if scene:
        apply_scene(scene, history_action=history_action)
    _owned_remove(image for image in bpy.data.images if image.get("cache_viewport_image"))


def history_pending():
    return bpy.app.timers.is_registered(_restore_history)


def _discard_missing_history_frames(action):
    from .ui import log

    # Memfile undo can restore the node's frame properties without remapping
    # an Image that disappeared from Main. Compare pointers before reading
    # image data or letting any restored frame reach compositor playback.
    addresses = {image.as_pointer() for image in bpy.data.images}
    with internal():
        for cache in all_caches():
            if cache.bl_idname != PASS_CACHE:
                continue
            for live in (False, True):
                for scene, frames in _buckets(cache, live=live):
                    for frame, data in tuple(frames.items()):
                        images = data.get("images")
                        missing = ([key for key, image in images.items() if _image_address(image) not in addresses]
                                   if images else [])
                        if images and not missing:
                            continue
                        log("history_cache_frame_dropped", action=action, node=cache.name,
                            group=cache.id_data.name_full, frame=frame, live=live, channels=missing)
                        # Drop the whole frame to preserve all-channel capture semantics.
                        del frames[frame]


def _restore_history():
    global _pending_history_action
    from . import capture, migration, viewport_follow
    from .ui import log

    if is_internal() or capture._busy or capture.render_paused():
        return 0.1
    action = _pending_history_action or "history"
    _pending_history_action = None
    project = bpy.path.basename(bpy.data.filepath) or None
    log("history_restore_begin", action=action, project=project)
    _discard_missing_history_frames(action)
    migration._migrate()
    _reset(history_action=action)
    viewport_follow.reset()
    manager = getattr(bpy.context, "window_manager", None)
    for scene in {window.scene for window in manager.windows} if manager else ():
        if any(cache.mode == "LIVE" and not cache.mute and not has_valid_frame(cache, scene, scene.frame_current)
               for cache in _observed.get(scene, ())):
            capture.request(scene)
    log("history_restore_done", action=action, project=project)


@persistent
def _detach_playback_for_history(_unused):
    # A capture can replace an Image after Blender has written an undo step.
    # A reused playback tree can otherwise keep an Image that undo frees.
    # Keep the packed records for _restore_history to resolve after the undo.
    from .ui import debug_log_enabled, log

    trace = debug_log_enabled()
    with internal():
        for cache in all_caches():
            if cache.bl_idname == PASS_CACHE and cache.node_tree:
                for playback in cache.playback_nodes():
                    details = None
                    if trace:
                        details = _playback_log_details(cache, playback, action="history_detach")
                        log("playback_channel_begin", **details)
                    previous = playback.image
                    if previous is not None:
                        _set_playback_image(playback, previous, None, details)
                    if trace:
                        log("playback_channel_done", **details)


@persistent
def _after_undo(_unused):
    _reset_history("undo")


@persistent
def _after_redo(_unused):
    _reset_history("redo")


def _reset_history(action):
    global _pending_history_action
    _pending_history_action = action
    if bpy.app.background:
        _restore_history()
        return
    from . import capture, preview

    # The native undo callback can still be replacing Image IDs and node
    # trees. Discard runtime references here and rebind images on the timer.
    _reset_image_retirement()
    capture._clear_requests()
    preview._clear(None)
    if not history_pending():
        bpy.app.timers.register(_restore_history, first_interval=0.0)


@persistent
def _detach_viewports_for_save(_unused=None):
    global _saving_viewports
    if not _viewport_records:
        return
    _saving_viewports = True
    from .capture import _update_view_layer, render_paused
    final = render_paused()
    with internal():
        for cache, scene in {key[:2] for key in _viewport_records}:
            apply(cache, scene, viewport=False, final=final)
        if not final:
            _update_view_layer()


@persistent
def _restore_viewports_after_save(_unused=None):
    global _saving_viewports
    if not _saving_viewports:
        return
    _saving_viewports = False
    from .capture import _update_view_layer, render_paused
    if not render_paused():
        with internal():
            for cache, scene in {key[:2] for key in _viewport_records}:
                apply(cache, scene)
            _update_view_layer()


_HANDLERS = (
    (bpy.app.handlers.frame_change_pre, _frame_pre),
    (bpy.app.handlers.frame_change_post, _frame_post),
    (bpy.app.handlers.depsgraph_update_post, _depsgraph_post),
    (bpy.app.handlers.load_post, _reset),
    (bpy.app.handlers.undo_pre, _detach_playback_for_history),
    (bpy.app.handlers.redo_pre, _detach_playback_for_history),
    (bpy.app.handlers.undo_post, _after_undo),
    (bpy.app.handlers.redo_post, _after_redo),
    (bpy.app.handlers.save_pre, _detach_viewports_for_save),
    (bpy.app.handlers.save_post, _restore_viewports_after_save),
    (bpy.app.handlers.save_post_fail, _restore_viewports_after_save),
)


def register():
    for handlers, fn in _HANDLERS:
        handlers.append(fn)
    if hasattr(bpy.data, "scenes"):
        _reset()
    else:
        bpy.app.timers.register(_reset)
    if not bpy.app.background:
        bpy.app.timers.register(_poll_viewport_topology, persistent=True)


def unregister():
    global _pending_history_action
    for handlers, fn in _HANDLERS:
        handlers.remove(fn)
    for timer in (_reset, _poll_viewport_topology, _restore_history):
        if bpy.app.timers.is_registered(timer):
            bpy.app.timers.unregister(timer)
    _pending_history_action = None
    if hasattr(bpy.data, "scenes"):
        for cache, scene in {key[:2] for key in _viewport_records}:
            clear_viewport(cache, scene=scene)
        clear_temporary()
    _reset_image_retirement()
    _observed.clear()
    _trees.clear()
    _frame_update.clear()
    _viewport_topology.clear()
    _live_topology.clear()
    _settings_topology.clear()
    _scene_sizes.clear()
    _stale_buckets.clear()
    _held_live_frames.clear()
    dependency.reset_shader_tracking()
