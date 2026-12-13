import importlib.util
from pathlib import Path

SPEC = importlib.util.spec_from_file_location(
    "robo_amazon", Path(__file__).resolve().parents[1] / "robo_amazon.py"
)
assert SPEC is not None
assert SPEC.loader is not None
robo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(robo)
pick, problems = robo.pick, robo.problems


def test_escolhe_so_publicados_aprovados_e_fora_da_amazon() -> None:
    ml = [
        {"id": 200, "variant_id": 1, "status": "publicado"},
        {"id": 201, "variant_id": 1, "status": "publicado"},
        {"id": 202, "variant_id": 2, "status": "pausado"},
        {"id": 203, "variant_id": 3, "status": "publicado"},
        {"id": 204, "variant_id": 4, "status": "publicado"},
        {"id": 100, "variant_id": 5, "status": "publicado"},
        {"id": 205, "variant_id": 6, "status": "publicado"},
    ]
    labels = {1: "Crucifixo P", 2: "Crucifixo M", 3: "Crucifixo G", 5: "Crucifixo", 6: "Vaso"}
    assert pick(ml, labels, {3}, 157, "crucifixo") == [1]
    assert pick(ml, labels, {3}, 157, "", "crucifixo") == [6]
    assert pick([{**x, "product_id": 9} for x in ml], labels, set(), 157, "", "", (9,)) == []


def test_motivos_que_impedem() -> None:
    aviso = {"message": "foto pequena", "severity": "WARNING"}
    erro = {"message": "falta a cor", "severity": "ERROR"}
    assert problems({"error": "sem foto"}) == ["sem foto"]
    assert problems({"issues": [aviso], "publishable": True, "warnings": ["x"]}) == []
    assert problems({"issues": [erro], "publishable": False, "warnings": ["prejuízo"]}) == [
        "falta a cor",
        "prejuízo",
    ]
