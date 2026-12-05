"""Build the legacy Blender add-on ZIP for Install from Disk."""
import ast
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

root = Path(__file__).resolve().parent
source = root / "wardrobe_export.py"
tree = ast.parse(source.read_bytes())
info = next(ast.literal_eval(node.value) for node in tree.body
            if isinstance(node, ast.Assign) and isinstance(node.targets[0], ast.Name)
            and node.targets[0].id == "bl_info")
version = ".".join(map(str, info["version"]))
destination = root / "release" / f"Wardrobe-Blender-Exporter-{version}.zip"
destination.parent.mkdir(exist_ok=True)
with ZipFile(destination, "w", ZIP_DEFLATED) as archive:
    archive.write(source, "wardrobe_export/__init__.py")
print(destination)
