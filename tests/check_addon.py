"""Run with Blender in background mode. Optionally pass the install ZIP after --."""
import importlib.util
import sys
import zipfile
from pathlib import Path

import bpy

root = Path(__file__).resolve().parents[1]
if "--" in sys.argv:
    archive = Path(sys.argv[sys.argv.index("--") + 1]).resolve()
    with zipfile.ZipFile(archive) as files:
        assert files.namelist() == ["wardrobe_export/__init__.py"]
    sys.path.insert(0, str(archive))
    import wardrobe_export as addon
else:
    spec = importlib.util.spec_from_file_location("wardrobe_export", root / "wardrobe_export.py")
    addon = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(addon)
addon.register()
try:
    def collection(name, parent):
        created = bpy.data.collections.new(name)
        parent.children.link(created)
        return created

    outfit = collection("Sample Outfit", bpy.context.scene.collection)
    control = collection("Sleeve Length", outfit)
    short = collection("Short", control)
    long = collection("Long", control)
    sleeves = bpy.data.objects.new("SampleBody - Long Sleeves", bpy.data.meshes.new("Sleeves"))
    long.objects.link(sleeves)
    bpy.context.scene.wardrobe_export.collection = outfit
    bpy.context.view_layer.update()
    for option in (short, long):
        assert bpy.ops.wardrobe.preview(axis_name=control.name, option_name=option.name) == {"FINISHED"}
        assert sleeves.hide_get() == (option == short)
    assert bpy.ops.wardrobe.set_default() == {"FINISHED"}
    assert control.wardrobe_default_option == long
    print("PASS: registered the add-on, switched mesh visibility and saved the default.")
finally:
    addon.unregister()
