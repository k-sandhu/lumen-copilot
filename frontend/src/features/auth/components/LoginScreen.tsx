/**
 * Login screen (AC-1) — the UNAUTHENTICATED front door.
 *
 * Polished to the wireframe (docs/wireframes/login.html, issue #116): a branded
 * brand cell (sparkle logo + "Lumen Copilot"), a centered elevated card on a
 * themed accent-glow backdrop, labelled icon-prefixed inputs, a clear PRIMARY
 * "Sign in" button, and inline error states. It is rendered by RouteGuard when
 * unauthenticated — NOT inside the app shell (no PageChrome). Built on the
 * production Tailwind tokens (styles/index.css) so it is correct in light + dark
 * without depending on the kit's [data-mode] being set; it consumes the @/ui
 * Icon for the sparkle glyph. Tokens are shared and are never edited here.
 *
 * Behavior is unchanged from the bare version: email + password → POST
 * /auth/login via useLogin; on success the token is stored and the route guard
 * renders the app shell.
 *
 * AC-4 (no account-existence disclosure): regardless of WHICH field is wrong,
 * the UI shows ONE generic message ("Incorrect email or password."). We never
 * surface the server's per-occurrence detail for auth failures, and never hint
 * whether the email exists. A 422 (malformed) and a transport error get their
 * own generic copy so the user is never stranded (quality bar: every state).
 */
import { useCallback, useEffect, useId, useRef, useState } from 'react';
import type { FormEvent } from 'react';
import { ApiError } from '@/api';
import { SecretInput, type SecretInputHandle } from '@/components/SecretInput';
import { useCredentialClearer } from '@/lib/credentialLifecycle';
import { scrubCredentialInput } from '@/lib/credentialDom';
import { Icon } from '@/ui';
import { useLogin } from '../model/queries';

/** Map any login failure to a single, non-leaky message (AC-4). */
function genericError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.status === 401) return 'Incorrect email or password.';
    if (error.status === 422) return 'Please enter a valid email and password.';
    if (error.status === 0) return 'Could not reach the server. Check your connection and retry.';
  }
  return 'Something went wrong signing in. Please try again.';
}

/** Shared input styling: token-backed, icon-prefixed, with a visible focus ring. */
const inputClass =
  'w-full rounded-md border border-border bg-surface py-2 pl-10 pr-10 text-sm text-foreground ' +
  'placeholder:text-foreground-muted/70 transition-colors ' +
  'focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent/50 ' +
  'aria-[invalid=true]:border-danger';

export function LoginScreen() {
  const login = useLogin();
  const [email, setEmail] = useState('');
  const [password, setPassword] = useState('');
  const emailRef = useRef<HTMLInputElement | null>(null);
  const passwordRef = useRef<SecretInputHandle | null>(null);
  const emailId = useId();
  const passwordId = useId();
  const errorId = useId();

  const rememberEmail = useCallback((node: HTMLInputElement | null) => {
    if (node) emailRef.current = node;
  }, []);
  const hardBlankDom = useCallback(() => {
    if (emailRef.current) scrubCredentialInput(emailRef.current);
    passwordRef.current?.reset();
  }, []);
  const clearForm = useCallback(() => {
    hardBlankDom();
    setEmail('');
    setPassword('');
  }, [hardBlankDom]);

  useCredentialClearer(clearForm);
  useEffect(() => () => hardBlankDom(), [hardBlankDom]);

  function onSubmit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    login.submit(
      { email, password },
      {
        onSettled: clearForm,
      },
    );
  }

  const errorMessage = login.isError ? genericError(login.error) : null;
  const invalid = errorMessage ? true : undefined;

  return (
    <main className="relative isolate flex min-h-screen items-center justify-center overflow-hidden bg-[var(--bg)] px-4 py-10 text-foreground sm:px-6 lg:px-8">
      {/* Themed accent glow backdrop — derived from --c-accent, honors
          reduced-motion (no animation), and stays cleanly behind z-10 content. */}
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 z-0"
        style={{
          background:
            'radial-gradient(64rem 48rem at 15% -10%, rgb(var(--c-accent) / 0.18), transparent 60%),' +
            'radial-gradient(48rem 44rem at 100% 105%, rgb(var(--c-accent) / 0.13), transparent 58%)',
        }}
      />

      <div className="relative z-10 mx-auto grid w-full max-w-5xl items-center gap-8 lg:grid-cols-12 lg:gap-12">
        {/* Left column: enterprise brand showcase + trust pillars */}
        <section className="mx-auto flex w-full max-w-md flex-col gap-6 lg:col-span-6 lg:mx-0 lg:max-w-none">
          <div className="flex items-center gap-3">
            <span
              aria-hidden="true"
              className="grid h-10 w-10 place-items-center rounded-xl text-[var(--accent-contrast)] shadow-md"
              style={{ background: 'var(--accent-grad)' }}
            >
              <Icon name="sparkles" className="!h-5 !w-5" />
            </span>
            <span className="text-base font-bold tracking-tight text-foreground">
              Lumen Copilot
            </span>
          </div>

          <div className="hidden space-y-3 lg:block">
            <p className="text-3xl font-bold leading-tight tracking-tight text-foreground xl:text-4xl">
              Enterprise Work-AI you can verify.
            </p>
            <p className="max-w-lg text-sm leading-relaxed text-foreground-muted">
              Ask, summarize, and draft across your connected workspace sources and documents with
              enforceable permissions, inline source citations, and a complete audit ledger.
            </p>
          </div>

          <div className="hidden gap-3 lg:grid">
            <div className="lc-surface-card flex items-start gap-3.5 p-4">
              <span
                aria-hidden="true"
                className="grid h-9 w-9 shrink-0 place-items-center rounded-lg border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]"
              >
                <Icon name="lock" />
              </span>
              <div className="min-w-0">
                <div className="text-sm font-semibold text-foreground">Permissioned by default</div>
                <p className="mt-0.5 text-xs leading-relaxed text-foreground-muted">
                  Retrieval enforces tenant isolation and source permissions before any passage
                  reaches a model.
                </p>
              </div>
            </div>

            <div className="lc-surface-card flex items-start gap-3.5 p-4">
              <span
                aria-hidden="true"
                className="grid h-9 w-9 shrink-0 place-items-center rounded-lg border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]"
              >
                <Icon name="file-text" />
              </span>
              <div className="min-w-0">
                <div className="text-sm font-semibold text-foreground">Citation-backed answers</div>
                <p className="mt-0.5 text-xs leading-relaxed text-foreground-muted">
                  Every claim links directly to inspectable source passages so teams can verify
                  answers in one click.
                </p>
              </div>
            </div>

            <div className="lc-surface-card flex items-start gap-3.5 p-4">
              <span
                aria-hidden="true"
                className="grid h-9 w-9 shrink-0 place-items-center rounded-lg border border-[var(--accent-line)] bg-[var(--accent-weak)] text-[var(--accent-strong)]"
              >
                <Icon name="shield-check" />
              </span>
              <div className="min-w-0">
                <div className="text-sm font-semibold text-foreground">Tamper-evident audit</div>
                <p className="mt-0.5 text-xs leading-relaxed text-foreground-muted">
                  Every retrieval, generated answer, and access decision is recorded to an
                  append-only provenance trail.
                </p>
              </div>
            </div>
          </div>
        </section>

        {/* Right column: elevated sign-in card */}
        <div className="mx-auto w-full max-w-md lg:col-span-6 lg:ml-auto lg:mr-0">
          <div className="rounded-2xl border border-border bg-surface p-7 shadow-lg sm:p-8">
            <h1 className="text-xl font-semibold tracking-tight text-foreground">
              Sign in to your workspace
            </h1>
            <p className="mt-1.5 text-sm text-foreground-muted">
              Grounded, permission-checked answers over the sources you already trust.
            </p>

            <form className="mt-6 flex flex-col gap-4" onSubmit={onSubmit}>
              <div className="flex flex-col gap-1.5">
                <label htmlFor={emailId} className="text-sm font-medium text-foreground-muted">
                  Email
                </label>
                <div className="relative">
                  <Icon
                    name="user"
                    className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-foreground-muted"
                  />
                  <input
                    ref={rememberEmail}
                    id={emailId}
                    type="email"
                    name="email"
                    autoComplete="username"
                    inputMode="email"
                    autoCapitalize="none"
                    spellCheck={false}
                    placeholder="you@company.com"
                    required
                    value={email}
                    onChange={(e) => setEmail(e.target.value)}
                    aria-invalid={invalid}
                    aria-describedby={errorMessage ? errorId : undefined}
                    className={inputClass}
                  />
                </div>
              </div>

              <div className="flex flex-col gap-1.5">
                <label htmlFor={passwordId} className="text-sm font-medium text-foreground-muted">
                  Password
                </label>
                <div className="relative">
                  <span
                    aria-hidden="true"
                    className="pointer-events-none absolute inset-y-0 left-3 z-10 flex items-center text-foreground-muted"
                  >
                    <Icon name="lock" className="h-4 w-4" />
                  </span>
                  <SecretInput
                    ref={passwordRef}
                    id={passwordId}
                    name="password"
                    purpose="current-password"
                    revealLabel="password"
                    placeholder="••••••••"
                    required
                    value={password}
                    onValueChange={setPassword}
                    aria-invalid={invalid}
                    aria-describedby={errorMessage ? errorId : undefined}
                    className={inputClass}
                  />
                </div>
              </div>

              {errorMessage && (
                <p
                  id={errorId}
                  role="alert"
                  className="flex items-start gap-2 rounded-md border border-danger/40 bg-danger/10 px-3 py-2 text-sm text-danger"
                >
                  <Icon name="alert-triangle" className="mt-0.5 h-4 w-4 flex-none" />
                  <span>{errorMessage}</span>
                </p>
              )}

              <button
                type="submit"
                disabled={login.isPending}
                className="lc-btn-primary mt-1 !min-h-[42px] w-full !text-sm"
              >
                {login.isPending ? 'Signing in…' : 'Sign in'}
              </button>
            </form>
          </div>

          {/* Trust footer — the front door's promise, mirroring the wireframe badges. */}
          <div className="mt-5 flex items-center justify-center gap-1.5 text-xs text-foreground-muted">
            <Icon name="shield-check" className="h-3.5 w-3.5 text-accent" />
            <span>Permissioned, cited, and auditable by design.</span>
          </div>
        </div>
      </div>
    </main>
  );
}
