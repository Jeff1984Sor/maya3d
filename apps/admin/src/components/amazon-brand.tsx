import type { ReactNode } from "react";

/** Cores só para identificar a integração dentro do painel (sem reproduzir a marca da Amazon). */
const INK = "#1F2A37";
const ACCENT = "#E08A1E";

/** Selo neutro: uma caixa de envio. */
export function AmazonSeal({ size = 40 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" role="img" aria-label="Amazon">
      <path d="M8 20 L32 8 L56 20 V46 L32 58 L8 46 Z" fill={ACCENT} />
      <path d="M8 20 L32 32 L56 20 M32 32 V58" fill="none" stroke={INK} strokeWidth="3" strokeLinejoin="round" />
      <path d="M20 14 L44 26 V34" fill="none" stroke="#fff" strokeWidth="4" strokeLinejoin="round" />
    </svg>
  );
}

export function AmazonHero({ title, subtitle, children }: { title: string; subtitle: string; children?: ReactNode }) {
  return (
    <div
      className="mb-6 flex flex-wrap items-center gap-4 overflow-hidden rounded-2xl p-5 text-white shadow-sm"
      style={{ background: `linear-gradient(120deg, ${INK} 0%, #33445a 70%, ${ACCENT} 150%)` }}
    >
      <div className="rounded-2xl bg-white p-2 shadow">
        <AmazonSeal size={52} />
      </div>
      <div className="min-w-0 flex-1">
        <h1 className="font-heading text-2xl font-extrabold tracking-tight">{title}</h1>
        <p className="text-sm opacity-90">{subtitle}</p>
      </div>
      {children}
    </div>
  );
}
