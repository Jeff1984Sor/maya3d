"""Robô do dono: leva para a Amazon os anúncios que já estão publicados no Mercado Livre.

Sem --publicar só simula: pede a validação oficial da Amazon e mostra preço, lucro e pendências.
O preço é o do motor (custo + margem + comissão + entrega). Abaixo do piso de frete grátis
(--piso) o preço sobe até ele. Só envia o que a prévia marcou como publicável; o SKU é a chave,
então rodar de novo não duplica. O que já foi enviado é pulado.

    python tools/robo_amazon.py --api https://api.<dominio> --busca "crucifixo|santa" --limite 10
    python tools/robo_amazon.py --api https://api.<dominio> --busca "natal" --publicar
"""

from __future__ import annotations

import argparse
import pathlib
import re
import sys
from collections import Counter
from decimal import Decimal
from typing import Any

import httpx

SENT = ("publicado", "processando")


def problems(result: dict[str, Any]) -> list[str]:
    """O que impede de publicar, em uma lista curta."""
    if result.get("error"):
        return [str(result["error"])]
    errors = [i["message"] for i in result["issues"] if i["severity"] == "ERROR"]
    return errors + ([] if result["publishable"] else list(result["warnings"]))


def pick(
    ml: list[dict[str, Any]],
    labels: dict[int, str],
    sent: set[int],
    since: int,
    pattern: str,
    without: str = "",
    skip_products: tuple[int, ...] = (),
) -> list[int]:
    """Variantes publicadas no ML, aprovadas, ainda fora da Amazon e que batem com a busca."""
    rx = re.compile(pattern, re.IGNORECASE)
    no = re.compile(without, re.IGNORECASE) if without else None
    out = [
        x["variant_id"]
        for x in ml
        if x["status"] == "publicado"
        and x["id"] > since
        and x["variant_id"] in labels
        and x["variant_id"] not in sent
        and rx.search(labels[x["variant_id"]])
        and not (no and no.search(labels[x["variant_id"]]))
        and x.get("product_id") not in skip_products
    ]
    return list(dict.fromkeys(out))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--api", required=True)
    ap.add_argument("--busca", default="", help="expressão procurada no nome do produto ou SKU")
    ap.add_argument("--sem", default=r"\bkit\b", help="pula estes (kit: a capa tem texto)")
    ap.add_argument("--pular", default="", help="ids de produto a pular: 58-107,213")
    ap.add_argument("--limite", type=int, default=10)
    ap.add_argument("--piso", type=Decimal, default=Decimal("19.90"))
    ap.add_argument("--conta-nova-desde", type=int, default=157)
    ap.add_argument("--publicar", action="store_true", help="envia de verdade (padrão: simula)")
    args = ap.parse_args()
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    token = (pathlib.Path.home() / "Downloads" / "robo-token.txt").read_text().strip()
    c = httpx.Client(
        base_url=f"{args.api.rstrip('/')}/v1/admin", headers={"x-robot-token": token}, timeout=180
    )

    def get(path: str) -> Any:
        return c.get(path).raise_for_status().json()

    def preview(body: dict[str, Any]) -> dict[str, Any]:
        res = c.post("/amazon/preview", json=body)
        data: dict[str, Any] = res.json()
        return data if res.is_success else {"error": data.get("detail", res.status_code)}

    labels = {x["id"]: x["label"] for x in get("/amazon/candidates")}
    sent = {x["variant_id"] for x in get("/amazon/listings") if x["status"] in SENT}
    skip = tuple(
        n
        for part in args.pular.split(",")
        if part
        for n in range(int(part.split("-")[0]), int(part.split("-")[-1]) + 1)
    )
    todo = pick(
        get("/mercadolivre/listings"),
        labels,
        sent,
        args.conta_nova_desde,
        args.busca,
        args.sem,
        skip,
    )
    print(f"{len(todo)} para levar; {len(sent)} já na Amazon; agora: {min(len(todo), args.limite)}")

    ok = 0
    reasons: Counter[str] = Counter()
    for vid in todo[: args.limite]:
        body: dict[str, Any] = {"variant_id": vid}
        result = preview(body)
        if not result.get("error") and Decimal(result["price"]) < args.piso:
            body["price"] = str(args.piso)
            result = preview(body)
        if bad := problems(result):
            reasons.update(bad)
            print(f"NÃO  {labels[vid]}\n     {result.get('product_type', '')} {'; '.join(bad)}")
            continue
        color = (result["payload"]["attributes"].get("color") or [{}])[0].get("value", "-")
        line = f"R$ {result['price']} (lucro {result['profit']}) {result['product_type']} {color}"
        if args.publicar:
            body["product_type"] = result["product_type"]
            res = c.post("/amazon/listings", json=body)
            data = res.json()
            if not res.is_success or data.get("status") not in SENT:
                why = str(data.get("detail") or data.get("last_error") or res.status_code)
                reasons[why] += 1
                print(f"ERRO {labels[vid]}\n     {why}")
                continue
        ok += 1
        print(f"OK   {labels[vid]}\n     {line}")
    print(f"\n{ok} {'enviado(s)' if args.publicar else 'pronto(s) para enviar'}")
    for why, n in reasons.most_common():
        print(f"{n}x {why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
