import type { Metadata } from "next";
import Link from "next/link";
import {
  publishAmazon,
  refreshAmazon,
  testAmazon,
  type AmazonCandidate,
  type AmazonPreview,
  type AmazonStatus,
} from "@/actions/amazon";
import type { MlListing } from "@/actions/mercadolivre";
import { AmazonHero } from "@/components/amazon-brand";
import { Flash } from "@/components/flash";
import { Alert, Badge, Button, Card, Label, inputClass } from "@/components/ui";
import { AdminApiError, api } from "@/lib/admin-api";
import { toDraft } from "@/lib/amazon";
import { formatMoney } from "@/lib/form";

export const metadata: Metadata = { title: "Amazon" };
export const dynamic = "force-dynamic";

function Step({ ok, children }: { ok: boolean; children: React.ReactNode }) {
  return (
    <li className="flex items-start gap-2">
      <span>{ok ? "✅" : "⬜"}</span>
      <span className={ok ? "text-muted" : ""}>{children}</span>
    </li>
  );
}

function PreviewResult({ p }: { p: AmazonPreview }) {
  return (
    <div className="space-y-3 text-sm">
      <p className="flex flex-wrap items-center gap-2">
        <Badge tone={p.valid ? "ok" : "danger"}>{p.valid ? "a Amazon aprovou a prévia" : "a Amazon pede correções"}</Badge>
        <b>{p.title}</b>
      </p>
      <p>
        Preço {formatMoney(p.price)}
        {p.fee && ` · tarifa ${formatMoney(p.fee)} (${p.fee_source === "amazon" ? "estimada pela Amazon" : "tabela de Tarifas"})`}
        {p.shipping && ` · frete ${formatMoney(p.shipping)}`}
        {p.profit && ` · lucro ${formatMoney(p.profit)}`}
        {` · tipo ${p.product_type}`}
        {p.asin && ` · ASIN ${p.asin}`}
      </p>
      {p.warnings.map((w) => (
        <p key={w} className="text-primary">
          {w}
        </p>
      ))}
      {p.issues.length > 0 && (
        <ul className="list-disc space-y-1 pl-5">
          {p.issues.map((i, n) => (
            <li key={n} className={i.severity === "ERROR" ? "text-primary" : "text-muted"}>
              {i.message} {i.attributes.length > 0 && <code className="text-xs">({i.attributes.join(", ")})</code>}
            </li>
          ))}
        </ul>
      )}
      <details>
        <summary className="cursor-pointer text-muted">Ver o que será enviado</summary>
        <pre className="mt-2 max-h-96 overflow-auto rounded-xl bg-bg p-3 text-xs">{JSON.stringify(p.payload, null, 2)}</pre>
      </details>
    </div>
  );
}

function MissingField({ m }: { m: AmazonPreview["missing"][number] }) {
  if (m.type === null) {
    return <p className="text-sm text-muted">{m.title}: campo composto. Tente outro tipo de produto ou preencha pelo Seller Central.</p>;
  }
  if (m.type === "boolean") {
    return (
      <Label label={m.title}>
        <select name={`attr.${m.name}`} className={inputClass}>
          <option value="">—</option>
          <option value="true">Sim</option>
          <option value="false">Não</option>
        </select>
      </Label>
    );
  }
  return (
    <Label label={m.title}>
      <input name={`attr.${m.name}`} list={`opt-${m.name}`} className={inputClass} />
      <datalist id={`opt-${m.name}`}>
        {m.options.map((o) => (
          <option key={o.value} value={o.value}>
            {o.label}
          </option>
        ))}
      </datalist>
    </Label>
  );
}

export default async function AmazonPage({ searchParams }: { searchParams: Promise<Record<string, string | undefined>> }) {
  const search = await searchParams;
  const [status, candidates, listings] = await Promise.all([
    api.get<AmazonStatus>("/amazon/status"),
    api.get<AmazonCandidate[]>("/amazon/candidates"),
    api.get<MlListing[]>("/amazon/listings"),
  ]);
  const ready = status.configured && status.handling_days !== null && status.pictures_ready;
  const draft = toDraft(Object.entries(search));
  let preview: AmazonPreview | null = null;
  let failure = "";
  if (ready && draft.variant_id) {
    try {
      preview = await api.post<AmazonPreview>("/amazon/preview", draft);
    } catch (e) {
      failure = e instanceof AdminApiError ? e.message : "Falha ao gerar a prévia.";
    }
  }
  const missing = preview?.missing ?? [];
  const filled = Object.entries(draft.attributes).filter(([name]) => !missing.some((m) => m.name === name));
  const labels = new Map(candidates.map((c) => [c.id, c.label]));

  return (
    <>
      <AmazonHero title="Amazon" subtitle="Anuncie suas peças na Amazon Brasil. Antes de publicar, a própria Amazon confere o anúncio.">
        <span className="rounded-full bg-white/20 px-4 py-1.5 text-sm font-semibold">{status.configured ? "● chaves salvas" : "não configurada"}</span>
      </AmazonHero>
      <Flash ok={search.ok} erro={search.erro} />

      <Card title="Conexão" className="mb-6">
        <ol className="mb-4 space-y-1 text-sm">
          <Step ok={status.configured}>
            Client ID, Client Secret, Refresh Token e ID do vendedor em{" "}
            <Link className="text-secondary hover:underline" href="/integracoes#amazon">Integrações</Link>
          </Step>
          <Step ok={status.handling_days !== null}>
            Prazo de preparo em Integrações {status.handling_days !== null && <b>({status.handling_days} dias)</b>}
          </Step>
          <Step ok={status.shipping_cost !== null}>
            Frete da Amazon por venda em Integrações {status.shipping_cost !== null && <b>({formatMoney(status.shipping_cost)})</b>}
          </Step>
          <Step ok={status.pictures_ready}>Endereço público da loja com HTTPS (fotos dos anúncios)</Step>
        </ol>
        <form action={testAmazon}>
          <Button disabled={!status.configured}>Testar conexão</Button>
        </form>
        <p className="mt-3 text-xs text-muted">
          O preço já inclui o frete e a comissão da tabela de Tarifas, canal <code>amazon</code>. Marca nos anúncios: <b>{status.brand}</b>. Sem
          código de barras, o anúncio só é aceito com a isenção de GTIN valendo para essa marca e categoria.
        </p>
      </Card>

      <Card title="Novo anúncio" className="mb-6">
        {!ready ? (
          <p className="text-sm text-muted">Complete a conexão acima para anunciar.</p>
        ) : (
          <form method="get" className="space-y-4">
            <div className="grid gap-4 sm:grid-cols-2">
              <Label label="Peça" hint="produtos ativos e aprovados pelo Guardião">
                <select name="variant_id" required defaultValue={draft.variant_id || ""} className={inputClass}>
                  <option value="">escolha…</option>
                  {candidates.map((c) => (
                    <option key={c.id} value={c.id}>
                      {c.label}
                    </option>
                  ))}
                </select>
              </Label>
              <Label label="Preço (R$)" hint="vazio = preço calculado para a Amazon">
                <input name="price" inputMode="decimal" defaultValue={search.price ?? ""} className={inputClass} />
              </Label>
              <Label label="Tipo de produto" hint="vazio = a Amazon sugere pelo título; use um tipo coberto pela sua isenção de GTIN">
                <input name="product_type" list="amazon-types" defaultValue={search.product_type ?? ""} className={inputClass} />
                <datalist id="amazon-types">
                  {preview?.product_type_options.map((t) => (
                    <option key={t.name} value={t.name}>
                      {t.display_name}
                    </option>
                  ))}
                </datalist>
              </Label>
              {filled.map(([name, value]) => (
                <Label key={name} label={name}>
                  <input name={`attr.${name}`} defaultValue={value} className={inputClass} />
                </Label>
              ))}
            </div>
            {missing.length > 0 && (
              <fieldset className="grid gap-4 rounded-xl border border-border p-4 sm:grid-cols-2">
                <legend className="px-1 text-sm font-semibold">A Amazon exige para este tipo</legend>
                {missing.map((m) => (
                  <MissingField key={m.name} m={m} />
                ))}
              </fieldset>
            )}
            {failure && <Alert tone="error">{failure}</Alert>}
            {preview && <PreviewResult p={preview} />}
            <div className="flex flex-wrap gap-2">
              <Button type="submit" variant={preview?.publishable ? "secondary" : "primary"}>
                Ver prévia
              </Button>
              {preview?.publishable && <Button formAction={publishAmazon}>Publicar na Amazon</Button>}
            </div>
            <p className="text-xs text-muted">A prévia não publica nada. Ao publicar, o anúncio é conferido de novo antes do envio.</p>
          </form>
        )}
      </Card>

      <Card title="Anúncios">
        {listings.length === 0 && <p className="text-sm text-muted">Nenhum anúncio enviado ainda.</p>}
        <ul className="divide-y divide-border">
          {listings.map((l) => {
            const name = labels.get(l.variant_id) ?? l.external_id ?? `variante ${l.variant_id}`;
            return (
              <li key={l.id} className="flex flex-wrap items-center gap-3 py-3 text-sm">
                <Badge tone={l.status === "publicado" ? "ok" : l.status === "erro" ? "danger" : "muted"}>{l.status}</Badge>
                <span className="min-w-0 flex-1">
                  {l.permalink ? (
                    <a href={l.permalink} target="_blank" rel="noreferrer" className="text-secondary hover:underline">
                      {name}
                    </a>
                  ) : (
                    name
                  )}
                  {l.last_error && <span className="block text-xs text-primary">{l.last_error}</span>}
                </span>
                <span>{formatMoney(l.price)}</span>
                {l.external_id && (
                  <form action={refreshAmazon.bind(null, l.id)}>
                    <Button variant="secondary" className="px-3 py-1 text-xs">
                      Atualizar situação
                    </Button>
                  </form>
                )}
              </li>
            );
          })}
        </ul>
      </Card>
    </>
  );
}
