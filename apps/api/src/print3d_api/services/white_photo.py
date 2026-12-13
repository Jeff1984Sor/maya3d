"""Foto principal com fundo branco puro, como a Amazon exige, a partir da foto da loja.

Só funciona com fundo liso e claro: cada cor é dividida pela cor do fundo, então o fundo vira
branco e a sombra suave continua. Foto com cenário não é adivinhada: devolve None.
"""

import colorsys
import io
from collections import Counter

from PIL import Image, ImageChops

SUFFIX = "-branco.jpg"  # a loja serve a foto X.webp também como X-branco.jpg
SIDE = 1200
FILL = 0.88  # a peça ocupa pelo menos 85% do quadro
FLAT = 14  # variação de tom aceita no fundo
OBJECT = 40  # diferença que já é peça, não sombra
PALE = 12
NEAR_WHITE = 246

RGB = tuple[int, int, int]


def _open(data: bytes) -> Image.Image:
    with Image.open(io.BytesIO(data)) as img:
        rgba = img.convert("RGBA")
    flat = Image.new("RGB", rgba.size, (255, 255, 255))
    flat.paste(rgba, mask=rgba.getchannel("A"))
    return flat


def _pixels(img: Image.Image) -> list[RGB]:
    raw = img.tobytes()
    return list(zip(raw[::3], raw[1::3], raw[2::3], strict=True))


def _background(img: Image.Image) -> RGB | None:
    """Cor do fundo quando a borda inteira é lisa e clara."""
    w, h = img.size
    m = 2
    edge: list[RGB] = []
    for box in (
        (0, m, w, m + 1),
        (0, h - m - 1, w, h - m),
        (m, 0, m + 1, h),
        (w - m - 1, 0, w - m, h),
    ):
        edge += _pixels(img.crop(box))
    r, g, b = (sorted(p[c] for p in edge)[len(edge) // 2] for c in range(3))
    ok = sum(max(abs(p[0] - r), abs(p[1] - g), abs(p[2] - b)) <= FLAT for p in edge)
    if min(r, g, b) < 215 or ok < 0.97 * len(edge):
        return None
    return r, g, b


def _whitened(img: Image.Image, bg: RGB) -> Image.Image:
    def curve(level: int) -> list[int]:
        values = [min(255, round(v * 255 / level)) for v in range(256)]
        return [255 if v >= NEAR_WHITE else v for v in values]

    return img.point([v for level in bg for v in curve(level)])


def _mask(img: Image.Image) -> Image.Image:
    """O que é peça: longe do branco em algum canal (sombra suave fica de fora)."""
    diff = ImageChops.difference(img, Image.new("RGB", img.size, (255, 255, 255)))
    r, g, b = diff.split()
    strongest = ImageChops.lighter(ImageChops.lighter(r, g), b)
    mask = strongest.point([255 if v > OBJECT else 0 for v in range(256)])
    if mask.getbbox():
        return mask
    return strongest.point([255 if v > PALE else 0 for v in range(256)])  # peça quase branca


def white_jpeg(data: bytes) -> bytes | None:
    """JPEG quadrado com a peça grande em fundo branco; None quando o fundo não é liso."""
    img = _open(data)
    bg = _background(img)
    if bg is None:
        return None
    white = _whitened(img, bg)
    box = _mask(white).getbbox()
    if box is None:
        return None
    side = round(max(box[2] - box[0], box[3] - box[1]) / FILL)
    cx, cy = (box[0] + box[2]) // 2, (box[1] + box[3]) // 2
    canvas = Image.new("RGB", (side, side), (255, 255, 255))
    canvas.paste(white, (side // 2 - cx, side // 2 - cy))
    out = io.BytesIO()
    canvas.resize((SIDE, SIDE), Image.Resampling.LANCZOS).save(
        out, "JPEG", quality=92, optimize=True
    )
    return out.getvalue()


def _name(r: float, g: float, b: float) -> str:
    """Nome comum da cor, pelo tom (0 a 360), saturação e brilho."""
    hue, sat, val = colorsys.rgb_to_hsv(r / 255, g / 255, b / 255)
    hue *= 360
    if val < 0.27:
        return "Preto"
    if sat < 0.13 or (200 <= hue < 250 and sat < 0.3 and val < 0.72):  # grafite azulado
        return "Branco" if val > 0.72 else "Cinza"
    if hue < 12 or hue >= 340:
        return "Rosa" if sat < 0.58 and val > 0.6 else "Vermelho" if sat > 0.5 else "Marrom"
    if hue < 48:
        if sat < 0.45:
            return "Bege" if val > 0.5 else "Marrom"
        if val < 0.55 or (hue < 20 and val < 0.7):
            return "Marrom"
        if hue < 20 or (hue < 33 and val > 0.85):
            return "Laranja"
        return "Caramelo" if hue < 38 else "Dourado"
    if hue < 65:
        return "Amarelo" if val > 0.85 else "Dourado"
    if hue < 185:
        return "Verde"
    if hue < 245:
        return "Azul"
    return "Roxo" if hue < 315 or val < 0.5 else "Rosa"


def color_name(data: bytes) -> str | None:
    """Cor da peça na foto de fundo branco (a que o comprador vê); várias cores = Colorido."""
    img = _open(data)
    img.thumbnail((200, 200))
    inside = _mask(img).tobytes()
    piece = [p for p, on in zip(_pixels(img), inside, strict=True) if on]
    if not piece:
        return None
    families = Counter(f for p in piece if (f := _family(p)))
    # sombra e brilho mudam a claridade, não o tom: dois tons fortes = peça colorida
    if len([n for n in families.values() if n > 0.12 * len(piece)]) > 1:
        return "Colorido"
    piece.sort(key=sum)
    half = len(piece) // 2
    lit = piece[half : max(len(piece) * 9 // 10, half + 1)]  # face iluminada
    return _name(*(sum(p[c] for p in lit) / len(lit) for c in range(3)))


def _family(pixel: RGB) -> str | None:
    """Grupo de tom de um ponto; None = meio-termo, que pode ser só luz ou sombra."""
    hue, sat, val = colorsys.rgb_to_hsv(*(v / 255 for v in pixel))
    if sat < 0.12:
        return "claro" if val > 0.65 else "escuro" if val < 0.2 else None
    if sat < 0.42 or val < 0.2:
        return None
    hue *= 360
    if hue < 8 or hue >= 345:
        return "vermelho"
    if 14 <= hue < 65:
        return "amarelo"
    if hue < 14 or hue >= 300:
        return None
    return "verde" if hue < 165 else "azul" if hue < 235 else "roxo" if hue >= 250 else None
