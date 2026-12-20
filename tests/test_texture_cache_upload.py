import importlib
import os
from pathlib import Path
import shutil
from zipfile import ZipFile

import pytest


bat = importlib.import_module(f"{Path(__file__).parents[1].name}.utils.bat_utils")


@pytest.mark.parametrize("upload_type", ["ZIP", "PROJECT"])
def test_upload_only_includes_current_referenced_caches_on_request(tmp_path, upload_type):
    fixtures = Path(__file__).parent / "bat" / "blendfiles"
    blend = tmp_path / "material_textures.blend"
    shutil.copyfile(fixtures / blend.name, blend)
    image = tmp_path / "textures/Bricks/brick_dotted_04-color.jpg"
    folder = image.parent / "blender_tx"
    folder.mkdir(parents=True)
    image.write_bytes(b"original")
    valid = folder / f"{image.name}.0-{'A' * 32}.tx"
    stale = folder / f"{image.name}.0-{'B' * 32}.tx"
    unrelated = folder / f"private.png.0-{'C' * 32}.tx"
    for path in (valid, stale, unrelated):
        path.write_bytes(b"cache")
        os.utime(path, (1700000000, 1700000000))
    os.utime(image, (1700000000, 1700000000))
    os.utime(stale, (1699999900, 1699999900))

    try:
        for enabled in (True, False):
            deps, missing, unreadable, usages, _ = bat.trace_dependencies(
                blend, upload_texture_cache=enabled
            )
            if upload_type == "ZIP":
                target = tmp_path / f"{enabled}.zip"
                bat.pack_blend(blend, target, pre_traced_deps=usages)
                with ZipFile(target) as archive:
                    assert archive.testzip() is None
                    names = archive.namelist()
            else:
                files = bat.pack_blend(
                    blend, "", method="PROJECT", project_path=tmp_path,
                    pre_traced_deps=list(set(deps) - missing - unreadable.keys()),
                )
                names = [path.relative_to(tmp_path).as_posix() for path in files]
            assert image.relative_to(tmp_path).as_posix() in names
            assert [name for name in names if name.endswith(".tx")] == (
                [valid.relative_to(tmp_path).as_posix()] if enabled else []
            )
    finally:
        bat.blendfile.close_all_cached()
