/** Formulário da página Amazon → corpo aceito pela API (prévia e publicação usam o mesmo). */

const ATTR = "attr.";

export type AmazonDraft = {
  variant_id: number;
  price: string | null;
  product_type: string | null;
  attributes: Record<string, string>;
};

export function toDraft(entries: Iterable<[string, unknown]>): AmazonDraft {
  const draft: AmazonDraft = { variant_id: 0, price: null, product_type: null, attributes: {} };
  for (const [key, raw] of entries) {
    const value = typeof raw === "string" ? raw.trim() : "";
    if (!value) continue;
    if (key === "variant_id") draft.variant_id = Number(value) || 0;
    else if (key === "price") draft.price = value.includes(",") ? value.replaceAll(".", "").replace(",", ".") : value;
    else if (key === "product_type") draft.product_type = value.toUpperCase();
    else if (key.startsWith(ATTR)) draft.attributes[key.slice(ATTR.length)] = value;
  }
  return draft;
}
