# SPDX-License-Identifier: GPL-3.0-or-later

"""Snapshot and process I/O shared by the interactive offline captures."""

import json
import os
from pathlib import Path
import subprocess

import bpy

from . import storage
from .resident import worker_environment
from .ui import cache_limit_bytes, log


def node_address(cache, scene):
    return {"tree": cache.id_data.name, "node": cache.name,
            "scene_tree": cache.id_data == scene.compositing_node_group}


def start(folder, options):
    addon = bpy.context.preferences.addons.get("cycles")
    prefs = addon.preferences if addon else None
    options["devices"] = ({"backend": prefs.compute_device_type,
                           "ids": [device.id for device in prefs.devices if device.use]}
                          if prefs and prefs.compute_device_type != "NONE" else {})
    options["limit"] = cache_limit_bytes()
    options["exr_results"] = True
    (folder / "request.json").write_text(json.dumps(options), encoding="utf-8")
    with storage.internal():
        result = bpy.ops.wm.save_as_mainfile(
            filepath=str(folder / "snapshot.blend"), copy=True, relative_remap=True, compress=False,
        )
    if "FINISHED" not in result:
        raise RuntimeError("Could not create the isolated preview copy.")
    script = Path(__file__).with_name("manual_refresh_worker.py")
    args = [bpy.app.binary_path, "--factory-startup", "--background", "--disable-autoexec", "-t", "6",
            "--python-exit-code", "1", "--python", str(script), "--", str(folder), str(os.getpid())]
    with (folder / "worker.log").open("wb") as output:
        return subprocess.Popen(args, env=worker_environment(folder), cwd=folder, stdin=subprocess.DEVNULL,
                                stdout=output, stderr=subprocess.STDOUT,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def response(folder, code):
    path = folder / "response.json"
    if path.is_file():
        result = json.loads(path.read_text(encoding="utf-8"))
        if "error" in result:
            raise RuntimeError(result["error"])
        if not code:
            return result
    with (folder / "worker.log").open("rb") as output:
        output.seek(max(0, output.seek(0, os.SEEK_END) - 1600))
        log("background_capture_worker_output", output=output.read().decode("utf-8", errors="replace"))
    raise RuntimeError("The background cache process ended without a result")


def export_images(folder, images):
    files = {}
    for image in images:
        packed = image.packed_file
        if packed is None:
            raise ValueError("The background process did not return all cache images")
        path = folder / f"result-{len(files)}.exr"
        path.write_bytes(packed.data)
        files[image.name] = {
            "file": path.name, "path": image.filepath_raw,
            "colorspace": image.colorspace_settings.name, "alpha": image.alpha_mode,
            "domain_restored": bool(image.get("cache_domain_restored")),
            "original_size": tuple(image.get("cache_original_size", ())),
        }
    return files


def import_images(folder, files, names):
    # Load the packed bytes directly. Appending from a .blend can recalculate
    # existing custom node group user counts and leave a group unsaved on copy.
    images = {}
    try:
        for name in dict.fromkeys(names):
            spec = files[name]
            path = folder / spec["file"]
            image = bpy.data.images.load(str(path), check_existing=False)
            images[name] = image
            image["volume_cache_owned"] = True
            image.colorspace_settings.name = spec["colorspace"]
            image.alpha_mode = spec["alpha"]
            image.pack()
            if image.packed_file is None or image.packed_file.size != path.stat().st_size:
                raise ValueError("The background process did not return all cache images")
            image.name = name
            image.filepath_raw = spec["path"]
            if spec["domain_restored"]:
                image["cache_domain_restored"] = True
            if spec["original_size"]:
                image["cache_original_size"] = spec["original_size"]
    except BaseException:
        storage._owned_remove(images.values())
        raise
    return images
