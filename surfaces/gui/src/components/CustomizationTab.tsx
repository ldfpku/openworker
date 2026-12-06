import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  clearWebSearchKey,
  getWebSearch,
  setFetchViaProvider,
  setWebSearchKey,
  setWebSearchProvider,
  type WebSearchInfo,
  type WebSearchProviderInfo,
  type WebSearchResult,
} from "../api";
import { openExternal } from "../tauri";
import { PanelHead } from "./IntegrationsView";
import { Toggle } from "./Toggle";

// Settings > Customize: the services smjworker uses behind its tools. Today one section,
// Web search: the provider behind `web_search` as radio rows with a key per service (kept in
// the machine's secret store; "Test and save" runs one search first), and the "Fetch pages
// through the search service" switch for `web_fetch` (Tavily only).

const CARD = "rounded-xl2 border border-line bg-panel";
const FIELD_LABEL = "text-[13px] font-medium text-ink";
const INPUT =
  "flex-1 min-w-0 px-3 py-1.5 rounded-lg border border-line bg-paper text-[13px] text-ink outline-none focus:border-accent";
const BTN_BORDERED =
  "text-[13px] px-3 py-1.5 rounded-lg border border-line bg-paper hover:border-lineStrong shrink-0 disabled:opacity-40";
const GHOST =
  "text-[12px] text-muted hover:text-ink hover:bg-paper px-2 py-1 rounded-md shrink-0 disabled:opacity-40";
const PILL = "text-[11px] font-medium px-2 py-0.5 rounded-full bg-okSoft text-ok shrink-0";

export function CustomizationTab() {
  const { t } = useTranslation();
  const [info, setInfo] = useState<WebSearchInfo | null>(null);
  const [loadError, setLoadError] = useState("");
  // The provider whose inline key row is open (one at a time), its draft and its state.
  const [open, setOpen] = useState<string | null>(null);
  const [draft, setDraft] = useState("");
  const [busy, setBusy] = useState(false);
  // One message at a time, under the row it belongs to: `{name, text}`.
  const [error, setError] = useState<{ name: string; text: string } | null>(null);

  useEffect(() => {
    let alive = true;
    getWebSearch()
      .then((got) => {
        if (alive) setInfo(got);
      })
      .catch(() => {
        if (alive) setLoadError(t("customization.websearch.load_failed"));
      });
    return () => {
      alive = false;
    };
  }, [t]);

  // Every mutation answers with the whole section, so the page reflects the server's view
  // (a removed key may move the active provider back to the keyless default).
  const apply = (got: WebSearchResult, name: string) => {
    if (got.ok && got.providers) {
      setInfo({ provider: got.provider!, fetch_via_provider: !!got.fetch_via_provider, providers: got.providers });
      setError(null);
      return true;
    }
    setError({ name, text: got.error || t("customization.websearch.failed") });
    return false;
  };

  const choose = async (p: WebSearchProviderInfo) => {
    if (!info || p.name === info.provider) return;
    apply(await setWebSearchProvider(p.name), p.name);
  };

  const openKeyRow = (name: string) => {
    setOpen(name);
    setDraft("");
    setError(null);
  };

  const saveKey = async (p: WebSearchProviderInfo) => {
    const key = draft.trim();
    if (!key || busy) return;
    setBusy(true);
    try {
      if (apply(await setWebSearchKey(p.name, key), p.name)) {
        setOpen(null);
        setDraft("");
      }
    } catch {
      setError({ name: p.name, text: t("customization.websearch.failed") });
    } finally {
      setBusy(false);
    }
  };

  const removeKey = async (p: WebSearchProviderInfo) => {
    if (busy) return;
    setBusy(true);
    try {
      if (apply(await clearWebSearchKey(p.name), p.name)) {
        setOpen(null);
        setDraft("");
      }
    } catch {
      setError({ name: p.name, text: t("customization.websearch.failed") });
    } finally {
      setBusy(false);
    }
  };

  const flipFetch = async (next: boolean) => {
    if (!info) return;
    setInfo({ ...info, fetch_via_provider: next }); // optimistic; the reply settles it
    try {
      apply(await setFetchViaProvider(next), "fetch");
    } catch {
      setInfo(info);
      setError({ name: "fetch", text: t("customization.websearch.failed") });
    }
  };

  const statusLine = (p: WebSearchProviderInfo): string => {
    if (p.key_source === "store") return t("customization.websearch.key_saved");
    if (p.key_source === "env") return t("customization.websearch.key_env", { var: p.key_env || "" });
    return p.name === "duckduckgo" ? t("customization.websearch.status_duckduckgo") : "";
  };

  const active = info?.providers.find((p) => p.name === info.provider) ?? null;
  const fetchOffered = !!active?.supports_fetch;
  const fetchService = fetchOffered && active ? active.display_name : t("customization.fetch.service_generic");

  return (
    <section data-testid="customization-tab">
      <PanelHead title={t("customization.title")} sub={t("customization.lead")} />

      <div className={FIELD_LABEL}>{t("customization.websearch.title")}</div>
      <p className="text-[12px] text-muted mt-0.5 mb-3 leading-relaxed">{t("customization.websearch.desc")}</p>

      {loadError ? (
        <div className="text-[13px] text-danger" data-testid="websearch-load-error">
          {loadError}
        </div>
      ) : !info ? null : (
        <>
          <div
            className={CARD + " divide-y divide-line"}
            role="radiogroup"
            aria-label={t("customization.websearch.title")}
            data-testid="websearch-providers"
          >
            {info.providers.map((p) => {
              const isActive = p.name === info.provider;
              const takesKey = p.key_mode !== "none";
              // A service that needs a key cannot be chosen until one is at hand (store or
              // environment); the footnote under the card says so.
              const selectable = isActive || p.key_mode !== "required" || p.has_key;
              const status = statusLine(p);
              const isOpen = open === p.name;
              const rowError = error && error.name === p.name ? error.text : "";
              return (
                <div key={p.name} className="px-4 py-2.5" data-testid={`websearch-row-${p.name}`}>
                  <div className="flex items-center gap-3">
                    <label className={"flex items-center gap-3 flex-1 min-w-0 " + (selectable ? "cursor-pointer" : "")}>
                      <input
                        type="radio"
                        name="websearch-provider"
                        className={selectable ? "" : "opacity-50"}
                        checked={isActive}
                        disabled={!selectable}
                        onChange={() => void choose(p)}
                        data-testid={`websearch-radio-${p.name}`}
                      />
                      <span className="flex-1 min-w-0">
                        <span className={"block text-[13px] font-medium " + (selectable ? "text-ink" : "text-ink/60")}>
                          {p.display_name}
                        </span>
                        {status ? (
                          <span className="block text-[12px] text-muted" data-testid={`websearch-status-${p.name}`}>
                            {status}
                          </span>
                        ) : null}
                      </span>
                    </label>
                    {isActive ? (
                      <span className={PILL} data-testid={`websearch-in-use-${p.name}`}>
                        {t("customization.websearch.in_use")}
                      </span>
                    ) : null}
                    {takesKey ? (
                      isOpen ? (
                        <button type="button" className={GHOST} onClick={() => setOpen(null)} data-testid="websearch-key-cancel">
                          {t("customization.websearch.cancel")}
                        </button>
                      ) : (
                        <button
                          type="button"
                          className={GHOST}
                          onClick={() => openKeyRow(p.name)}
                          data-testid={`websearch-key-button-${p.name}`}
                        >
                          {p.has_key ? t("customization.websearch.update_key") : t("customization.websearch.add_key")}
                        </button>
                      )
                    ) : null}
                  </div>
                  {isOpen ? (
                    <div className="mt-2 pl-7 flex items-center gap-2 flex-wrap" data-testid={`websearch-key-row-${p.name}`}>
                      <input
                        type="password"
                        className={INPUT}
                        placeholder={t("customization.websearch.key_placeholder", { name: p.display_name })}
                        value={draft}
                        autoFocus
                        spellCheck={false}
                        onChange={(e) => setDraft(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.key === "Enter") void saveKey(p);
                        }}
                        data-testid="websearch-key-input"
                      />
                      <button
                        type="button"
                        className={BTN_BORDERED}
                        disabled={busy || !draft.trim()}
                        onClick={() => void saveKey(p)}
                        data-testid="websearch-key-save"
                      >
                        {busy ? t("customization.websearch.testing") : t("customization.websearch.test_and_save")}
                      </button>
                      <span className="text-[12px] text-faint">
                        {t("customization.websearch.checked_hint")}{" "}
                        {p.key_url ? (
                          <button
                            type="button"
                            className="text-accent hover:underline"
                            onClick={() => openExternal(p.key_url)}
                            data-testid={`websearch-key-url-${p.name}`}
                          >
                            {t("customization.websearch.get_key")}
                          </button>
                        ) : null}
                      </span>
                      {p.key_source === "store" ? (
                        <button
                          type="button"
                          className={GHOST + " ml-auto"}
                          disabled={busy}
                          onClick={() => void removeKey(p)}
                          data-testid="websearch-key-remove"
                        >
                          {t("customization.websearch.remove_key")}
                        </button>
                      ) : null}
                    </div>
                  ) : null}
                  {rowError ? (
                    <div className="mt-1.5 pl-7 text-[12px] text-danger" data-testid="websearch-error">
                      {rowError}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
          <p className="text-[12px] text-faint mt-2.5">{t("customization.websearch.footnote")}</p>

          <div className={CARD + " mt-3.5 px-4 py-3 flex items-start gap-3"} data-testid="websearch-fetch-card">
            <div className="flex-1 min-w-0">
              <div className="text-[13px] font-medium text-ink">{t("customization.fetch.title")}</div>
              <div className="text-[12px] text-muted leading-relaxed">
                {t("customization.fetch.desc", { service: fetchService })}
              </div>
              {!fetchOffered ? (
                <div className="text-[12px] text-faint mt-1" data-testid="websearch-fetch-note">
                  {t("customization.fetch.unsupported", { service: active?.display_name ?? info.provider })}
                </div>
              ) : null}
              {error && error.name === "fetch" ? (
                <div className="mt-1.5 text-[12px] text-danger" data-testid="websearch-error">
                  {error.text}
                </div>
              ) : null}
            </div>
            <span data-testid="websearch-fetch-toggle">
              <Toggle
                checked={fetchOffered && info.fetch_via_provider}
                disabled={!fetchOffered}
                onChange={(next) => void flipFetch(next)}
                title={t("customization.fetch.title")}
              />
            </span>
          </div>
        </>
      )}
    </section>
  );
}
