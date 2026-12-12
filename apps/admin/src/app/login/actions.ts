"use server";

import { redirect } from "next/navigation";
import { attemptLogin, logout, type LoginResult } from "@/lib/auth";

export async function login(prev: LoginResult, form: FormData): Promise<LoginResult> {
  const field = (name: string) => String(form.get(name) ?? "");
  if (field("new_password") && field("new_password") !== field("new_password_again")) {
    return { ...prev, error: "As duas senhas novas não são iguais." };
  }
  const result = await attemptLogin({
    password: field("password"),
    code: field("code"),
    newPassword: field("new_password"),
  });
  // erro não volta ao começo: a pessoa corrige o campo em que está
  if (result.error) return { ...prev, error: result.error };
  if (!result.done) return result;
  const next = field("next") || "/";
  redirect(next.startsWith("/") && !next.startsWith("//") ? next : "/");
}

export async function signOut(): Promise<void> {
  await logout();
  redirect("/login");
}
