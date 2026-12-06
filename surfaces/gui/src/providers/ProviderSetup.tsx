import { useEffect, useRef, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { formatRelative } from "../relTime";
import {
  codexAuthStatus,
  codexSignin,
  codexSignout,
  getProviders,
  removeProvider,
  setProvider,
  verifyProvider,
  type ProviderField as ProviderFieldT,
  type ProviderInfo,
} from "../api";
import { openExternal } from "../tauri";
import { BackLink } from "../components/BackLink";
import { BTN_BORDERED } from "../components/buttons";
import { GatewaySignIn } from "./GatewaySignIn";
import { PROVIDER_LOGOS, providerRank } from "./logos";
import { RelaySignIn } from "./RelaySignIn";

/** The one provider whose credential comes from signing in to the company relay instead of
 *  from an API key field (see RelaySignIn). */
const RELAY_PROVIDER = "gemini";

/** The AI Gateway signs in too, but its login IS the credential rather than one half of
 *  it — and its address is baked in, so its pane is the card alone (GatewaySignIn). */
const GATEWAY_PROVIDER = "aigw";

// The provider gallery ⇄ key form, shared by Onboarding step 1 (§39) and
// Settings ▸ Models (UX-021) so the two can never drift apart visually. The hook
// owns the interaction state machine; ProviderCards/ProviderForm own the shared
// markup. Each surface keeps its own frame (fixed-height modal vs scrolling page)
// and passes a testid prefix so both stay independently addressable in e2e.

// Where a non-developer gets an API key — deep link + one line of instructions.
export const KEY_HELP: Record<string, { url: string; label: string }> = {
  anthropic: { url: "https://console.anthropic.com/settings/keys", label: "console.anthropic.com" },
  openai: { url: "https://platform.openai.com/api-keys", label: "platform.openai.com" },
  gemini: { url: "https://aistudio.google.com/apikey", label: "aistudio.google.com" },
  // No entry for `aigw` on purpose: there is no key to fetch. It authenticates with the
  // user's own Access login against a gateway address their administrator gives them, so
  // a "get your API key here" link would send them somewhere with nothing to collect.
  ark: { url: "https://console.byteplus.com/ark/region:ark+ap-southeast-1/apiKey", label: "console.byteplus.com" },
  "ark-agent-plan-cn": { url: "https://console.volcengine.com/ark/region:cn-beijing/openManagement?LLM=%7B%7D&advancedActiveKey=agentPlan", label: "console.volcengine.com" },
  openrouter: { url: "https://openrouter.ai/keys", label: "openrouter.ai" },
  bedrock: { url: "https://console.aws.amazon.com/bedrock/home#/api-keys", label: "the AWS Bedrock console" },
  fireworks: { url: "https://fireworks.ai/account/api-keys", label: "fireworks.ai" },
  together: { url: "https://api.together.xyz/settings/api-keys", label: "together.xyz" },
  zai: { url: "https://z.ai/manage-apikey/apikey-list", label: "z.ai" },
  kimi: { url: "https://platform.moonshot.ai/console/api-keys", label: "platform.moonshot.ai" },
  deepseek: { url: "https://platform.deepseek.com/api_keys", label: "platform.deepseek.com" },
  mistral: { url: "https://console.mistral.ai/api-keys", label: "console.mistral.ai" },
  qwen: { url: "https://modelstudio.console.alibabacloud.com", label: "alibabacloud.com" },
  minimax: { url: "https://platform.minimax.io", label: "platform.minimax.io" },
  xai: { url: "https://console.x.ai", label: "console.x.ai" },
};

export type Verify = { state: "idle" | "testing" | "ok" | "error"; msg?: string };

/** Brand chip: always a light plate so multicolor marks read on any theme. */
export function ProviderMark({ name, title, size = 32 }: { name: string; title: string; size?: number }) {
  const url = PROVIDER_LOGOS[name];
  return (
    <span
      className="rounded-lg border border-line grid place-items-center shrink-0"
      style={{ width: size, height: size, background: "#f6f7f8" }}
    >
      {url ? (
        <img src={url} alt="" style={{ width: size * 0.6, height: size * 0.6 }} />
      ) : (
        <span className="text-[13px] font-semibold text-muted">{title[0]}</span>
      )}
    </span>
  );
}

export interface ProviderSetupState {
  providers: ProviderInfo[];
  /** The first /v1/providers answer has not come yet, or it failed. A later refresh that
   * fails keeps the list it had (upstream T3-2). */
  providersState?: "loading" | "ready" | "failed";
  ordered: ProviderInfo[];
  refreshProviders: () => Promise<void>;
  // Providers AND the model settings (curated list, default, labels). The sign-in panes
  // change both — a gateway/relay sign-in adds models and can move the default, a
  // sign-out removes them — so refreshing only the cards left the checklist stale
  // (audit 2026-09-10).
  refreshAll: () => Promise<void>;
  sel: string | null;
  info: ProviderInfo | undefined;
  fields: Record<string, string>;
  setFieldValue: (key: string, value: string) => void;
  dirty: boolean;
  verify: Verify;
  showEndpoint: boolean;
  setShowEndpoint: (v: boolean) => void;
  keylessOk: Set<string>;
  credentialed: boolean;
  savedState: boolean;
  secretFilled: boolean;
  openProvider: (name: string) => void;
  backToGallery: () => void;
  runTestAndSave: () => Promise<boolean>;
  removeKey: () => Promise<void>;
  cancelBackTimer: () => void;
  statusFor: (p: ProviderInfo, opts?: { lastUsed?: boolean }) => ReactNode;
  // Blur-save for non-secret fields on an already-configured provider (the Test button is
  // the KEY's save path; extras like anthropic's thinking_budget must not need a re-test —
  // owner-hit 2026-07-23: the budget silently never saved).
  saveField: (key: string) => Promise<void>;
  fieldSaved: string | null; // field key flashing "✓ Saved"
  // Required fields a Test click found empty — they wear a red border until typed in
  // (owner-hit 2026-10-14: Vertex's Test "did nothing" — the only feedback was one line of
  // English below the card).
  invalid: Set<string>;
}

/** A failed Test's message, in the person's language. The backend answers in English;
 *  fixed sentences are looked up in the word table (falling back to themselves), and its
 *  "missing: A, B" list is rebuilt from the translated field labels. */
export function localizeVerifyError(msg: string, t: (key: string, o?: Record<string, unknown>) => string): string {
  const m = /^missing:\s*(.+)$/.exec(msg.trim());
  if (m)
    return t("provider.err_missing_fields", {
      fields: m[1].split(/,\s*/).map((label) => t(label)).join(t("provider.list_sep")),
    });
  return t(msg);
}

export function useProviderSetup(opts?: {
  onSaved?: () => void;
  // Settings ▸ Models passes true: a passing Test saves and STAYS on the provider's page,
  // because the model checklist below the form is what the person came to work on next
  // (owner-hit 2026-09-10: Test slid them back to the gallery mid-configuration, and the
  // catalog they had just pulled was two clicks away again). Onboarding keeps the §39
  // auto-return — there the gallery card wearing its ✓ IS the next step.
  stayAfterTest?: boolean;
}): ProviderSetupState {
  const { t } = useTranslation();
  const [providers, setProviders] = useState<ProviderInfo[]>([]);
  const [providersState, setProvidersState] = useState<"loading" | "ready" | "failed">("loading");
  // null = the gallery; a provider name = that provider's key form.
  const [sel, setSel] = useState<string | null>(null);
  const [fields, setFields] = useState<Record<string, string>>({});
  const [dirty, setDirty] = useState(false);
  const [showEndpoint, setShowEndpoint] = useState(false);
  const [verify, setVerify] = useState<Verify>({ state: "idle" });
  // Keyless providers (Ollama) report configured without proving anything runs —
  // a passing Detect this session is what marks them live.
  const [keylessOk, setKeylessOk] = useState<Set<string>>(new Set());
  // Unsaved per-provider input survives switching cards (owner complaint 2026-07-16).
  const [drafts, setDrafts] = useState<Record<string, Record<string, string>>>({});
  const backTimer = useRef<number | null>(null);
  // Which non-secret field just blur-saved (flashes "✓ Saved" in the input).
  const [fieldSaved, setFieldSaved] = useState<string | null>(null);
  const fieldSavedTimer = useRef<number | null>(null);
  const [invalid, setInvalid] = useState<Set<string>>(new Set());

  const refreshProviders = () =>
    getProviders()
      .then((p) => {
        setProviders(p);
        setProvidersState("ready");
      })
      .catch(() => setProvidersState((s) => (s === "ready" ? s : "failed")));
  const refreshAll = async () => {
    await refreshProviders();
    opts?.onSaved?.();
  };
  useEffect(() => {
    refreshProviders();
    return () => {
      if (backTimer.current) window.clearTimeout(backTimer.current);
    };
  }, []);

  const info = providers.find((p) => p.name === sel);
  const credentialed = !!info?.configured && !!info?.needs_key;

  const openProvider = (name: string) => {
    const p = providers.find((x) => x.name === name);
    if (sel) setDrafts((d) => ({ ...d, [sel]: fields }));
    const draft = drafts[name];
    const next: Record<string, string> = {};
    for (const f of p?.fields || []) next[f.key] = draft?.[f.key] || p?.values?.[f.key] || f.default || "";
    setSel(name);
    setFields(next);
    setDirty(!!draft && Object.values(draft).some(Boolean));
    setVerify({ state: "idle" });
    setShowEndpoint(false);
    setInvalid(new Set());
  };

  const backToGallery = () => {
    // Stash only UNSAVED input. The unconditional stash used to capture the just-saved
    // key on the post-Test auto-return, so revisiting a connected provider restored the
    // plaintext key into the field instead of the masked placeholder + saved pill
    // (state-restore bug, owner catch 2026-07-19). A clean form clears any stale draft.
    if (sel) setDrafts((d) => ({ ...d, [sel]: dirty ? fields : {} }));
    setSel(null);
    setVerify({ state: "idle" });
  };

  // Test = verify AND save AND (onboarding only) return (§39: a passing Test auto-saves
  // and takes you back to the gallery, where the card now wears its ✓ — no extra
  // clicks). With `stayAfterTest` the return is skipped — see the option's note above.
  const runTestAndSave = async (): Promise<boolean> => {
    if (!sel) return false;
    // Required, visible, non-secret fields left empty: say which ones, on the fields
    // themselves, without a round trip. (Secrets are exempt — a blank key on a configured
    // provider means "use the stored one", and the backend owns that check.)
    const missing = (info?.fields || []).filter(
      (f) =>
        f.required &&
        !f.secret &&
        !(f.choices && f.choices.length) &&
        (!f.show_when || Object.entries(f.show_when).every(([k, v]) => (fields[k] || "") === v)) &&
        !(fields[f.key] || "").trim(),
    );
    if (missing.length) {
      setInvalid(new Set(missing.map((f) => f.key)));
      setVerify({
        state: "error",
        msg: t("provider.err_missing_fields", {
          fields: missing.map((f) => t(f.label)).join(t("provider.list_sep")),
        }),
      });
      return false;
    }
    setInvalid(new Set());
    setVerify({ state: "testing" });
    const res = await verifyProvider(sel, fields).catch(() => ({ ok: false, error: t("provider.err_unreachable") }));
    if (!res.ok) {
      setVerify({
        state: "error",
        msg: res.error ? localizeVerifyError(res.error, t) : t("provider.err_couldnt_verify"),
      });
      return false;
    }
    if (dirty || !info?.configured) {
      // The save can fail after a passing verify (a store write error, a provider that
      // wants a field the probe tolerated) — claiming "Tested & saved" then, and clearing
      // the typed key, would be a lie that costs the person their paste (audit 2026-09-10).
      const saved = await setProvider(sel, fields).catch(() => ({ ok: false, error: "" }));
      if (!saved.ok) {
        setVerify({
          state: "error",
          msg: (saved as { error?: string }).error || t("provider.err_save_failed"),
        });
        return false;
      }
    }
    if (!info?.needs_key) setKeylessOk((s) => new Set(s).add(sel));
    setVerify({ state: "ok" });
    setDirty(false);
    setDrafts((d) => ({ ...d, [sel]: {} }));
    await refreshProviders();
    opts?.onSaved?.();
    if (opts?.stayAfterTest) {
      // Stay put. The key is saved server-side now, so the field goes back to the masked
      // placeholder + "✓ Tested & saved" pill (same look as reopening a configured
      // provider) instead of keeping the plaintext secret in the box; non-secret fields
      // (endpoint, region) keep what was typed — they ARE the stored values.
      setFields((cur) => {
        const next = { ...cur };
        for (const f of info?.fields || []) if (f.secret) next[f.key] = "";
        return next;
      });
      return true;
    }
    // Let the in-field "✓ Tested & saved" register, then slide home. NOT backToGallery:
    // the timeout would fire its stale closure (dirty/fields from before the save) and
    // re-stash the just-saved key as a draft — the state-restore bug (owner catch
    // 2026-07-19). This return path clears the draft unconditionally.
    backTimer.current = window.setTimeout(() => {
      setDrafts((d) => ({ ...d, [sel]: {} }));
      setSel(null);
      setVerify({ state: "idle" });
    }, 900);
    return true;
  };

  // Blur-save for non-secret fields when the provider is already configured: extras like
  // anthropic's thinking_budget must persist without a key re-test (owner-hit 2026-07-23 —
  // typed, left Settings, silently never saved). Secrets keep the explicit Test-to-save
  // contract; unconfigured providers save everything on their first Test.
  const saveField = async (key: string) => {
    if (!sel || !info?.configured) return;
    const spec = info.fields.find((f) => f.key === key);
    if (!spec || spec.secret) return;
    const current = (fields[key] || "").trim();
    const stored = (info.values?.[key] || "").trim();
    if (current === stored) return;
    const res = await setProvider(sel, { [key]: current }).catch(() => ({ ok: false }));
    if (!res.ok) return;
    await refreshProviders();
    opts?.onSaved?.();
    setFieldSaved(key);
    if (fieldSavedTimer.current) window.clearTimeout(fieldSavedTimer.current);
    fieldSavedTimer.current = window.setTimeout(() => setFieldSaved(null), 1400);
  };

  // Settings-only: forget the stored key; the card reverts to "Not set up".
  const removeKey = async () => {
    if (!sel) return;
    await removeProvider(sel).catch(() => {});
    setDrafts((d) => ({ ...d, [sel]: {} }));
    setKeylessOk((s) => {
      const next = new Set(s);
      next.delete(sel);
      return next;
    });
    await refreshProviders();
    opts?.onSaved?.();
    setSel(null);
    setVerify({ state: "idle" });
  };

  const statusFor = (p: ProviderInfo, o?: { lastUsed?: boolean }) => {
    if (p.auth === "oauth") {
      // The card keeps just the state — the account email truncated badly at card
      // width (owner-hit 2026-08-21); the detail pane shows who is signed in.
      if (p.signed_in)
        return <span className="block text-[12px] text-ok font-medium truncate">{t("provider.signed_in")}</span>;
      return <span className="block text-[12px] text-faint truncate">{t("provider.sign_in_with_plan")}</span>;
    }
    if (p.configured && p.needs_key && p.needs_signin) {
      // A key without the relay login: the very next request fails "not signed in", so
      // the card must say what is missing rather than "Connected" (audit 2026-09-10).
      return (
        <span className="block text-[12px] text-warnInk font-medium truncate">
          {t("provider.needs_sign_in")}
        </span>
      );
    }
    if (p.configured && p.needs_key) {
      const used = o?.lastUsed ? formatRelative(p.last_used_at, t, { style: "short" }) : "";
      return (
        <span className="block text-[12px] text-ok font-medium truncate">
          {t("provider.connected_ok")}{used ? <span className="text-muted font-normal">{t("provider.used_suffix", { time: used })}</span> : ""}
        </span>
      );
    }
    if (!p.needs_key)
      return (
        <span className="block text-[12px] text-faint truncate">
          {keylessOk.has(p.name) ? <span className="text-ok font-medium">{t("provider.running")}</span> : t("provider.no_key_needed")}
        </span>
      );
    return <span className="block text-[12px] text-faint truncate">{t("provider.not_set_up")}</span>;
  };

  return {
    providers,
    providersState,
    // Alphabetical by display title (owner ruling 2026-08-21: a curated order reads
    // as vendor bias). The old providerRank curation stays only as the tiebreaker
    // for identical titles.
    ordered: [...providers].sort(
      (a, b) =>
        a.title.localeCompare(b.title, undefined, { sensitivity: "base" }) ||
        providerRank(a.name) - providerRank(b.name),
    ),
    refreshProviders,
    refreshAll,
    sel,
    info,
    fields,
    setFieldValue: (key, value) => {
      setFields((cur) => ({ ...cur, [key]: value }));
      setDirty(true);
      setVerify({ state: "idle" });
      setInvalid((cur) => {
        if (!cur.has(key)) return cur;
        const next = new Set(cur);
        next.delete(key);
        return next;
      });
    },
    dirty,
    verify,
    showEndpoint,
    setShowEndpoint,
    keylessOk,
    credentialed,
    // The in-field saved state (§39): green border + pill INSIDE the key box — shown
    // for stored credentials and fresh test-passes alike; typing clears it.
    savedState: (credentialed && !dirty) || verify.state === "ok",
    // Only REQUIRED secrets gate the Test button — cloud providers (Bedrock, Vertex)
    // have optional key fields whose credentials may live in ~/.aws or ADC instead.
    secretFilled: (info?.fields || []).every(
      (f) => !f.secret || !f.required || (fields[f.key] || "").trim(),
    ),
    openProvider,
    backToGallery,
    runTestAndSave,
    removeKey,
    saveField,
    fieldSaved,
    invalid,
    cancelBackTimer: () => {
      if (backTimer.current) window.clearTimeout(backTimer.current);
    },
    statusFor,
  };
}

/** The gallery: one card per provider, each wearing its own state. */
/** OAuth provider pane (auth === "oauth"): browser sign-in instead of a key form.
 * Signin runs server-side in the background; this polls the status route until the
 * flow flips to signed-in or reports an error. Tokens never reach the GUI. */
function OAuthSignIn({ info, tp, onChanged }: { info: ProviderInfo; tp: string; onChanged: () => Promise<void> }) {
  const { t } = useTranslation();
  const [busy, setBusy] = useState(!!info.authorizing);
  const [error, setError] = useState<string | null>(info.last_error || null);
  const [reopenUrl, setReopenUrl] = useState<string | null>(null);
  const alive = useRef(true);
  useEffect(() => {
    alive.current = true; // StrictMode double-mount: the cleanup below must not stick
    return () => { alive.current = false; };
  }, []);

  const poll = async () => {
    for (let i = 0; i < 150 && alive.current; i++) {
      await new Promise((r) => setTimeout(r, 2000));
      const s = await codexAuthStatus().catch(() => null);
      if (!s) continue;
      if (s.authorize_url) setReopenUrl(s.authorize_url);
      if (s.signed_in || (!s.authorizing && s.last_error)) {
        if (alive.current) {
          setBusy(false);
          setError(s.last_error || null);
        }
        await onChanged();
        return;
      }
    }
    if (alive.current) setBusy(false);
  };

  const start = async () => {
    setBusy(true);
    setError(null);
    await codexSignin().catch(() => setError(t("provider.oauth_start_error")));
    void poll();
  };

  if (info.signed_in)
    return (
      <div className="mt-4">
        <div className="flex items-center gap-2.5 rounded-xl border border-okLine bg-okSoft px-3 py-2.5">
          <span className="text-[13px] text-ink min-w-0 flex-1 truncate" data-testid={`${tp}-oauth-account`}>
            {info.account ? t("provider.signed_in_as", { account: info.account }) : t("provider.signed_in")}
          </span>
          <button
            className="shrink-0 rounded-lg border border-line bg-panel px-3 py-1.5 text-[13px] text-ink hover:border-lineStrong"
            data-testid={`${tp}-oauth-signout`}
            onClick={async () => {
              await codexSignout().catch(() => {});
              await onChanged();
            }}
          >
            {t("provider.sign_out")}
          </button>
        </div>
        {info.last_error && (
          <p className="text-[12px] text-warnInk mt-2" data-testid={`${tp}-oauth-post-signin-error`}>
            {t("provider.oauth_post_signin_error", { error: info.last_error })}
          </p>
        )}
        <p className="text-[12px] text-faint mt-2">
          {t("provider.oauth_plan_note")}
        </p>
      </div>
    );

  return (
    <div className="mt-4">
      <button
        className="rounded-lg border border-accent bg-accent px-4 py-2 text-[13px] font-medium text-white hover:brightness-105 disabled:opacity-40"
        onClick={() => void start()}
        disabled={busy}
        data-testid={`${tp}-oauth-signin`}
      >
        {busy ? t("provider.oauth_waiting") : t("provider.sign_in_chatgpt")}
      </button>
      {busy && (
        <p className="text-[12px] text-faint mt-2">
          {t("provider.oauth_finish_browser")}
          {reopenUrl && (
            <>
              {" "}
              <button
                className="text-muted underline decoration-line underline-offset-2 hover:text-ink"
                onClick={() => openExternal(reopenUrl)}
              >
                {t("provider.oauth_reopen")}
              </button>
            </>
          )}
        </p>
      )}
      <div className="mt-2 min-h-[19px] text-[13px]">
        {error && <span className="text-warnInk">{error}</span>}
      </div>
    </div>
  );
}

export function ProviderCards({
  ps,
  tp,
  gridClass = "grid grid-cols-2 gap-2.5",
  lastUsed = false,
}: {
  ps: ProviderSetupState;
  tp: string; // testid prefix ("ob" onboarding, "set" settings)
  gridClass?: string;
  lastUsed?: boolean;
}) {
  // Titles pass through t(): brand names have no word-table entry and render as-is;
  // the generic "Custom endpoint" (and nothing else today) picks up its translation.
  const { t } = useTranslation();
  const card =
    "flex items-center gap-2.5 rounded-xl border border-line bg-panel px-3 py-2.5 text-left hover:border-lineStrong transition-colors";
  // While the list is on its way, or when it could not be read, say that instead of showing
  // an empty grid (upstream T3-2).
  if (ps.providersState === "loading" && ps.providers.length === 0) {
    return (
      <p className="text-meta text-faint mb-6" data-testid="provider-loading">
        {t("manage.providers_loading")}
      </p>
    );
  }
  if (ps.providersState === "failed" && ps.providers.length === 0) {
    return (
      <p className="text-meta text-danger mb-6" data-testid="provider-load-failed">
        {t("manage.providers_failed")}{" "}
        <button className="underline" data-testid="provider-load-retry" onClick={() => void ps.refreshProviders()}>
          {t("manage.providers_retry")}
        </button>
      </p>
    );
  }
  return (
    <div className={gridClass}>
      {ps.ordered.map((p) => (
        <button
          key={p.name}
          className={card}
          data-testid={`${tp}-provider-${p.name}`}
          onClick={() => ps.openProvider(p.name)}
        >
          <ProviderMark name={p.name} title={t(p.title)} />
          <span className="min-w-0 flex-1">
            <span className="block text-[13px] font-semibold leading-tight truncate">{t(p.title)}</span>
            {ps.statusFor(p, { lastUsed })}
          </span>
          <span className="text-faint text-[14px]">›</span>
        </button>
      ))}
    </div>
  );
}

/** One provider's key form: crumb, brand head, fields (endpoint behind a quiet
 * disclosure), in-field saved pill, Test/Detect, key help, fixed error line.
 * `footer` renders after the error line (Settings adds "Remove key…" there). */
export function ProviderForm({
  ps,
  tp,
  footer,
}: {
  ps: ProviderSetupState;
  tp: string;
  footer?: ReactNode;
}) {
  const { t } = useTranslation();
  const { info, sel } = ps;
  const label = "block text-[12px] text-muted mt-3 mb-1";
  const input =
    "w-full px-3 py-2 rounded-lg border bg-panel text-[13px] outline-none focus:border-accent";
  const fieldsAll = info?.fields || [];
  const keyed = fieldsAll.some((x) => x.secret);
  // An optional, vendor-prefilled endpoint (NVIDIA's relay, the OpenAI-compat vendors) hides
  // behind the quiet "Custom endpoint" disclosure below — most people never touch it. A
  // REQUIRED base_url with no default (the "Custom endpoint" provider itself: there is no
  // vendor default to prefill) is the one field the person came here to fill in, so it stays
  // inline with the rest instead of hiding behind a disclosure named after itself.
  const collapsibleEndpoint = keyed
    ? fieldsAll.find((f) => f.key === "base_url" && !f.required)
    : undefined;
  // Cloud providers declare a segmented auth-method choice; the selected method's
  // credential fields render inside a panel with its own Test & save footer.
  const choice = fieldsAll.find((f) => f.choices && f.choices.length);
  const method = choice ? ps.fields[choice.key] || choice.default || "" : "";
  const selected = choice?.choices?.find((c) => c.value === method);
  const methodFields = choice
    ? fieldsAll.filter(
        (f) =>
          f.show_when &&
          Object.entries(f.show_when).every(([k, v]) => (ps.fields[k] || "") === v),
      )
    : [];
  // Without a choice control, Test lives next to the required secret (the API key), or
  // the first field for keyless providers (Ollama's Detect). The gateway keeps Test on
  // its sign-in card; its optional display-name field is only a blur-saved label.
  const requiredSecret = fieldsAll.find((x) => x.secret && x.required);
  const testKey =
    sel === GATEWAY_PROVIDER
      ? undefined
      : requiredSecret
        ? requiredSecret.key
        : fieldsAll[0]?.key;
  // The command chip copies silently otherwise — the clipboard changed but nothing on
  // screen said so (owner-hit 2026-10-14).
  const [copied, setCopied] = useState(false);
  const copiedTimer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (copiedTimer.current) window.clearTimeout(copiedTimer.current);
    },
    [],
  );
  const copyCommand = async (text: string) => {
    try {
      await navigator.clipboard.writeText(text);
    } catch {
      return; // no clipboard access: claim nothing
    }
    setCopied(true);
    if (copiedTimer.current) window.clearTimeout(copiedTimer.current);
    copiedTimer.current = window.setTimeout(() => setCopied(false), 1600);
  };
  // A Test click that found required fields empty puts the caret in the first of them.
  const firstInvalid = fieldsAll.find((f) => ps.invalid.has(f.key))?.key;
  useEffect(() => {
    if (!firstInvalid) return;
    document.querySelector<HTMLInputElement>(`[data-testid="${tp}-field-${firstInvalid}"]`)?.focus();
  }, [firstInvalid, tp]);
  if (!sel) return null;


  // Gemini takes two credentials, so its pane shows the sign-in card ABOVE the ordinary
  // key field rather than instead of it: the company relay needs a login to know who is
  // calling (and which quota to count against), and Google needs the person's own key.
  // Order matters — signing in is step 1, and the card names step 2.
  const relayCard =
    sel === RELAY_PROVIDER ? (
      <div className="mt-3 mb-1">
        <RelaySignIn tp={tp} onChanged={ps.refreshAll} keyState={`${info?.configured}:${info?.key_set_at || ""}`} />
      </div>
    ) : null;

  // The gateway's address is baked into the app and the login is the whole credential.
  // Sign-in and Test live on this card; the optional display-name field below it only
  // controls the person's label in Cloudflare User Insights.
  const gatewayCard =
    sel === GATEWAY_PROVIDER ? (
      <div className="mt-3 mb-1">
        <GatewaySignIn tp={tp} onChanged={ps.refreshAll} />
      </div>
    ) : null;

  const fieldRow = (f: ProviderFieldT, testable: boolean) => (
    <div key={f.key}>
      <label className={label}>{t(f.label)}</label>
      <div className="flex gap-2">
        <div className="relative flex-1 min-w-0">
          <input
            className={
              input +
              (ps.invalid.has(f.key)
                ? " border-danger"
                : ps.savedState && testable
                  ? " border-ok pr-32"
                  : " border-line")
            }
            aria-invalid={ps.invalid.has(f.key) || undefined}
            type={f.secret ? "password" : "text"}
            placeholder={f.secret && ps.credentialed && !ps.dirty ? "••••••••" : f.placeholder && t(f.placeholder)}
            value={ps.fields[f.key] || ""}
            data-testid={`${tp}-field-${f.key}`}
            onChange={(e) => ps.setFieldValue(f.key, e.target.value)}
            onBlur={f.secret ? undefined : () => void ps.saveField(f.key)}
          />
          {ps.fieldSaved === f.key && (
            <span
              className="absolute right-2 top-1/2 -translate-y-1/2 text-[11px] font-medium text-ok bg-okSoft rounded-full px-2 py-0.5 pointer-events-none"
              data-testid={`${tp}-field-saved-${f.key}`}
            >
              {t("provider.saved_pill")}
            </span>
          )}
          {/* §39: state lives IN the field — no status lines below. */}
          {ps.savedState && testable && (
            <span
              className="absolute right-2 top-1/2 -translate-y-1/2 text-[11px] font-medium text-ok bg-okSoft rounded-full px-2 py-0.5 pointer-events-none"
              data-testid={`${tp}-saved-pill`}
            >
              {info?.needs_key ? t("provider.tested_saved_pill") : t("provider.detected_pill")}
            </span>
          )}
        </div>
        {testable && (
          <button
            className={BTN_BORDERED + " font-medium"}
            onClick={() => ps.runTestAndSave()}
            disabled={ps.verify.state === "testing" || (!ps.secretFilled && !ps.credentialed)}
            data-testid={`${tp}-test`}
          >
            {ps.verify.state === "testing" ? "…" : info?.needs_key ? t("provider.test_btn") : t("provider.detect_btn")}
          </button>
        )}
      </div>
      {f.help && <p className="text-[12px] text-faint mt-1">{t(f.help)}</p>}
    </div>
  );

  return (
    <div>
      <BackLink onClick={ps.backToGallery} data-testid={`${tp}-back`}>
        {t("provider.all_providers")}
      </BackLink>
      <div className="flex items-center gap-3 mt-3 mb-1">
        <ProviderMark name={info?.name || ""} title={info?.title ? t(info.title) : ""} size={36} />
        <span className="min-w-0">
          <span className="block text-[14px] font-semibold leading-tight">{info?.title ? t(info.title) : null}</span>
          {info ? ps.statusFor(info) : null}
        </span>
      </div>
      {info?.blurb && <p className="text-[12px] text-faint mt-1">{t(info.blurb)}</p>}

      {info?.auth === "oauth" && <OAuthSignIn info={info} tp={tp} onChanged={ps.refreshAll} />}

      {relayCard}

      {gatewayCard}

      {fieldsAll
        .filter(
          (f) =>
            !f.show_when &&
            !(f.choices && f.choices.length) &&
            f !== collapsibleEndpoint,
        )
        .map((f) => fieldRow(f, !choice && f.key === testKey))}

      {/* Auth-method segmented control + the selected method's panel (owner call
          2026-07-26): one joined track, then a soft inset card holding only that
          method's description, fields, and its own Test & save footer. */}
      {choice && (
        <div>
          <label className={label}>{t(choice.label)}</label>
          <div
            className="inline-flex gap-0.5 rounded-[10px] border border-line bg-line/40 p-[3px]"
            role="radiogroup"
            aria-label={t(choice.label)}
          >
            {(choice.choices || []).map((c) => {
              const active = method === c.value;
              return (
                <button
                  key={c.value}
                  role="radio"
                  aria-checked={active}
                  className={
                    "flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-[13px] whitespace-nowrap transition-colors " +
                    (active
                      ? "bg-panel text-ink font-medium shadow-sm ring-1 ring-line"
                      : "text-muted hover:text-ink")
                  }
                  data-testid={`${tp}-choice-${choice.key}-${c.value}`}
                  onClick={() => ps.setFieldValue(choice.key, c.value)}
                >
                  {t(c.label)}
                  {c.tag && (
                    <span className="text-[9.5px] font-semibold uppercase tracking-wide text-accent bg-accentSoft rounded-full px-1.5 py-px">
                      {t(c.tag)}
                    </span>
                  )}
                </button>
              );
            })}
          </div>

          <div className="mt-2.5 rounded-xl border border-line bg-paper/60 px-4 pb-3.5 pt-3">
            {selected?.desc && <p className="text-[12px] text-muted">{t(selected.desc)}</p>}
            {selected?.command && (
              <button
                className="mt-2.5 inline-flex items-center gap-2 rounded-lg border border-line bg-panel px-2.5 py-1.5 text-[12px] font-mono text-ink hover:border-lineStrong"
                onClick={() => void copyCommand(selected.command || "")}
                title={t("provider.copy_command")}
                data-testid={`${tp}-cmd-copy`}
              >
                {selected.command}
                {copied ? (
                  <span
                    className="font-sans text-[11px] font-medium text-ok"
                    role="status"
                    data-testid={`${tp}-cmd-copied`}
                  >
                    ✓ {t("provider.copied_command")}
                  </span>
                ) : (
                  <span className="font-sans text-[11px] text-faint">⧉</span>
                )}
              </button>
            )}
            {methodFields.map((f) => fieldRow(f, false))}
            <div className="mt-3.5 flex items-center justify-between gap-3 border-t border-line pt-3">
              {ps.savedState ? (
                <span className="text-[12px] font-medium text-ok" data-testid={`${tp}-saved-pill`}>
                  {t("provider.tested_saved_pill")}
                </span>
              ) : ps.verify.state === "error" ? (
                // The failure sits beside the button that produced it, not in a line
                // below the card where it read as part of the page.
                <span
                  className="text-[12px] font-medium text-danger"
                  role="alert"
                  data-testid={`${tp}-verify-error`}
                >
                  {ps.verify.msg}
                </span>
              ) : (
                <span className="text-[12px] text-faint">{t("provider.test_save_hint")}</span>
              )}
              <button
                className="shrink-0 rounded-lg border border-accent bg-accent px-4 py-1.5 text-[13px] font-medium text-white hover:brightness-105 disabled:opacity-40"
                onClick={() => ps.runTestAndSave()}
                disabled={ps.verify.state === "testing"}
                data-testid={`${tp}-test`}
              >
                {ps.verify.state === "testing" ? t("provider.testing_btn") : t("provider.test_save_btn")}
              </button>
            </div>
          </div>
        </div>
      )}

      {info?.needs_key && KEY_HELP[sel] && (
        <p className="text-[12px] text-faint mt-2">
          {t("provider.no_key_yet")}{" "}
          <button
            className="text-muted underline decoration-line underline-offset-2 hover:text-ink"
            onClick={() => openExternal(KEY_HELP[sel].url)}
          >
            {t("provider.create_key_at", { label: KEY_HELP[sel].label })} ↗
          </button>{" "}
          {t("provider.takes_a_minute")}
        </p>
      )}
      {info && !info.needs_key && info.auth !== "oauth" && (
        <p className="text-[12px] text-faint mt-2">
          {t("provider.no_key_needed_desc")}{" "}
          <button
            className="text-muted underline decoration-line underline-offset-2 hover:text-ink"
            onClick={() => openExternal("https://ollama.com/download")}
          >
            {t("provider.install_ollama")} ↗
          </button>
        </p>
      )}

      {/* Custom endpoint (keyed providers with an optional, vendor-prefilled base_url): a
          quiet disclosure BELOW the key help, with enough separation to read as its own
          advanced row — no explainer copy (owner calls 2026-07-18 + 2026-07-19). A REQUIRED
          base_url (the "Custom endpoint" provider) already rendered inline above and has no
          `collapsibleEndpoint` match, so this block is a no-op for it. */}
      {collapsibleEndpoint &&
        (!ps.showEndpoint ? (
          <button
            className="block self-start text-[13px] text-muted hover:text-ink mt-4"
            onClick={() => ps.setShowEndpoint(true)}
            data-testid={`${tp}-endpoint-link`}
          >
            {t("provider.custom_endpoint")} ⌄
          </button>
        ) : (
          <div className="mt-4">
            <label className={label}>{t(collapsibleEndpoint.label)}</label>
            <div className="relative">
              <input
                className={input + " border-line"}
                type="text"
                placeholder={collapsibleEndpoint.placeholder && t(collapsibleEndpoint.placeholder)}
                value={ps.fields[collapsibleEndpoint.key] || ""}
                data-testid={`${tp}-field-${collapsibleEndpoint.key}`}
                onChange={(e) => ps.setFieldValue(collapsibleEndpoint.key, e.target.value)}
                onBlur={() => void ps.saveField(collapsibleEndpoint.key)}
              />
              {ps.fieldSaved === collapsibleEndpoint.key && (
                <span
                  className="absolute right-2 top-1/2 -translate-y-1/2 text-[11px] font-medium text-ok bg-okSoft rounded-full px-2 py-0.5 pointer-events-none"
                  data-testid={`${tp}-field-saved-${collapsibleEndpoint.key}`}
                >
                  {t("provider.saved_pill")}
                </span>
              )}
            </div>
            {collapsibleEndpoint.help && (
              <p className="text-[12px] text-faint mt-1">{t(collapsibleEndpoint.help)}</p>
            )}
          </div>
        ))}

      {/* Error line: fixed height so failures never reflow the form. */}
      <div className="mt-3 min-h-[19px] text-[13px]">
        {ps.verify.state === "error" && !choice && (
          <span className="text-warnInk" role="alert" data-testid={`${tp}-verify-error`}>
            {ps.verify.msg}
          </span>
        )}
      </div>
      {info?.auth === "oauth" ? null : footer}
    </div>
  );
}
