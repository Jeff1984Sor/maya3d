import "server-only";
import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { AdminApiError, api } from "./admin-api";
import { SESSION_COOKIE, SESSION_TTL_SECONDS, sessionSecret, signSession, verifySession } from "./session";

// Trava contra força bruta: depois de N erros, bloqueia o login por um tempo (processo único).
const MAX_FAILURES = 10;
const LOCK_MS = 15 * 60 * 1000;
const failures = { count: 0, lockedUntil: 0 };

export type LoginStep = "password" | "code" | "new_password" | "enroll";
export type LoginResult = { error?: string; step?: LoginStep; secret?: string; qr?: string; done?: boolean };
type LoginInput = { password: string; code?: string; newPassword?: string };
type AccessOut = { step: "code" | "new_password" | "enroll" | "ok"; secret: string | null; qr: string | null };

/** Um passo do login: quem confere senha, validade e segundo fator é a API. */
export async function attemptLogin(input: LoginInput): Promise<LoginResult> {
  const secret = sessionSecret();
  if (!secret) return { error: "Painel sem segredo de sessão configurado no servidor." };
  if (Date.now() < failures.lockedUntil) {
    return { error: "Muitas tentativas. Aguarde 15 minutos." };
  }
  let out: AccessOut;
  try {
    out = await api.post<AccessOut>("/access/login", {
      password: input.password,
      code: input.code || null,
      new_password: input.newPassword || null,
    });
  } catch (err) {
    if (!(err instanceof AdminApiError)) return { error: "Servidor fora do ar. Tente de novo em instantes." };
    if (err.status === 403) {
      failures.count += 1;
      if (failures.count >= MAX_FAILURES) {
        failures.lockedUntil = Date.now() + LOCK_MS;
        failures.count = 0;
      }
    }
    return { error: err.message };
  }
  if (out.step !== "ok") {
    return { step: out.step, secret: out.secret ?? undefined, qr: out.qr ?? undefined };
  }
  failures.count = 0;
  (await cookies()).set(SESSION_COOKIE, await signSession(secret), {
    httpOnly: true,
    sameSite: "lax",
    secure: process.env.ADMIN_COOKIE_SECURE === "true", // true onde há HTTPS (produção)
    maxAge: SESSION_TTL_SECONDS,
    path: "/",
  });
  return { done: true };
}

export async function logout(): Promise<void> {
  (await cookies()).delete(SESSION_COOKIE);
}

/** Defesa em profundidade: além do middleware, cada página do painel confere a sessão. */
export async function requireSession(): Promise<void> {
  const token = (await cookies()).get(SESSION_COOKIE)?.value;
  if (!(await verifySession(sessionSecret(), token))) redirect("/login");
}
