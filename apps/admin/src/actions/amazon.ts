"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import type { MlListing } from "@/actions/mercadolivre";
import { AdminApiError, api } from "@/lib/admin-api";
import { toDraft } from "@/lib/amazon";
import { requireSession } from "@/lib/auth";

export type AmazonStatus = { configured: boolean; brand: string; handling_days: number | null; shipping_cost: string | null; pictures_ready: boolean };
export type AmazonCandidate = { id: number; sku: string; label: string };
export type AmazonPreview = {
  variant_id: number;
  sku: string;
  title: string;
  price: string;
  shipping: string | null;
  profit: string | null;
  fee: string | null;
  fee_source: "amazon" | "tabela" | null;
  product_type: string;
  product_type_options: { name: string; display_name: string }[];
  valid: boolean;
  publishable: boolean;
  asin: string | null;
  issues: { code: string; message: string; severity: string; attributes: string[] }[];
  missing: { name: string; title: string; type: string | null; options: { value: string; label: string }[] }[];
  warnings: string[];
  payload: unknown;
};

const msg = (e: unknown, f: string) => (e instanceof AdminApiError ? e.message : f);
const go = (key: "ok" | "erro", m: string): never => redirect(`/amazon?${key}=${encodeURIComponent(m)}`);

export async function testAmazon(): Promise<void> {
  await requireSession();
  let res = { store: "", suspended: false };
  try {
    res = await api.post<typeof res>("/amazon/test", {});
  } catch (e) {
    go("erro", msg(e, "Falha ao falar com a Amazon."));
  }
  if (res.suspended) go("erro", `Conectou na conta ${res.store}, mas a Amazon diz que os anúncios dela estão inativos. Veja o Seller Central.`);
  go("ok", `Conexão certa: ${res.store} vende na Amazon Brasil.`);
}

export async function publishAmazon(form: FormData): Promise<void> {
  await requireSession();
  let listing: MlListing | null = null;
  try {
    listing = await api.post<MlListing>("/amazon/listings", toDraft(form.entries()));
  } catch (e) {
    go("erro", msg(e, "Falha ao anunciar na Amazon."));
  }
  revalidatePath("/amazon");
  if (listing && !listing.last_error) go("ok", "Enviado. A Amazon processa em alguns minutos: use Atualizar situação na lista.");
  go("erro", `A Amazon recusou: ${listing?.last_error ?? "erro desconhecido"}`);
}

export async function refreshAmazon(id: number): Promise<void> {
  await requireSession();
  let listing: MlListing | null = null;
  try {
    listing = await api.post<MlListing>(`/amazon/listings/${id}/refresh`, {});
  } catch (e) {
    go("erro", msg(e, "Falha ao consultar a Amazon."));
  }
  revalidatePath("/amazon");
  go("ok", `Situação na Amazon: ${listing?.status}.`);
}
