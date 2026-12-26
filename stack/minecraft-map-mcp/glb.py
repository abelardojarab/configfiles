"""Writes a design as a GLB file, with the game's textures, to look at.

https://registry.khronos.org/glTF/specs/2.0/glTF-2.0.html describes it. One
block is one unit; x points east, y up and z south, as in the game.
"""

import io
import json

import numpy
import PIL.Image  # pylint: disable=import-error

import assets

_WIDTH = 1024  # Of the picture that holds all textures.
_FLOAT, _UINT = 5126, 5125
_NEAREST, _CLAMP = 9728, 33071
_EDGE = 4  # Pixels repeated around each texture, or the next one shows.


def _shows(cells, fills, quad, index, spots):
    """Return at which of spots, as [x, z, y], a quad shows.

    spots is where in cells the blocks numbered index are.
    """
    if quad.hides is None:
        return spots
    east, height, south = quad.hides
    beside = spots + (east, south, height)
    inside = ((beside >= 0) & (beside < cells.shape)).all(axis=1)
    others = numpy.zeros(len(spots), int)
    others[inside] = cells[tuple(beside[inside].T)]
    # Also between two of the same, like panes of glass or water.
    same = (others == index) & (fills[index] > 0)
    return spots[~(fills[others] == 2) & ~same]


def _atlas(images):
    """Return all images in one, and each one's left and top in it.

    images holds RGBA images of up to _WIDTH - 2 * _EDGE pixels a side.
    """
    images = {key: PIL.Image.fromarray(numpy.pad(
        numpy.array(image), ((_EDGE, _EDGE), (_EDGE, _EDGE), (0, 0)), "edge"))
              for key, image in images.items()}
    corners, left, top, row = {}, 0, 0, 0
    for key, image in sorted(images.items(), key=lambda item: (
            -item[1].height, str(item[0]))):
        if left + image.width > _WIDTH:
            left, top, row = 0, top + row, 0
        corners[key] = (left, top)
        left, row = left + image.width, max(row, image.height)
    atlas = PIL.Image.new("RGBA", (_WIDTH, top + row))
    for key, image in images.items():
        atlas.paste(image, corners[key])
    return atlas, {key: (left + _EDGE, top + _EDGE)
                   for key, (left, top) in corners.items()}


def _mode(image):
    """Return how to draw an image: glTF's alphaMode.

    BLEND is for one with half clear pixels, MASK for one with holes only.
    """
    histogram = image.getchannel("A").histogram()
    if sum(histogram[1:255]):
        return "BLEND"
    return "MASK" if histogram[0] else "OPAQUE"


def _meshes(design, blocks):
    """Return {alphaMode: (corners, normals, uvs)} and the atlas.

    Raises assets.AssetsError if there is nothing to see.
    """
    # 2 hides what is behind it; 1 only others of its own, like glass.
    fills = []
    used = set(design.cells.ravel().tolist())  # Not what a step replaced.
    models = [blocks.quads(*block) if index in used else []
              for index, block in enumerate(design.palette)]
    for block, quads in zip(design.palette, models):
        whole = len({quad.hides for quad in quads
                     if assets.is_whole(quad)}) == 6
        fills.append(0 if not whole else 2 if blocks.fills(*block) else 1)
    images = {quad.texture: blocks.texture(*quad.texture)
              for quads in models for quad in quads}
    if not images:
        raise assets.AssetsError("the design has only blocks that nobody "
                                 "sees, like barriers")
    atlas, places = _atlas(images)
    parts = {"OPAQUE": [], "MASK": [], "BLEND": []}
    fills = numpy.array(fills)
    for index, quads in enumerate(models):
        everywhere = numpy.argwhere(design.cells == index) if quads else ()
        for quad in quads:
            spots = _shows(design.cells, fills, quad, index, everywhere)
            image = images[quad.texture]
            uvs = (quad.uvs * image.size
                   + places[quad.texture]) / atlas.size
            normal = numpy.cross(quad.corners[1] - quad.corners[0],
                                 quad.corners[2] - quad.corners[1])
            length = numpy.linalg.norm(normal)
            if not length:
                continue  # A side of a flat element, seen edge on.
            parts[_mode(image)].append((
                (spots[:, None, [0, 2, 1]] + quad.corners).reshape(-1, 3),
                numpy.tile(normal / length, (4 * len(spots), 1)),
                numpy.tile(uvs, (len(spots), 1))))
    return {mode: [numpy.concatenate(arrays).astype("<f4")
                    for arrays in zip(*group)]
            for mode, group in parts.items()
            if sum(len(part[0]) for part in group)}, atlas


def write(design, blocks, path):
    """Write a design to a GLB file; blocks is the assets.Assets it uses.

    Raises assets.AssetsError if there is nothing to see.
    """
    meshes, atlas = _meshes(design, blocks)
    picture = io.BytesIO()
    atlas.save(picture, "png")
    views, accessors, body = [], [], bytearray()

    def add(data):
        """Add bytes to the body; return the number of their view."""
        views.append({"buffer": 0, "byteOffset": len(body),
                      "byteLength": len(data)})
        body.extend(data + bytes(-len(data) % 4))
        return len(views) - 1

    def describe(array, kind, form):
        accessors.append({"bufferView": add(array.tobytes()),
                          "componentType": form, "count": len(array),
                          "type": kind})
        return len(accessors) - 1

    primitives, materials = [], []
    for mode, (corners, normals, uvs) in meshes.items():
        first = 4 * numpy.arange(len(corners) // 4, dtype="<u4")[:, None]
        order = (first + numpy.array([0, 1, 2, 0, 2, 3], "<u4")).ravel()
        attributes = {"POSITION": describe(corners, "VEC3", _FLOAT)}
        accessors[-1].update(min=corners.min(axis=0).tolist(),
                             max=corners.max(axis=0).tolist())
        attributes["NORMAL"] = describe(normals, "VEC3", _FLOAT)
        attributes["TEXCOORD_0"] = describe(uvs, "VEC2", _FLOAT)
        primitives.append({"attributes": attributes,
                           "indices": describe(order, "SCALAR", _UINT),
                           "material": len(materials)})
        materials.append({
            "pbrMetallicRoughness": {
                "baseColorTexture": {"index": 0},
                "metallicFactor": 0, "roughnessFactor": 1},
            "alphaMode": mode})
    scene = {
        "asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0}], "meshes": [{"primitives": primitives}],
        "materials": materials,
        "textures": [{"source": 0, "sampler": 0}],
        "samplers": [{"magFilter": _NEAREST, "minFilter": _NEAREST,
                      "wrapS": _CLAMP, "wrapT": _CLAMP}],
        "images": [{"bufferView": add(picture.getvalue()),
                    "mimeType": "image/png"}],
        "accessors": accessors, "bufferViews": views,
        "buffers": [{"byteLength": len(body)}]}
    text = json.dumps(scene).encode()
    text += b" " * (-len(text) % 4)
    with open(path, "wb") as file:
        file.write(b"glTF" + (2).to_bytes(4, "little")
                   + (28 + len(text) + len(body)).to_bytes(4, "little"))
        for kind, data in ((b"JSON", text), (b"BIN\0", body)):
            file.write(len(data).to_bytes(4, "little") + kind + data)
