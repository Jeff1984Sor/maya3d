"""Foto com fundo branco para a Amazon: fundo liso vira branco puro; cenário é recusado."""

import io

import pytest
from PIL import Image, ImageDraw

from print3d_api.services.white_photo import SIDE, color_name, white_jpeg

CREAM = (247, 240, 230)


def _photo(color: tuple[int, int, int], *, background: tuple[int, int, int] = CREAM) -> bytes:
    img = Image.new("RGB", (1000, 1000), background)
    ImageDraw.Draw(img).rectangle((400, 300, 600, 700), fill=color)
    buf = io.BytesIO()
    img.save(buf, "WEBP", lossless=True)
    return buf.getvalue()


def test_fundo_vira_branco_puro_e_a_peca_ocupa_o_quadro() -> None:
    white = white_jpeg(_photo((185, 120, 55)))
    assert white is not None
    with Image.open(io.BytesIO(white)) as img:
        assert img.format == "JPEG"
        assert img.size == (SIDE, SIDE)
        assert img.getpixel((3, 3)) == (255, 255, 255)
        assert img.getpixel((SIDE // 2, SIDE // 10)) != (255, 255, 255)


@pytest.mark.parametrize("background", [(60, 60, 60), (150, 120, 90)])
def test_fundo_escuro_e_recusado(background: tuple[int, int, int]) -> None:
    assert white_jpeg(_photo((200, 30, 30), background=background)) is None


def test_cenario_e_recusado() -> None:
    img = Image.linear_gradient("L").resize((800, 800)).convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "PNG")
    assert white_jpeg(buf.getvalue()) is None


@pytest.mark.parametrize(
    ("rgb", "name"),
    [
        ((225, 224, 220), "Branco"),
        ((30, 30, 32), "Preto"),
        ((110, 115, 130), "Cinza"),
        ((180, 35, 35), "Vermelho"),
        ((40, 100, 65), "Verde"),
        ((60, 110, 180), "Azul"),
        ((185, 120, 55), "Caramelo"),
    ],
)
def test_cor_da_peca(rgb: tuple[int, int, int], name: str) -> None:
    white = white_jpeg(_photo(rgb))
    assert white is not None
    assert color_name(white) == name


def test_duas_cores_fortes_e_colorido() -> None:
    img = Image.open(io.BytesIO(_photo((190, 30, 30)))).convert("RGB")
    ImageDraw.Draw(img).rectangle((400, 500, 600, 700), fill=(30, 110, 60))
    buf = io.BytesIO()
    img.save(buf, "WEBP", lossless=True)
    white = white_jpeg(buf.getvalue())
    assert white is not None
    assert color_name(white) == "Colorido"
