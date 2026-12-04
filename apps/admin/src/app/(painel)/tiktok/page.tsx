import type { Metadata } from "next";
import Link from "next/link";
import { connectTikTok, disconnectTikTok, syncTikTokOrders, type TikTokStatus } from "@/actions/tiktok";
import { ConfirmSubmit } from "@/components/confirm-submit";
import { Flash } from "@/components/flash";
import { TIKTOK_COLOR, TikTokHero } from "@/components/tiktok-brand";
import { Card } from "@/components/ui";
import { api } from "@/lib/admin-api";

export const metadata: Metadata = { title: "TikTok Shop" };
export const dynamic = "force-dynamic";

function Step({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <li className="flex items-start gap-2">
      <span>{ok ? "✅" : "⬜"}</span>
      <span className={ok ? "text-muted" : ""}>{children}</span>
    </li>
  );
}

export default async function TikTokPage({ searchParams }: { searchParams: Promise<{ ok?: string; erro?: string }> }) {
  const status = await api.get<TikTokStatus>("/tiktok/status");
  return (
    <>
      <TikTokHero title="TikTok Shop" subtitle="Loja conectada. Pedidos pagos entram sozinhos em Pedidos e na Produção.">
        <span className="rounded-full bg-white/20 px-4 py-1.5 text-sm font-semibold">
          {status.connected ? `● conectada · ${status.shop}` : status.status === "erro" ? "reconectar" : "não conectada"}
        </span>
      </TikTokHero>
      <Flash {...await searchParams} />

      <Card title="Conexão" className="mb-6">
        <ol className="mb-4 space-y-1 text-sm">
          <Step ok={status.https_ready}>
            Domínio com HTTPS e endereço público da API em <Link className="text-secondary hover:underline" href="/integracoes">Integrações</Link>
          </Step>
          <Step ok={status.configured}>
            App criado no TikTok Shop Partner Center (App Key e App Secret em{" "}
            <Link className="text-secondary hover:underline" href="/integracoes">Integrações</Link>). No app, cadastre o endereço de retorno{" "}
            <code className="text-xs">https://api.&lt;domínio&gt;{status.callback_path}</code> e o webhook de pedidos{" "}
            <code className="text-xs">https://api.&lt;domínio&gt;{status.webhook_path}</code>
          </Step>
          <Step ok={status.connected}>Loja autorizada {status.shop && <b>({status.shop})</b>}</Step>
        </ol>
        <div className="flex flex-wrap gap-2">
          <form action={connectTikTok}>
            <button
              disabled={!status.configured || !status.https_ready}
              className="rounded-xl px-5 py-2.5 text-sm font-bold text-white shadow-sm transition hover:brightness-110 disabled:opacity-50"
              style={{ background: TIKTOK_COLOR }}
            >
              {status.connected ? "Reconectar" : "Conectar loja do TikTok Shop"}
            </button>
          </form>
          {status.connected && (
            <>
              <form action={syncTikTokOrders}>
                <button className="rounded-xl border border-border px-4 py-2.5 text-sm font-semibold hover:bg-black/5">Buscar pedidos agora</button>
              </form>
              <form action={disconnectTikTok}>
                <ConfirmSubmit message="Desconectar a loja? Os produtos continuam no TikTok, mas os pedidos param de entrar." className="rounded-xl px-4 py-2 text-sm text-primary hover:bg-primary/10">
                  Desconectar
                </ConfirmSubmit>
              </form>
            </>
          )}
        </div>
        <p className="mt-3 text-xs text-muted">
          A comissão do TikTok vem da tabela de Tarifas (canal <code>tiktok</code>). A nota dos pedidos do TikTok sai na série própria (Integrações → Nota fiscal).
        </p>
      </Card>

      <Card title="Como os pedidos entram">
        <ul className="list-disc space-y-1 pl-5 text-sm">
          <li>O TikTok avisa o sistema a cada pedido pago (webhook). Ao abrir Pedidos, o sistema também busca os últimos 7 dias, para não perder nenhum.</li>
          <li>O produto é reconhecido pelo <b>SKU do vendedor</b>: o mesmo SKU da variante usado na planilha de cadastro do TikTok.</li>
          <li>Nome, CPF e endereço do comprador vêm junto, prontos para a nota fiscal. Fale com o comprador só pelo TikTok.</li>
        </ul>
      </Card>
    </>
  );
}
