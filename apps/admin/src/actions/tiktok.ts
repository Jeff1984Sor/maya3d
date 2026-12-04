"use server";

import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import { AdminApiError, api } from "@/lib/admin-api";
import { requireSession } from "@/lib/auth";

export type TikTokStatus = {
  configured: boolean;
  https_ready: boolean;
  connected: boolean;
  shop: string | null;
  status: string | null;
  webhook_path: string;
  callback_path: string;
};

const msg = (e: unknown, f: string) => (e instanceof AdminApiError ? e.message : f);
const go = (path: string, key: "ok" | "erro", m: string): never => redirect(`${path}?${key}=${encodeURIComponent(m)}`);

export async function connectTikTok(): Promise<void> {
  await requireSession();
  let url = "";
  try {
    ({ url } = await api.post<{ url: string }>("/tiktok/connect", {}));
  } catch (e) {
    go("/tiktok", "erro", msg(e, "Falha ao gerar o link."));
  }
  redirect(url);
}

export async function disconnectTikTok(): Promise<void> {
  await requireSession();
  await api.delete("/tiktok/account");
  go("/tiktok", "ok", "Loja desconectada.");
}

export async function syncTikTokOrders(): Promise<void> {
  await requireSession();
  let imported = 0;
  try {
    ({ imported } = await api.post<{ imported: number }>("/tiktok/orders/sync", {}));
  } catch (e) {
    go("/tiktok", "erro", msg(e, "Falha ao buscar os pedidos."));
  }
  revalidatePath("/pedidos");
  go("/tiktok", "ok", imported ? `${imported} pedido(s) novo(s) em Pedidos.` : "Nenhum pedido novo.");
}
