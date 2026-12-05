bl_info = {
    "name": "Genshin Wardrobe — Outfit Exporter",
    "author": "Genshin Wardrobe",
    "version": (1, 6, 0),
    "blender": (3, 6, 0),
    "location": "3D Viewport > Sidebar > Wardrobe",
    "category": "Import-Export",
}

import json
import hashlib
import itertools
import os
import re
import struct
import tempfile
import textwrap
import zipfile
import zlib
from pathlib import Path

import bpy
from bpy.props import BoolProperty, CollectionProperty, IntProperty, PointerProperty, StringProperty
from bpy_extras.io_utils import ExportHelper, axis_conversion


def require(condition, message):
    if not condition:
        raise ValueError(message)


def author_label(collection):
    return collection.wardrobe_label or collection.name


def ordered_axes(root):
    remaining = dict.fromkeys(root.children)
    ordered = []
    for entry in root.wardrobe_axis_order:
        if entry.axis in remaining:
            ordered.append(entry.axis)
            del remaining[entry.axis]
    return ordered + list(remaining)


def set_axis_order(root, axes):
    axes = list(axes)
    require(len(axes) == len(root.children) and set(axes) == set(root.children),
            "The order must include every switch in this outfit exactly once.")
    root.wardrobe_axis_order.clear()
    for axis in axes:
        root.wardrobe_axis_order.add().axis = axis


def scene_parts(root):
    require(root is not None, "Choose the outfit collection.")
    parts = {}
    axes = []

    for obj in root.objects:
        if obj.type == 'MESH':
            parts[obj] = {}
    for axis_index, axis in enumerate(root.children):
        options = list(axis.children)
        require(not any(obj.type == 'MESH' for obj in axis.objects),
                f"Move the meshes in “{axis.name}” into an option collection or the outfit root.")
        require(len(options) >= 2, f"Add at least two option collections to “{axis.name}”.")
        require(len(options) <= 64, f"Wardrobe supports up to 64 options in “{axis.name}”.")
        title = author_label(axis)
        labels = [author_label(opt) for opt in options]
        require(len(set(labels)) == len(labels), f"Each option in “{title}” needs a unique name.")
        for label in [title, *labels]:
            require(label == label.strip() and label and not any(ord(c) < 32 for c in label),
                    f"Check the spaces and line breaks in “{label}”.")
        require(any(opt.wardrobe_textures or opt.wardrobe_texture_layers or opt.wardrobe_opacity_masks or
                    any(obj.type == 'MESH' for obj in opt.all_objects) for opt in options),
                f"All options in “{axis.name}” are empty. Add a mesh, a texture folder or a mask folder.")
        for value, option in enumerate(options):
            for obj in option.all_objects:
                if obj.type != 'MESH':
                    continue
                if obj in parts:
                    require(parts[obj], f"“{obj.name}” appears in both the outfit root and an option. Choose whether it is always visible or only visible with that option.")
                    require(obj.wardrobe_combine, f"“{obj.name}” belongs to multiple options. Enable Combine Collection Conditions for this mesh or keep it in a single option.")
                parts.setdefault(obj, {}).setdefault(axis_index, []).append(value)
        axes.append((title, labels))
    require(parts, "The selected collection contains no outfit meshes.")
    return axes, parts


def visibility_expression(conditions):
    terms = []
    for axis, options in conditions.items():
        tests = [f"$detail{axis} == {value}" for value in options]
        terms.append(tests[0] if len(tests) == 1 else "(" + " || ".join(tests) + ")")
    return " && ".join(terms)


def option_index(axis, option):
    return max(0, axis.children.find(option.name)) if option else 0


def selector_gates(root):
    owners = {option: (i, j) for i, axis in enumerate(root.children)
              for j, option in enumerate(axis.children)}
    gates = {}
    for i, axis in enumerate(root.children):
        option = axis.wardrobe_show_when
        if option:
            require(option in owners and owners[option][0] != i,
                    f"For “{axis.name}”, select an option from a different switch in this outfit.")
            gates[i] = owners[option]
    for start in gates:
        seen = set()
        i = start
        while i in gates:
            require(i not in seen, f"The visibility conditions for “{root.children[start].name}” form a cycle.")
            seen.add(i)
            i = gates[i][0]
    return gates


def selector_visible(i, chosen, gates):
    while i in gates:
        i, value = gates[i]
        if chosen[i] != value:
            return False
    return True


def part_choices(axes, obj):
    result = {}
    for axis in axes:
        options = tuple(o for o in axis.children if obj.name in o.all_objects)
        if options:
            result[axis] = options
    return result


def choice_text(choices):
    terms = [[author_label(o) for o in options] for options in choices.values()]
    terms.sort(key=lambda labels: len(labels) > 1)
    return " + ".join(labels[0] if len(labels) == 1 else "(" + " or ".join(labels) + ")" for labels in terms)


def part_rule(root, obj, choices=None):
    choices = part_choices(ordered_axes(root), obj) if choices is None else choices
    if obj.name in root.objects:
        return "Linked to both an option and the outfit root" if choices else "Always"
    return choice_text(choices) if choices else "Outside the outfit collection"


def other_models(root, obj, axes, choices):
    # Compare the other models linked to the same option. The collection alone
    # may also contain a shirt, a belt, etc. with different visibility rules.
    if len(choices) < 2 or not obj.wardrobe_combine or obj.name in root.objects:
        return []
    groups = []
    for axis, selected in choices.items():
        fixed = {a: options for a, options in choices.items() if a != axis}
        if len(selected) == 1 and any(len(options) > 1 for options in fixed.values()):
            continue  # Keep the chosen length when examining alternate fits.
        others = [o for o in axis.children if o not in selected]
        if not others:
            continue
        other_axes = [a for a in axes if a != axis]
        matches = {}
        fixed_options = next(iter(fixed.values()))
        linked = {o for option in fixed_options for o in option.all_objects}
        linked.difference_update(o for option in selected for o in option.all_objects)
        eligible = {o for o in linked if o.type == 'MESH' and o.wardrobe_combine and o.name not in root.objects
                    and part_choices(other_axes, o) == fixed}
        for option in others:
            names = tuple(sorted(peer.name for peer in option.all_objects if peer in eligible))
            if names:
                matches.setdefault(names, []).append(author_label(option))
        if matches:
            fixed_text = choice_text(fixed)
            title = f"Other models for “{fixed_text}”"
            if sum(map(len, matches.values())) == len(others):
                title = f"“{fixed_text}” has a model for every option in “{author_label(axis)}”."
            groups.append((title, matches))
    return groups


def reference_groups(path):
    require(path.is_file() and path.name.lower() == "hash.json", "Choose hash.json from the character’s source folder.")
    with path.open(encoding="utf-8-sig") as f:
        data = json.load(f)
    require(isinstance(data, list) and data, "The character component list is missing from hash.json.")
    groups = {}
    texture_hashes = {}
    for component in data:
        prefix = path.parent.name + component["component_name"]
        classes = component["object_classifications"]
        require(len(classes) == len(component["object_indexes"]), f"{prefix} has different numbers of groups and starting indices.")
        for i, group in enumerate(classes):
            name = prefix + group
            require(re.fullmatch(r"[\w.-]+", name) and name not in groups, f"Invalid or duplicate group name “{name}”.")
            texture_lists = component.get("texture_hashes", [])
            if i < len(texture_lists):
                for kind, ext, texture_hash in texture_lists[i]:
                    if ext.lower() == ".dds":
                        texture_hashes[(name + kind).casefold()] = texture_hash
            if component.get("ib"):
                groups[name] = (component, i)
    return groups, texture_hashes


def texture_folder(path, allowed=None):
    if not path:
        return {}
    folder = Path(bpy.path.abspath(path))
    require(folder.is_dir(), f"Texture folder “{folder}” was not found.")
    result = {}
    for file in sorted(folder.iterdir()):
        if not file.is_file() or file.suffix.lower() not in {".dds", ".png"}:
            continue
        key = file.stem.casefold()
        require(allowed is None or key in allowed, f"{file.name} does not match a texture in hash.json.")
        require(key not in result, f"Two images in “{folder.name}” replace {file.stem}.")
        result[key] = file
    require(result, f"No DDS or PNG files were found in “{folder}”.")
    return result


def vertex_layout(ref, name):
    files = list(ref.glob(name + "-vb0*.txt"))
    require(len(files) == 1, f"The character folder must contain exactly one source file matching {name}-vb0*.txt.")
    with files[0].open("rb") as f:
        header = f.read(16384).split(b"vertex-data:", 1)[0].decode("ascii", errors="replace")
    elements = re.findall(r"SemanticName:\s*(\w+)\s+SemanticIndex:\s*(\d+)\s+Format:\s*(\w+)", header)
    fixed = [("POSITION", "0", "R32G32B32_FLOAT"), ("NORMAL", "0", "R32G32B32_FLOAT"),
             ("TANGENT", "0", "R32G32B32A32_FLOAT"), ("BLENDWEIGHT", "0", "R32G32B32A32_FLOAT"),
             ("BLENDINDICES", "0", "R32G32B32A32_SINT"), ("COLOR", "0", "R8G8B8A8_UNORM")]
    uv_count = len(elements) - len(fixed)
    expected = fixed + [("TEXCOORD", str(i), "R32G32_FLOAT") for i in range(uv_count)]
    stride = re.search(r"^stride:\s*(\d+)", header, re.M)
    require(uv_count > 0 and expected == elements and stride and int(stride[1]) == 76 + 8 * uv_count,
            f"The exporter does not yet support the vertex format in {files[0].name}.")
    return uv_count


def object_geometry(obj, graph, uv_count):
    require(not any(k.startswith("3DMigoto:VGMap") for k in obj.keys()), f"“{obj.name}” uses a separate bone remapping table.")
    for mod in obj.modifiers:
        if mod.type == 'ARMATURE' and mod.show_viewport and mod.object:
            require(mod.object.data.pose_position == 'REST', f"Set the armature to Rest Position before exporting “{obj.name}”.")
    evaluated = obj.evaluated_get(graph)
    mesh = evaluated.to_mesh(preserve_all_data_layers=True, depsgraph=graph)
    try:
        uv_names = [("TEXCOORD" if i == 0 else f"TEXCOORD{i}") + ".xy" for i in range(uv_count)]
        uvs = [mesh.uv_layers.get(name) for name in uv_names]
        for name, layer in zip(uv_names, uvs):
            require(layer is not None, f"“{obj.name}” is missing UV layer {name}.")
        flips = [bool(obj.get("3DMigoto:" + name, {}).get("flip_v", True)) for name in uv_names]
        colors = mesh.color_attributes.get("COLOR")
        require(colors and colors.domain in {'CORNER', 'POINT'}, f"“{obj.name}” needs a color attribute named COLOR.")
        mesh.calc_loop_triangles()
        require(mesh.loop_triangles, f"Mesh “{obj.name}” contains no triangles.")
        require(all(poly.loop_total <= 4 for poly in mesh.polygons),
                f"Add a Triangulate modifier to “{obj.name}” to prepare faces with five or more vertices.")
        mesh.calc_tangents(uvmap=uv_names[0])
        to_game = axis_conversion(from_forward='-Z', from_up='Y').inverted().to_4x4() @ evaluated.matrix_world
        linear = to_game.to_3x3()
        require(abs(linear.determinant()) > 1e-12, f"“{obj.name}” has zero scale.")
        normal_matrix = linear.inverted().transposed()
        mirrored = linear.determinant() < 0
        vertex_data, records, indices = {}, [], []
        weight_cache = {}
        for tri in mesh.loop_triangles:
            corners = tuple(tri.loops)
            for li in ((corners[0], corners[2], corners[1]) if mirrored else corners):
                loop = mesh.loops[li]
                vi = loop.vertex_index
                vertex = mesh.vertices[vi]
                if vi not in weight_cache:
                    weights = sorted((g for g in vertex.groups if g.weight > 0), key=lambda g: -g.weight)
                    require(0 < len(weights) <= 4, f"Vertex {vi} in “{obj.name}” must have between one and four bone weights.")
                    names = [obj.vertex_groups[g.group].name for g in weights]
                    require(all(n.isascii() and n.isdecimal() and int(n) < 2**31 for n in names),
                            f"“{obj.name}” needs the numbered bone groups from the source model.")
                    pad = [0] * (4 - len(weights))
                    weight_cache[vi] = struct.pack("<4f4i", *([g.weight for g in weights] + pad), *([int(n) for n in names] + pad))
                normal = (normal_matrix @ loop.normal).normalized()
                # Genshin's character tangent stores the outline direction.
                position = struct.pack("<10f", *(to_game @ vertex.co), *normal, *normal, loop.bitangent_sign * (-1 if mirrored else 1))
                sample = colors.data[li if colors.domain == 'CORNER' else vi]
                # GIMI's byte COLOR carries numeric vertex channels, including outline masks.
                color = sample.color_srgb if colors.data_type == 'BYTE_COLOR' else sample.color
                tex = bytes(max(0, min(255, round(c * 255))) for c in color)
                for layer, flip in zip(uvs, flips):
                    u, v = layer.data[li].uv
                    tex += struct.pack("<2f", u, 1 - v if flip else v)
                record = (position, weight_cache[vi], tex)
                index = vertex_data.get(record)
                if index is None:
                    index = len(records)
                    records.append(record)
                    vertex_data[record] = index
                indices.append(index)
        return records, indices
    finally:
        evaluated.to_mesh_clear()


def mask_folder(path, allowed=None):
    masks = texture_folder(path, allowed)
    for mask in masks.values():
        require(mask.suffix.lower() == ".dds", f"Save mask “{mask.name}” as a DDS file.")
    return masks


def variant_texture_maps(root, textures, allowed=None, *, masks=False):
    variant_maps = {}
    for axis, collection in enumerate(root.children):
        folders = [mask_folder(option.wardrobe_opacity_masks, allowed) if masks else
                   texture_folder(option.wardrobe_textures, allowed) for option in collection.children]
        for key in sorted(set().union(*folders)):
            base = textures.get(key)
            options = [folder.get(key, base) for folder in folders]
            require(masks or all(options), f"For “{collection.name}”, put {key} in every option or in the shared texture folder.")
            if key in variant_maps:
                other = root.children[variant_maps[key][0]].name
                hint = "" if masks else " For embroidery or other decorations, use PNG Layers with a transparent background."
                raise ValueError(f"“{other}” and “{collection.name}” both replace the entire {key} map.{hint}")
            variant_maps[key] = (axis, options)
    return variant_maps


def read_atlas(file):
    import numpy as np
    image = bpy.data.images.load(str(file), check_existing=False)
    try:
        image.colorspace_settings.name = 'Non-Color'
        image.alpha_mode = 'CHANNEL_PACKED'
        width, height = image.size
        require(width and height and image.channels == 4, f"Could not read RGBA data from {file.name}.")
        pixels = np.empty(width * height * 4, dtype=np.float32)
        image.pixels.foreach_get(pixels)
        return np.rint(np.clip(pixels.reshape(height, width, 4), 0, 1) * 255).astype(np.uint8)
    finally:
        bpy.data.images.remove(image)


def layered_atlas(base, layers):
    if not layers:
        return base
    import numpy as np
    # Blender cleans its session directory on exit. Pack preview copies into the blend on use.
    files = [base, *layers]
    stamps = [(str(p.resolve()), p.stat().st_size, p.stat().st_mtime_ns) for p in files]
    digest = hashlib.sha256(repr(stamps).encode()).hexdigest()
    folder = Path(bpy.app.tempdir) / "wardrobe-atlases" / digest
    output = folder / (base.stem + ".png")
    if output.exists():
        return output
    pixels = read_atlas(base)
    for file in layers:
        overlay = read_atlas(file)
        require(overlay.shape == pixels.shape, f"PNG layer “{file}” must have the same dimensions as “{base}”.")
        alpha = overlay[:, :, 3:4].astype(np.uint16)
        # The game's base alpha can store unrelated material data, including zero.
        pixels[:, :, :3] = (pixels[:, :, :3] * (255 - alpha) + overlay[:, :, :3] * alpha + 127) // 255
    height, width = pixels.shape[:2]
    def chunk(tag, data):
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data))
    rows = np.zeros((height, 1 + width * 4), dtype=np.uint8)
    rows[:, 0] = 1  # PNG Sub filter after flipping Blender's bottom-up rows.
    filtered = rows[:, 1:].reshape(pixels.shape)
    filtered[:] = pixels[::-1]
    filtered[:, 1:] -= pixels[::-1, :-1]
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        with staged.open('wb') as stream:
            stream.write(b"\x89PNG\r\n\x1a\n" + chunk(b'IHDR', struct.pack('>2I5B', width, height, 8, 6, 0, 0, 0)))
            stream.write(chunk(b'IDAT', zlib.compress(rows, 4)))
            stream.write(chunk(b'IEND', b''))
        os.replace(staged, output)
    finally:
        staged.unlink(missing_ok=True)
    return output


class AtlasVariants:
    def __init__(self, base, switch=None):
        self.base = base
        self.switch = switch
        self.layers = {}

    def file(self, choices):
        base = self.switch[1][choices[self.switch[0]]] if self.switch else self.base
        layers = [paths[choices[axis]] for axis, paths in self.layers.items() if paths[choices[axis]]]
        return layered_atlas(base, layers)

    def bindings(self):
        axes = dict(self.layers)
        if self.switch:
            axes[self.switch[0]] = self.switch[1]
        for values in itertools.product(*(range(len(paths)) for paths in axes.values())):
            choices = dict(zip(axes, values))
            yield " && ".join(f"$detail{i} == {v}" for i, v in choices.items()), self.file(choices)


def atlas_variants(root, textures, allowed=None):
    full = variant_texture_maps(root, textures, allowed)
    result = {k: AtlasVariants(textures.get(k), switch) for k, switch in full.items()}
    for i, axis in enumerate(root.children):
        folders = [texture_folder(o.wardrobe_texture_layers, allowed) for o in axis.children]
        for key in sorted(set().union(*folders)):
            require(key in full or key in textures, f"PNG layer “{key}” needs a shared base texture or an option-specific base texture.")
            files = [f.get(key) for f in folders]
            require(all(p.suffix.lower() == '.png' for p in files if p), f"Decoration layers for “{key}” must be PNG files.")
            result.setdefault(key, AtlasVariants(textures.get(key))).layers[i] = files
    return result


def mask_gates(root):
    options = {option: (i, j) for i, axis in enumerate(root.children)
               for j, option in enumerate(axis.children)}
    gates = {}
    for i, axis in enumerate(root.children):
        option = axis.wardrobe_mask_when
        if option and any(o.wardrobe_opacity_masks for o in axis.children):
            require(option in options and options[option][0] != i,
                    f"For the masks in “{axis.name}”, choose an option from a different switch in this outfit.")
            gates[i] = options[option]
    return gates


def write_package(context, destination):
    settings = context.scene.wardrobe_export
    root = settings.collection
    require(root and root in list(context.scene.collection.children_recursive) + [context.scene.collection],
            "Choose a collection from the current scene.")
    axes, parts = scene_parts(root)
    # A migrated project can reserve its historical key slots (including gaps).
    reserved = [axis.wardrobe_key_slot for axis in root.children if axis.wardrobe_key_slot >= 0]
    require(len(axes) <= 48 and len(reserved) == len(set(reserved)), "Check the number of switches and make sure each uses a different key.")
    slots = {}
    free = set(range(48)) - set(reserved)
    for i, axis in enumerate(root.children):
        slot = axis.wardrobe_key_slot
        if slot < 0:
            slot = i if i in free else min(free)
            free.remove(slot)
        slots[i] = slot
    ref = Path(bpy.path.abspath(settings.reference))
    groups, texture_hashes = reference_groups(ref)
    assigned = {}
    for obj, condition in parts.items():
        matches = [name for name in groups if re.match(re.escape(name) + r"(?:$|[^\w]|_)", obj.name, re.I)]
        require(len(matches) == 1, f"The name “{obj.name}” must start with exactly one character group name from “{ref.parent.name}”.")
        assigned.setdefault(matches[0], []).append((obj, condition))
    textures = texture_folder(settings.textures, texture_hashes)
    group_names = {name.casefold() for name in assigned}
    masks = mask_folder(settings.opacity_masks, group_names)
    variant_masks = variant_texture_maps(root, masks, group_names, masks=True)
    gates = mask_gates(root)
    variant_maps = atlas_variants(root, textures, texture_hashes)
    menu_gates = selector_gates(root)
    graph = context.evaluated_depsgraph_get()
    ini = []
    if axes:
        ini.append("[Constants]")
        for i, axis in enumerate(root.children):
            ini.append(f"global persist $detail{i} = {option_index(axis, axis.wardrobe_default_option)}")
        # Stable collection indices identify saved choices and their keyboard shortcuts.
        display = ordered_axes(root)
        def ancestors(axis):
            conditions = []
            i = root.children.find(axis.name)
            while i in menu_gates:
                i, value = menu_gates[i]
                conditions.append(f"$detail{i} == {value}")
            return conditions
        # The importer resolves parents first; wardrobe.order restores the author's layout.
        for axis in sorted(display, key=lambda a: len(ancestors(a))):
            i = root.children.find(axis.name)
            caption, labels = axes[i]
            slot = slots[i]
            ini.extend(["", f"[KeyWardrobe{slot}]", f"; wardrobe.title = {caption}"])
            if root.wardrobe_axis_order or menu_gates:
                ini.append(f"; wardrobe.order = {display.index(axis)}")
            if i in menu_gates:
                ini.append("condition = " + " && ".join(ancestors(axis)))
            ini.extend(f"; wardrobe.option.{j} = {label}" for j, label in enumerate(labels))
            # Wardrobe selects these keys offline. Assign distinct keyboard chords for ordinary small sets.
            key = ("ctrl " if slot % 24 < 12 else "alt ") + ("shift " if (slot // 24) % 2 else "") + f"F{slot % 12 + 1}"
            ini.extend([f"key = {key}", "type = cycle", f"$detail{i} = " + ",".join(str(j) for j in range(len(labels)))])
    def section(name, *lines):
        ini.extend(["", "[" + name + "]", *lines])

    destination = Path(destination)
    with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".wardrobe-", suffix=".tmp", delete=False) as tmp:
        staged = Path(tmp.name)
    try:
        with zipfile.ZipFile(staged, "w", zipfile.ZIP_DEFLATED, compresslevel=4) as archive:
            bound_maps = set()
            image_resources = {}
            def image_resource(file):
                if file not in image_resources:
                    n = len(image_resources)
                    image_resources[file] = (f"ResourceImage{n}{file.stem}", f"Images/{n}/{file.name}")
                return image_resources[file][0]
            def bind_mask(mask):
                return ["ps-t69 = " + image_resource(mask), r"run = CommandList\TexFx\T.1"]
            for component in {id(groups[name][0]): groups[name][0] for name in assigned}.values():
                prefix = ref.parent.name + component["component_name"]
                names = [prefix + c for c in component["object_classifications"]]
                missing = [name for name in names if name not in assigned]
                require(not missing, f"Add the remaining parts of component “{prefix}” to the collection: " + ", ".join(missing))
                for k in ("position_vb", "blend_vb", "texcoord_vb", "ib"):
                    require(re.fullmatch("[0-9a-fA-F]{8}", component.get(k, "")), f"{prefix} is missing hash {k}.")
                streams = [bytearray(), bytearray(), bytearray()]
                count = 0
                uv_count = vertex_layout(ref.parent, names[0])
                section("TextureOverride" + prefix + "IB", "hash = " + component["ib"], "handling = skip")
                for name in names:
                    _, group = groups[name]
                    section("TextureOverride" + name, "hash = " + component["ib"],
                            f"match_first_index = {component['object_indexes'][group]}", "ib = Resource" + name)
                    maps = component.get("texture_hashes", [])
                    for slot, (kind, ext, _) in enumerate(maps[group] if group < len(maps) else []):
                        key = (name + kind).casefold()
                        if key in variant_maps:
                            for condition, file in variant_maps[key].bindings():
                                ini.extend(["if " + condition, f"ps-t{slot} = {image_resource(file)}", "endif"])
                            bound_maps.add(key)
                    group_key = name.casefold()
                    base_mask = masks.get(group_key)
                    mask_axis, options = variant_masks.get(group_key, (None, [base_mask]))
                    gate = gates.get(mask_axis)
                    if gate:
                        ini.append(f"if $detail{gate[0]} == {gate[1]}")
                    for value, mask in enumerate(options):
                        if mask:
                            if mask_axis is not None:
                                ini.append(f"if $detail{mask_axis} == {value}")
                            ini.extend(bind_mask(mask))
                            if mask_axis is not None:
                                ini.append("endif")
                    if gate:
                        if base_mask:
                            ini.extend(["else", *bind_mask(base_mask)])
                        ini.append("endif")
                    # Each part draws its own collection ranges. This also preserves independent controls
                    # in Wardrobe versions whose flat draw-range reader enumerates complete outfits.
                    if axes:
                        ini.append("run = CommandListDraw" + name)
                        section("CommandListDraw" + name)
                    ib = bytearray()
                    for obj, condition in assigned[name]:
                        records, indices = object_geometry(obj, graph, uv_count)
                        start = len(ib) // 4
                        require(count + len(records) <= 1024 * 1024, f"Component “{prefix}” exceeds 1,048,576 exported vertices.")
                        require((start + len(indices)) * 4 <= 16 * 1024 * 1024, f"The index buffer for group “{name}” exceeds 16 MiB.")
                        for idx in indices:
                            ib.extend(struct.pack("<I", count + idx))
                        for record in records:
                            for stream, field in zip(streams, record):
                                stream.extend(field)
                        count += len(records)
                        if condition:
                            ini.append("if " + visibility_expression(condition))
                        ini.append(f"drawindexed = {len(indices)}, {start}, 0")
                        if condition:
                            ini.append("endif")
                    archive.writestr(name + ".ib", ib)
                    section("Resource" + name, "type = Buffer", "format = DXGI_FORMAT_R32_UINT", "filename = " + name + ".ib")
                for suffix, hash_key, register, stride, stream in zip(("Position", "Blend", "Texcoord"),
                        ("position_vb", "blend_vb", "texcoord_vb"), ("vb0", "vb1", "vb1"), (40, 32, 4 + 8 * uv_count), streams):
                    resource = "Resource" + prefix + suffix
                    bindings = [register + " = " + resource]
                    if suffix == "Blend":
                        bindings.extend(["handling = skip", f"draw = {count}, 0"])
                    section("TextureOverride" + prefix + suffix, "hash = " + component[hash_key], *bindings)
                    filename = prefix + suffix + ".buf"
                    section(resource, "type = Buffer", f"stride = {stride}", "filename = " + filename)
                    archive.writestr(filename, stream)
            for key in sorted(variant_maps.keys() - bound_maps):
                texture_hash = texture_hashes[key]
                require(isinstance(texture_hash, str) and re.fullmatch("[0-9a-fA-F]{8}", texture_hash) and
                        sum(isinstance(h, str) and h.lower() == texture_hash.lower() for h in texture_hashes.values()) == 1,
                        f"The separate texture “{key}” needs a unique hash in hash.json.")
                section("TextureOverrideMap" + key, "hash = " + texture_hash)
                for condition, file in variant_maps[key].bindings():
                    ini.extend(["if " + condition, "this = " + image_resource(file), "endif"])
            for key, file in textures.items():
                if key not in variant_maps:
                    archive.write(file, file.name)
            for file, (resource, relative) in image_resources.items():
                section(resource, "filename = " + relative)
                archive.write(file, relative)
            if reserved:
                ini = [line if line.startswith(";") else re.sub(r"\$detail(\d+)\b", lambda m: f"$detail{slots[int(m[1])]}", line)
                       for line in ini]
            archive.writestr("outfit.ini", "\n".join(ini) + "\n")
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


def costume_collection(settings, candidate):
    root = settings.id_data.collection
    if candidate == root:
        return True
    if settings.show_all_collections or candidate == settings.collection:
        return candidate in root.children_recursive
    return candidate != settings.preview_references and candidate.name in root.children


class WardrobeSettings(bpy.types.PropertyGroup):
    collection: PointerProperty(name="Outfit Collection", type=bpy.types.Collection, poll=costume_collection,
        description="Select the collection containing the outfit’s switches and shared models")
    show_all_collections: BoolProperty(name="Show All Scene Collections", default=False,
        description="Enable this if your outfit collection is nested inside another collection")
    reference: StringProperty(name="Character File (hash.json)", subtype='FILE_PATH',
        description="Choose hash.json from the extracted character folder to export a ZIP. Keep the original *-vb0*.txt files beside it")
    textures: StringProperty(name="Replacement Textures", subtype='DIR_PATH', description="Optional folder containing your custom DDS or PNG files")
    opacity_masks: StringProperty(name="Opacity Masks", subtype='DIR_PATH',
        description="Folder of DDS masks named after mesh groups, such as HuTaoBody.dds. The red channel controls transparency. Black keeps the fabric opaque")
    show_preview_settings: BoolProperty(name="Preview Settings", default=False)
    show_visibility: BoolProperty(name="Switch Visibility", default=False)
    preview_references: PointerProperty(name="Preview Textures on an External Model", type=bpy.types.Collection,
        description=("Outfit models already display the selected textures. Leave this empty if all the parts you want to preview are in the outfit. "
                     "To preview makeup on a separate copy of the face, select the collection containing the copy "
                     "and click Refresh Preview. This setting only affects Blender."))
    show_folders: BoolProperty(name="Option Texture and Mask Folders", default=False)


def preview_image(path, space, images, alpha_mode='STRAIGHT', source=None):
    key = (path, space, alpha_mode)
    if key not in images:
        image = source.copy() if source else bpy.data.images.load(str(path))
        image.colorspace_settings.name = space
        image.alpha_mode = alpha_mode
        image.filepath = (bpy.path.relpath(str(path)) if bpy.data.filepath and
                          path.is_relative_to(Path(bpy.data.filepath).parent) else str(path))
        if path.is_relative_to(Path(bpy.app.tempdir) / "wardrobe-atlases"):
            image.pack()
        images[key] = image
    return images[key]


def preview_textures(objects, paths, images):
    slots = {}
    for obj in objects:
        for slot in obj.material_slots:
            if slot.material and slot.material.node_tree:
                slots.setdefault(slot.material, []).append(slot)
    outside = {slot.material for obj in bpy.data.objects if obj not in objects for slot in obj.material_slots}
    changed = {}
    for mat in slots:
        swaps = {}
        for node in mat.node_tree.nodes:
            if node.type != 'TEX_IMAGE':
                continue
            source = node.image
            keys = [node.label.casefold(), node.name.casefold()]
            current_path = None
            if source and source.source == 'FILE' and source.filepath:
                current_path = Path(bpy.path.abspath(source.filepath, library=source.library)).resolve()
                keys.append(current_path.stem.casefold())
            key = next((s for s in keys if s in paths), None)
            # Game diffuse atlases can put unrelated data (often zero) in A.
            # Workbench reads that channel even with only Color wired to the shader.
            packed_color = (any(s.endswith('diffuse') for s in keys) and not node.outputs['Alpha'].is_linked
                            and any(link.to_node.type == 'BSDF_PRINCIPLED' and link.to_socket.name == 'Base Color'
                                    for link in node.outputs['Color'].links))
            if key is None and not (packed_color and current_path and source.alpha_mode != 'NONE'):
                continue
            path = paths[key].resolve() if key is not None else current_path
            space = source.colorspace_settings.name if source else 'sRGB'
            alpha_mode = 'NONE' if packed_color else source.alpha_mode if source else 'STRAIGHT'
            image = preview_image(path, space, images, alpha_mode, source if path == current_path else None)
            if source != image:
                swaps[node.name] = image
        if swaps:
            changed[mat] = swaps
    for mat, swaps in changed.items():
        target = mat
        if mat in outside or mat.library:
            target = mat.copy()
            for slot in slots[mat]:
                slot.link = 'OBJECT'
                slot.material = target
        for name, image in swaps.items():
            target.node_tree.nodes[name].image = image


def preview_masks(parts, masks, images):
    # One material may be shared with another group, another costume, or an
    # unexported body reference. Only change slots belonging to this mask group.
    slots = {}
    users = {}
    for obj in bpy.data.objects:
        group = next((g for g in masks if obj in parts and
                      re.match(re.escape(g) + r"(?:$|[^\w]|_)", obj.name.casefold())), None)
        for slot in obj.material_slots:
            mat = slot.material
            if mat and mat.node_tree:
                users.setdefault(mat, set()).add(group)
                if group:
                    slots.setdefault((mat, group), []).append(slot)
    for (mat, group), affected in slots.items():
        path = masks[group]
        nodes = mat.node_tree.nodes
        mask_names = [n.name for n in nodes if n.type == 'TEX_IMAGE' and
                      (n.get("wardrobe_mask_group") == group or n.label.casefold() == group or
                       n.image and Path(n.image.filepath).stem.casefold() == group)]
        shaders = [n.name for n in nodes if n.type == 'BSDF_PRINCIPLED']
        if not mask_names and (not path or not shaders):
            continue
        if len(users[mat]) > 1 or mat.library:
            mat = mat.copy()
            for slot in affected:
                slot.link = 'OBJECT'
                slot.material = mat
        tree = mat.node_tree
        if not mask_names:
            active = tree.nodes.active
            image_node = tree.nodes.new('ShaderNodeTexImage')
            image_node.label = group
            uv = tree.nodes.new('ShaderNodeUVMap')
            uv.uv_map = 'TEXCOORD.xy'
            channels = tree.nodes.new('ShaderNodeSeparateColor')
            opacity = tree.nodes.new('ShaderNodeMath')
            opacity.operation = 'SUBTRACT'
            opacity.inputs[0].default_value = 1.0
            shader = tree.nodes[shaders[0]]
            x, y = shader.location
            for node, dx in [(uv, -1000), (image_node, -800), (channels, -500), (opacity, -320)]:
                node.location = (x + dx, y - 420)
            tree.links.new(uv.outputs[0], image_node.inputs[0])
            tree.links.new(image_node.outputs['Color'], channels.inputs[0])
            tree.links.new(channels.outputs[0], opacity.inputs[1])
            for name in shaders:
                alpha = tree.nodes[name].inputs['Alpha']
                result = opacity.outputs[0]
                if alpha.is_linked or alpha.default_value != 1.0:
                    scale = tree.nodes.new('ShaderNodeMath')
                    scale.operation = 'MULTIPLY'
                    scale.location = (tree.nodes[name].location.x - 160, tree.nodes[name].location.y - 360)
                    if alpha.is_linked:
                        tree.links.new(alpha.links[0].from_socket, scale.inputs[0])
                    else:
                        scale.inputs[0].default_value = alpha.default_value
                    tree.links.new(result, scale.inputs[1])
                    result = scale.outputs[0]
                tree.links.new(result, alpha)
            mask_names = [image_node.name]
            tree.nodes.active = active
            if not hasattr(mat, "surface_render_method") and mat.blend_method == 'OPAQUE':
                mat.blend_method = 'HASHED'
        if path:
            image = preview_image(path.resolve(), 'Non-Color', images)
        else:
            image = next((i for i in bpy.data.images if i.get("wardrobe_opaque_mask")), None)
            if image is None:
                image = bpy.data.images.new("Wardrobe · Opaque Fabric", 1, 1, alpha=False)
                image.generated_color = (0, 0, 0, 1)
                image["wardrobe_opaque_mask"] = True
        for name in mask_names:
            tree.nodes[name]["wardrobe_mask_group"] = group
            tree.nodes[name].image = image


class WardrobePreview(bpy.types.Operator):
    bl_idname = "wardrobe.preview"
    bl_label = "Refresh Preview"
    bl_description = "Apply the current selections to models and textures, including after manual scene edits"
    bl_options = {'UNDO'}
    axis_name: StringProperty(options={'SKIP_SAVE'})
    option_name: StringProperty(options={'SKIP_SAVE'})

    def execute(self, context):
        try:
            require(context.mode == 'OBJECT', "Switch to Object Mode to preview the outfit.")
            settings = context.scene.wardrobe_export
            root = settings.collection
            require(root and (root == context.scene.collection or root in list(context.scene.collection.children_recursive)),
                    "Choose an outfit collection from the current scene.")
            _, parts = scene_parts(root)
            axis = option = None
            if self.axis_name or self.option_name:
                axis = root.children.get(self.axis_name)
                option = axis.children.get(self.option_name) if axis else None
                require(option is not None, "The selected option no longer belongs to this switch.")
            chosen = []
            for control in root.children:
                selected = option if control == axis else control.wardrobe_preview_option
                chosen.append(option_index(control, selected))
            gates_ui = selector_gates(root)
            chosen = [v if selector_visible(i, chosen, gates_ui) else option_index(a, a.wardrobe_default_option)
                      for i, (a, v) in enumerate(zip(root.children, chosen))]
            options = [opt for control in root.children for opt in control.children]
            images = {(Path(bpy.path.abspath(i.filepath, library=i.library)).resolve(), i.colorspace_settings.name, i.alpha_mode): i
                      for i in bpy.data.images if i.source == 'FILE' and i.filepath}
            maps = {}
            if any(opt.wardrobe_textures or opt.wardrobe_texture_layers for opt in options):
                maps = atlas_variants(root, texture_folder(settings.textures))
            objects = set(parts)
            refs = settings.preview_references
            if refs and refs in list(context.scene.collection.children_recursive):
                objects.update(obj for obj in refs.all_objects if obj.type == 'MESH')
            preview_textures(objects, {key: atlas.file(chosen) for key, atlas in maps.items()}, images)
            if settings.opacity_masks or any(opt.wardrobe_opacity_masks for opt in options):
                masks = mask_folder(settings.opacity_masks)
                variant_masks = variant_texture_maps(root, masks, masks=True)
                gates = mask_gates(root)
                for key, (i, files) in variant_masks.items():
                    gate = gates.get(i)
                    masks[key] = files[chosen[i]] if not gate or chosen[gate[0]] == gate[1] else masks.get(key)
                preview_masks(parts, masks, images)
            for obj, conditions in parts.items():
                if obj.name in context.view_layer.objects:
                    obj.hide_set(any(chosen[i] not in values for i, values in conditions.items()), view_layer=context.view_layer)
            if axis:
                axis.wardrobe_preview_option = option
        except (OSError, RuntimeError, ValueError) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        return {'FINISHED'}


class WardrobePreviewMenu(bpy.types.Menu):
    bl_idname = "WARDROBE_MT_preview_options"
    bl_label = "Options"

    def draw(self, context):
        axis = getattr(context, "wardrobe_axis", None)
        if axis:
            initial = option_index(axis, axis.wardrobe_default_option)
            for i, opt in enumerate(axis.children):
                action = self.layout.operator(WardrobePreview.bl_idname, text=author_label(opt), translate=False,
                                              icon='SOLO_ON' if i == initial else 'NONE')
                action.axis_name, action.option_name = axis.name, opt.name


class WardrobeSetDefault(bpy.types.Operator):
    bl_idname = "wardrobe.set_default"
    bl_label = "Set Current Look as Default"
    bl_description = "Use these options when the exported ZIP is first opened in Wardrobe"
    bl_options = {'UNDO'}

    def execute(self, context):
        root = context.scene.wardrobe_export.collection
        try:
            require(root and all(a.children for a in root.children), "Check the option collections.")
            gates = selector_gates(root)
            choices = [option_index(a, a.wardrobe_preview_option) for a in root.children]
            for i, axis in enumerate(root.children):
                if selector_visible(i, choices, gates):
                    axis.wardrobe_default_option = axis.children[choices[i]]
        except ValueError as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, "Default look set. Save the scene to keep it.")
        return {'FINISHED'}


class WardrobeExport(bpy.types.Operator, ExportHelper):
    bl_idname = "export_scene.genshin_wardrobe"
    bl_label = "Export Outfit ZIP"
    filename_ext = ".zip"
    filter_glob: StringProperty(default="*.zip", options={'HIDDEN'})

    def execute(self, context):
        try:
            require(context.mode == 'OBJECT', "Switch to Object Mode to export the outfit.")
            write_package(context, self.filepath)
        except (OSError, ValueError, RuntimeError, KeyError, TypeError, IndexError, struct.error) as error:
            self.report({'ERROR'}, str(error))
            return {'CANCELLED'}
        self.report({'INFO'}, "The outfit is ready to import into Wardrobe.")
        return {'FINISHED'}


class WardrobeAxisEntry(bpy.types.PropertyGroup):
    axis: PointerProperty(type=bpy.types.Collection)


class WardrobeMoveAxis(bpy.types.Operator):
    bl_idname = "wardrobe.move_axis"
    bl_label = "Move Switch"
    bl_description = "Change the order of switches in the preview and exported outfit"
    bl_options = {'UNDO'}
    axis_name: StringProperty(options={'SKIP_SAVE'})
    step: IntProperty(min=-1, max=1, options={'SKIP_SAVE'})

    def execute(self, context):
        root = context.scene.wardrobe_export.collection
        axis = root.children.get(self.axis_name) if root else None
        if axis is None or not self.step:
            return {'CANCELLED'}
        axes = ordered_axes(root)
        old = axes.index(axis)
        new = old + self.step
        if not 0 <= new < len(axes):
            return {'CANCELLED'}
        axes[old], axes[new] = axes[new], axes[old]
        set_axis_order(root, axes)
        return {'FINISHED'}


class WardrobePanel(bpy.types.Panel):
    bl_label = "Outfit Export"
    bl_idname = "VIEW3D_PT_genshin_wardrobe"
    bl_space_type = 'VIEW_3D'
    bl_region_type = 'UI'
    bl_category = "Wardrobe"

    def draw(self, context):
        settings = context.scene.wardrobe_export
        self.layout.prop(settings, "collection")
        self.layout.prop(settings, "show_all_collections")
        self.layout.prop(settings, "reference")
        if not settings.reference:
            source = self.layout.operator("wm.url_open", text="Character Source Files on GitHub", icon='URL')
            source.url = "https://github.com/SilentNightSound/GI-Model-Importer-Assets/tree/main/PlayerCharacterData"
        for prop in ("textures", "opacity_masks"):
            self.layout.prop(settings, prop)
        if settings.collection and settings.collection.children:
            active = context.collection
            axes = ordered_axes(settings.collection)
            scale = context.preferences.system.ui_scale or 1
            width = max(20, int(context.region.width / (7 * scale)) - 5)
            if active and (active in list(axes) or any(active in list(axis.children) for axis in axes)):
                self.layout.prop(active, "wardrobe_label", text="Wardrobe Display Name")
            obj = context.active_object
            if obj and obj.type == 'MESH':
                rule = self.layout.box()
                choices = part_choices(axes, obj)
                rule.label(text="Selected Model Part", icon='MESH_DATA')
                for line in textwrap.wrap(obj.name, width):
                    rule.label(text=line, translate=False)
                for line in textwrap.wrap("Visible when: " + part_rule(settings.collection, obj, choices), width):
                    rule.label(text=line, translate=False)
                for title, matches in other_models(settings.collection, obj, axes, choices):
                    rule.separator()
                    for line in textwrap.wrap(title, width):
                        rule.label(text=line, translate=False)
                    for names, options in matches.items():
                        for line in textwrap.wrap(" or ".join(options), width):
                            rule.label(text=line, translate=False)
                        for name in names:
                            for line in textwrap.wrap("• " + name, width):
                                rule.label(text=line, translate=False)
                rule.prop(obj, "wardrobe_combine")
            preview = self.layout.box()
            preview.label(text="Outfit Preview in Blender")
            choices = [option_index(a, a.wardrobe_preview_option) for a in settings.collection.children]
            try:
                gates = selector_gates(settings.collection)
            except ValueError as error:
                preview.label(text=str(error), icon='ERROR')
                gates = {}
            for index, axis in enumerate(axes):
                if not selector_visible(settings.collection.children.find(axis.name), choices, gates):
                    continue
                option = axis.wardrobe_preview_option
                if axis.children and (not option or option.name not in axis.children):
                    option = axis.children[0]
                row = preview.row(align=True)
                row.context_pointer_set("wardrobe_axis", axis)
                row.label(text=author_label(axis), translate=False)
                if option and axis.children:
                    row.menu(WardrobePreviewMenu.bl_idname, text=author_label(option), translate=False)
                for step, icon in ((-1, 'TRIA_UP'), (1, 'TRIA_DOWN')):
                    button = row.row(align=True)
                    button.enabled = 0 <= index + step < len(axes)
                    move = button.operator(WardrobeMoveAxis.bl_idname, text="", icon=icon)
                    move.axis_name, move.step = axis.name, step
            preview.operator(WardrobeSetDefault.bl_idname, icon='BOOKMARKS')
            self.layout.prop(settings, "show_preview_settings", emboss=False,
                             icon='TRIA_DOWN' if settings.show_preview_settings else 'TRIA_RIGHT')
            if settings.show_preview_settings:
                box = self.layout.box()
                field = settings.bl_rna.properties["preview_references"]
                for line in textwrap.wrap(field.name, width):
                    box.label(text=line)
                box.prop(settings, "preview_references", text="")
                for line in textwrap.wrap(field.description, width):
                    box.label(text=line)
                box.operator(WardrobePreview.bl_idname, icon='FILE_REFRESH')
            self.layout.prop(settings, "show_visibility", emboss=False,
                             icon='TRIA_DOWN' if settings.show_visibility else 'TRIA_RIGHT')
            if settings.show_visibility:
                box = self.layout.box()
                box.label(text="Leave empty to always show the switch.")
                for axis in axes:
                    box.label(text=author_label(axis), translate=False)
                    box.prop(axis, "wardrobe_show_when", text="Only with")
            self.layout.prop(settings, "show_folders")
            if settings.show_folders:
                for axis in axes:
                    box = self.layout.box()
                    box.label(text=author_label(axis), translate=False)
                    if any(o.wardrobe_opacity_masks for o in axis.children):
                        box.prop(axis, "wardrobe_mask_when")
                    for option in axis.children:
                        box.label(text=author_label(option), translate=False)
                        box.prop(option, "wardrobe_textures", text="Textures")
                        box.prop(option, "wardrobe_texture_layers", text="PNG Layers")
                        box.prop(option, "wardrobe_opacity_masks", text="Opacity Masks")
        self.layout.operator(WardrobeExport.bl_idname, icon='EXPORT')


classes = (WardrobeAxisEntry, WardrobeSettings, WardrobeExport, WardrobePreview, WardrobePreviewMenu,
           WardrobeMoveAxis, WardrobeSetDefault, WardrobePanel)


def other_option(axis, option):
    root = bpy.context.scene.wardrobe_export.collection
    return bool(root and any(a != axis and option.name in a.children for a in root.children))


def register():
    for cls in classes:
        bpy.utils.register_class(cls)
    bpy.types.Scene.wardrobe_export = PointerProperty(type=WardrobeSettings)
    bpy.types.Collection.wardrobe_axis_order = CollectionProperty(type=WardrobeAxisEntry)
    bpy.types.Object.wardrobe_combine = BoolProperty(name="Combine Collection Conditions",
        description="Show this mesh when the selected option matches one of its linked options in each switch it belongs to")
    bpy.types.Collection.wardrobe_label = StringProperty(name="Wardrobe Display Name",
        description="Name of the switch or option shown in the preview. Leave empty to use the collection name")
    bpy.types.Collection.wardrobe_preview_option = PointerProperty(type=bpy.types.Collection,
        name="Blender Preview Selection")
    bpy.types.Collection.wardrobe_default_option = PointerProperty(type=bpy.types.Collection, name="Default Option")
    bpy.types.Collection.wardrobe_key_slot = IntProperty(default=-1, min=-1, max=47, options={'HIDDEN'})
    bpy.types.Collection.wardrobe_show_when = PointerProperty(type=bpy.types.Collection, name="Show Only With",
        poll=other_option, description="Select the option in another switch that makes this field visible in Blender and Wardrobe")
    bpy.types.Collection.wardrobe_texture_layers = StringProperty(subtype='DIR_PATH', name="PNG Layers",
        description="Transparent PNGs with the same dimensions and name as the texture atlas. Their colors are applied to the selected base while preserving its alpha channel")
    bpy.types.Collection.wardrobe_textures = StringProperty(subtype='DIR_PATH', name="Option Textures",
        description="Optional folder containing this option’s images")
    bpy.types.Collection.wardrobe_opacity_masks = StringProperty(subtype='DIR_PATH', name="Option Opacity Masks",
        description="DDS files named after mesh groups, such as HuTaoBody.dds. A group without its own mask uses the shared mask or stays opaque")
    bpy.types.Collection.wardrobe_mask_when = PointerProperty(type=bpy.types.Collection, name="Apply Masks Only With",
        description="Optional. Select an option collection in another switch, such as Shirt under Top. Other options use the shared mask")


def unregister():
    del bpy.types.Collection.wardrobe_key_slot
    del bpy.types.Collection.wardrobe_texture_layers
    del bpy.types.Collection.wardrobe_show_when
    del bpy.types.Collection.wardrobe_default_option
    del bpy.types.Collection.wardrobe_axis_order
    del bpy.types.Collection.wardrobe_mask_when
    del bpy.types.Collection.wardrobe_opacity_masks
    del bpy.types.Collection.wardrobe_textures
    del bpy.types.Collection.wardrobe_label
    del bpy.types.Collection.wardrobe_preview_option
    del bpy.types.Object.wardrobe_combine
    del bpy.types.Scene.wardrobe_export
    for cls in reversed(classes):
        bpy.utils.unregister_class(cls)
