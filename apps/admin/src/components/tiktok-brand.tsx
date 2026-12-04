import type { ReactNode } from "react";

/** Cores só para identificar a integração dentro do painel (sem reproduzir a marca do TikTok). */
const INK = "#111111";
const ACCENT = "#FE2C55";

/** Selo "TikTok Shop": sacola escura com uma nota musical. */
export function TikTokLogo({ size = 40 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" role="img" aria-label="TikTok Shop">
      <path d="M22 20 a10 10 0 0 1 20 0" fill="none" stroke={INK} strokeWidth="4" strokeLinecap="round" />
      <path d="M10 20 h44 l-3 34 a6 6 0 0 1-6 5 H19 a6 6 0 0 1-6-5 Z" fill={INK} />
      <path d="M36 27 v14.5 a5 5 0 1 1-3-4.6 V27 h3 c0 3 2.4 5.5 5.5 5.5 v3 c-2.1 0-4-.7-5.5-1.9" fill={ACCENT} />
    </svg>
  );
}

export function TikTokHero({ title, subtitle, children }: { title: string; subtitle: string; children?: ReactNode }) {
  return (
    <div
      className="mb-6 flex flex-wrap items-center gap-4 overflow-hidden rounded-2xl p-5 text-white shadow-sm"
      style={{ background: `linear-gradient(120deg, ${INK} 0%, #2b2b2b 60%, ${ACCENT} 140%)` }}
    >
      <div className="rounded-2xl bg-white p-2 shadow">
        <TikTokLogo size={52} />
      </div>
      <div className="min-w-0 flex-1">
        <h1 className="font-heading text-2xl font-extrabold tracking-tight">{title}</h1>
        <p className="text-sm opacity-90">{subtitle}</p>
      </div>
      {children}
    </div>
  );
}

export const TIKTOK_COLOR = INK;
