"""Moonlit forest, neon owl, and phase-locking spirals for the USB splash."""

from collections.abc import Sequence
from math import cos, sin, tau
from random import Random

from PIL import Image, ImageChops, ImageDraw, ImageFilter

from vcpi.presentation.logo import logo_colour

EYE_BOX = (160, 96, 320, 176)  # Packet-aligned strip containing both eyes.
LAST_FRAME = 13
_SCALE = 2
_EYES = ((201, 140), (279, 134))
_YELLOW, _GREEN, _PURPLE = (f"#{bytes(logo_colour(i, i, 3, 3)).hex()}" for i in range(3))
_INK = "#10102b"
_Point = tuple[float, float]


def _scaled(*coords: float) -> tuple[int, ...]:
    return tuple(round(coord * _SCALE) for coord in coords)


def _contour(points: Sequence[_Point], *, closed: bool = True) -> list[_Point]:
    """Interpolate a smooth stroke through the artist's guide points."""
    path: list[_Point] = []
    n = len(points)
    for i in range(n if closed else n - 1):
        a = points[i - 1] if closed or i else points[0]
        b, c = points[i], points[(i + 1) % n]
        d = points[(i + 2) % n] if closed or i + 2 < n else points[-1]
        for step in range(8):
            t = step / 8
            x, y = (0.5 * (2 * q + (r - p) * t + (2 * p - 5 * q + 4 * r - s) * t**2
                           + (3 * (q - r) + s - p) * t**3)
                    for p, q, r, s in zip(a, b, c, d))
            path.append((x, y))
    path.append(points[0] if closed else points[-1])
    return path


class _Canvas:
    def __init__(self, image: Image.Image):
        self.draw: ImageDraw.ImageDraw = ImageDraw.Draw(image)

    def oval(self, x: float, y: float, rx: float, ry: float, colour: str) -> None:
        self.draw.ellipse(_scaled(x - rx, y - ry, x + rx, y + ry), fill=colour)

    def line(self, points: Sequence[_Point], colour: str, width: float = 1) -> None:
        self.draw.line([_scaled(x, y) for x, y in points], fill=colour,
                       width=round(width * _SCALE), joint="curve")

    def shape(self, points: Sequence[_Point], colour: str, edge: str | None = None,
              width: float = 2) -> None:
        path = _contour(points)
        self.draw.polygon([_scaled(x, y) for x, y in path], fill=colour)
        if edge is not None:
            self.line((*path, path[0]), edge, width)

    def leaf(self, x: float, y: float, dx: float, dy: float, colour: str) -> None:
        mx, my = x + dx * 0.53, y + dy * 0.53
        self.shape(((x, y), (mx - dy * 0.20, my + dx * 0.20), (x + dx, y + dy),
                    (mx + dy * 0.20, my - dx * 0.20)), colour)
        self.line(((x, y), (mx, my), (x + dx * 0.86, y + dy * 0.86)), "#1c5269", 0.5)


def _forest(image: Image.Image, rng: Random) -> Image.Image:
    canvas = _Canvas(image)
    for x, y, lean in ((25, -10, 52), (85, -8, 24), (132, -3, 10), (312, -10, -15),
                       (387, -12, -32), (462, -9, -53)):
        canvas.shape(((x - 12, 340), (x + 4, 195), (x - 4, 86), (x + lean, y),
                      (x + lean + 14, y), (x + 14, 108), (x + 23, 223), (x + 26, 340)), "#111e3c")
        canvas.line(((x + 7, 167), (x + lean * 0.78, 123), (x + lean * 1.65, 106)), "#111e3c", 5)

    glow = Image.new("RGB", image.size)
    light = _Canvas(glow)
    light.oval(226, 160, 104, 88, "#102e1d")
    light.oval(375, 66, 27, 24, "#4c4125")
    lights = [(rng.randrange(12, 469), rng.randrange(18, 296), rng.uniform(0.7, 2.3),
               rng.choice(("#8ee884", "#eec379", "#a96dea", "#d0a6fb"))) for _ in range(75)]
    for x, y, r, colour in lights:
        light.oval(x, y, r * 2.7, r * 2.7, colour)
    image = ImageChops.screen(image, glow.filter(ImageFilter.GaussianBlur(10)))
    canvas = _Canvas(image)
    for x, y, r, colour in lights:
        canvas.oval(x, y, r, r, colour)
        if r > 1.9:
            canvas.line(((x - 4, y), (x + 4, y)), colour)
            canvas.line(((x, y - 4), (x, y + 4)), colour)

    # The crescent is a cutout so the forest still shows through its dark side.
    moon = Image.new("L", image.size)
    stamp = ImageDraw.Draw(moon)
    stamp.ellipse(_scaled(353, 47, 398, 92), fill=255)
    stamp.ellipse(_scaled(368, 39, 405, 80), fill=0)
    image.paste("#fff0ab", mask=moon)

    # Framing vines and leaves continue to both edges of the wide panel.
    for side in (-1, 1):
        edge = 0 if side == 1 else 480
        for y, length in ((18, 130), (63, 81), (161, 67), (233, 108), (303, 85)):
            canvas.line(((edge, y), (edge + side * length * 0.58, y + 9),
                         (edge + side * length, y + 27)), "#165364", 3)
            for i in range(1, 6):
                x = edge + side * length * i / 6
                stem = y + 26 * (i / 6) ** 1.5
                for dy in (-1, 1):
                    canvas.leaf(x, stem, side * rng.uniform(8, 27), dy * rng.uniform(10, 25),
                                rng.choice(("#257647", "#329152", "#3c6b59", "#674491", "#56b975")))
    return image


def _perch(canvas: _Canvas, rng: Random) -> None:
    branch = ((-14, 290), (101, 273), (191, 244), (280, 241), (375, 265), (494, 266),
              (494, 285), (366, 283), (276, 258), (195, 264), (103, 289), (-15, 308))
    canvas.shape(branch, "#294461", "#111932", 4)
    canvas.line(((-8, 292), (101, 274), (193, 247), (277, 244), (375, 269), (491, 269)), "#68a465", 2)
    for x in range(9, 480, 12):
        y = 287 - 38 * max(0, 1 - abs(x - 232) / 179) - 0.045 * x
        canvas.oval(x, y + rng.uniform(1, 7), rng.uniform(2, 6), 1.5, "#447752")
    for x in (100, 368, 430):
        side = -1 if x == 100 else 1
        y = 274
        canvas.line(((x, y), (x + side * 13, y - 22), (x + side * 22, y - 38)), "#4b8e4b", 2)
        canvas.leaf(x + side * 12, y - 21, -side * 19, -17, "#4caa5d")
        canvas.leaf(x + side * 15, y - 26, side * 24, -10, "#86c467")


def _neon_owl(image: Image.Image) -> Image.Image:
    canvas = _Canvas(image)
    body = ((169, 112), (161, 145), (158, 158), (151, 165), (160, 165),
            (155, 177), (165, 175), (163, 187), (174, 193), (193, 214), (226, 236),
            (259, 235), (289, 214), (303, 195), (315, 188), (314, 179), (324, 181),
            (319, 169), (327, 169), (320, 157), (319, 147), (307, 105))
    crown = ((168, 111), (162, 88), (177, 95), (194, 94), (220, 82), (249, 82),
             (278, 88), (299, 82), (310, 71), (311, 94), (305, 106))
    canvas.shape((*body, *reversed(crown[1:-1])), _INK)
    for x, y in _EYES:
        canvas.oval(x, y, 34, 34, "#090d23")

    mint, lilac, honey = "#d1ffbe", "#e7d0ff", "#fff4c2"
    strokes: list[tuple[list[_Point], str, str, float]] = []

    def tube(points: Sequence[_Point], colour: str, core: str, width: float = 4) -> None:
        strokes.append((_contour(points, closed=False), colour, core, width))

    tube(body, _GREEN, mint, 4.8)
    tube(crown, _PURPLE, lilac, 4.8)
    # Each brow is a little fan of feathers, with the right one still raised.
    brows = (
        ((171, 125), (174, 117), (164, 111), (179, 109), (173, 101),
         (190, 104), (190, 98), (207, 103), (227, 117), (216, 115), (195, 110), (181, 115)),
        ((250, 116), (260, 100), (274, 92), (284, 92), (293, 88),
         (291, 96), (306, 93), (301, 101), (313, 103), (302, 110), (291, 102), (275, 101)),
    )
    for brow in brows:
        canvas.shape(brow, "#422167")
        tube((*brow, brow[0]), _PURPLE, lilac, 2.8)
    for x, y in _EYES:
        angles = ((-0.09 + i / 100) * tau for i in range(73))
        arc = [(x + 31 * cos(a), y + 31 * sin(a)) for a in angles]
        strokes.append((arc, _PURPLE, lilac, 3.2))
    tube(((234, 151), (240, 145), (248, 149), (245, 158), (240, 163), (234, 151)), _YELLOW, honey, 3.5)

    tube(((175, 177), (178, 191), (187, 200), (185, 194), (195, 204), (204, 211),
          (201, 202), (198, 187)), _GREEN, mint, 2.8)
    tube(((303, 176), (300, 190), (291, 201), (293, 193), (282, 204), (274, 208),
          (278, 197), (282, 181)), _GREEN, mint, 2.8)
    for x, y in ((221, 193), (240, 197), (258, 192), (230, 211), (249, 210)):
        tube(((x - 6, y - 2), (x - 2, y + 3), (x + 2, y + 3), (x + 6, y - 2)),
             _PURPLE, lilac, 2.4)
    for x, y in ((218, 234), (262, 233)):
        # Broad, short feet: three toes spread across the branch.
        tube(((x - 3, y), (x - 9, y + 5), (x - 12, y + 10), (x - 10, y + 13)), _YELLOW, honey, 4)
        tube(((x, y + 1), (x - 1, y + 7), (x, y + 14)), _YELLOW, honey, 4)
        tube(((x + 3, y), (x + 9, y + 5), (x + 12, y + 10), (x + 10, y + 13)), _YELLOW, honey, 4)

    tubes = Image.new("RGBA", image.size)
    neon = _Canvas(tubes)
    for path, colour, _, width in strokes:
        neon.line(path, colour, width)
        for x, y in (path[0], path[-1]):
            neon.oval(x, y, width / 2, width / 2, colour)
    glow = tubes.convert("RGB").filter(ImageFilter.GaussianBlur(6))
    image = ImageChops.screen(image, glow)
    for path, _, core, width in strokes:
        neon.line(path, core, width * 0.42)
    image.paste(tubes, mask=tubes)
    return image


def owl_face(size: tuple[int, int]) -> Image.Image:
    rng = Random(23)
    image = _forest(Image.new("RGB", (size[0] * _SCALE, size[1] * _SCALE), "#090f28"), rng)
    _perch(_Canvas(image), rng)
    return _neon_owl(image).resize(size, Image.Resampling.LANCZOS)


def owl_eyes(eyes: Image.Image, frame: int) -> Image.Image:
    overlay = Image.new("RGBA", (eyes.width * _SCALE, eyes.height * _SCALE))
    canvas = _Canvas(overlay)
    # Different speeds widen the phase gap until both spirals use the same phase.
    phase = frame * 0.31
    phases = (phase, phase if frame >= 9 else 0.65 + frame * 0.54)
    left, top = EYE_BOX[:2]
    for (cx, cy), angle in zip(_EYES, phases):
        x, y = cx - left, cy - top
        spiral: list[_Point] = []
        for step in range(145):
            radius = step / 6
            a = angle + step * (tau * 2.7 / 144)
            spiral.append((x + radius * cos(a), y + radius * sin(a)))
        canvas.line(spiral, _YELLOW, 3.2)
    overlay = overlay.resize(eyes.size, Image.Resampling.LANCZOS)
    tile = eyes.copy()
    tile.paste(overlay, mask=overlay)
    return tile
