"use client";

import { useActionState, useState } from "react";
import { Alert, Button, Label, inputClass } from "@/components/ui";
import type { LoginResult } from "@/lib/auth";
import { login } from "./actions";

function CodeInput({ value, onChange }: { value: string; onChange: (v: string) => void }) {
  return (
    <Label label="Código de 6 números do aplicativo">
      <input
        name="code"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        required
        autoFocus
        inputMode="numeric"
        autoComplete="one-time-code"
        maxLength={7}
        className={inputClass}
      />
    </Label>
  );
}

export function LoginForm({ next }: { next: string }) {
  const [state, action, pending] = useActionState<LoginResult, FormData>(login, {});
  const [password, setPassword] = useState("");
  const [created, setCreated] = useState("");
  const [again, setAgain] = useState("");
  const [code, setCode] = useState("");
  const step = state.step ?? "password";
  // depois de criar a senha nova, é ela que vale nos passos seguintes
  const current = step === "enroll" && created ? created : password;
  const button = { password: "Entrar", code: "Confirmar", new_password: "Salvar senha", enroll: "Ativar e entrar" }[step];

  return (
    <form action={action} className="space-y-4">
      {state.error && <Alert tone="error">{state.error}</Alert>}
      <input type="hidden" name="next" value={next} />
      {step === "password" ? (
        <Label label="Senha">
          <input
            name="password"
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            required
            autoFocus
            autoComplete="current-password"
            className={inputClass}
          />
        </Label>
      ) : (
        <input type="hidden" name="password" value={current} />
      )}

      {step === "new_password" && (
        <>
          <p className="text-sm text-muted">
            Crie uma senha nova: 12 caracteres ou mais, com maiúscula, minúscula, número e símbolo (ex.: ! @ # %). Ela
            vale por 1 ano.
          </p>
          <Label label="Senha nova">
            <input
              name="new_password"
              type="password"
              value={created}
              onChange={(e) => setCreated(e.target.value)}
              required
              autoFocus
              minLength={12}
              autoComplete="new-password"
              className={inputClass}
            />
          </Label>
          <Label label="Repita a senha nova">
            <input
              name="new_password_again"
              type="password"
              value={again}
              onChange={(e) => setAgain(e.target.value)}
              required
              autoComplete="new-password"
              className={inputClass}
            />
          </Label>
          {code && <CodeInput value={code} onChange={setCode} />}
        </>
      )}

      {step === "enroll" && (
        <>
          <p className="text-sm text-muted">
            Abra um aplicativo autenticador no celular (Google Authenticator ou Microsoft Authenticator), toque em
            adicionar e aponte para o código abaixo.
          </p>
          {state.qr && (
            // eslint-disable-next-line @next/next/no-img-element
            <img src={state.qr} alt="Código QR do autenticador" className="mx-auto w-56 rounded-lg bg-white" />
          )}
          <p className="text-sm text-muted">
            Não leu? Digite esta chave no aplicativo: <code className="break-all">{state.secret}</code>
          </p>
        </>
      )}
      {(step === "code" || step === "enroll") && <CodeInput value={code} onChange={setCode} />}

      <Button type="submit" disabled={pending} className="w-full">
        {pending ? "Aguarde…" : button}
      </Button>
    </form>
  );
}
