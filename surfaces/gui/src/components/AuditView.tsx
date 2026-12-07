import { useEffect, useState } from "react";
import { useTranslation } from "react-i18next";
import { getAudit, type AuditEvent } from "../api";
import { BTN_ACCENT } from "./buttons";
import { PanelHead } from "./IntegrationsView";
import { UsagePage } from "./UsagePage";

// Activity — connector/browser tool history, restructured onto the IntegrationsView page shell
// (centered panel + PanelHead + cards), replacing the legacy `page-view` layout. Read-only:
// filterable, with sanitized arguments.
const CARD = "rounded-xl2 border border-line bg-panel";
const INPUT = "px-3 py-1.5 rounded-lg border border-line bg-paper text-[13px] text-ink outline-none focus:border-accent";

// Phase 3 (OB-8): the page gains a tab bar, Log | Usage. A call filter always opens the Log.
export function AuditView({ callId, initialTab = "log", onOpenTurn, onOpenPersona }: {
  callId?: string;
  initialTab?: "log" | "usage";
  onOpenTurn?: (sessionId: string, turnId: string) => void;
  onOpenPersona?: (personaId: string) => void;
} = {}) {
  const { t } = useTranslation();
  const [tab, setTab] = useState<"log" | "usage">(callId ? "log" : initialTab);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [sessionFilter, setSessionFilter] = useState("");
  const [connectorFilter, setConnectorFilter] = useState("");
  const [toolFilter, setToolFilter] = useState("");
  // OPE-238: opened from the end-of-turn summary's "audit log" link — one tool call's events.
  const [callFilter, setCallFilter] = useState(callId ?? "");
  // A failed fetch is not the same as "no events" — keep it distinct so the user gets
  // a retry instead of a silent (and misleading) empty state.
  const [loadFailed, setLoadFailed] = useState(false);

  const refresh = (call: string = callFilter) =>
    getAudit({
      call_id: call.trim() || undefined,
      limit: 150,
      session_id: sessionFilter.trim() || undefined,
      connector: connectorFilter.trim() || undefined,
      tool: toolFilter.trim() || undefined,
    })
      .then((evs) => {
        setEvents(evs);
        setLoadFailed(false);
      })
      .catch(() => setLoadFailed(true));

  useEffect(() => {
    refresh();
  }, []);

  useEffect(() => {
    setCallFilter(callId ?? "");
    if (callId !== undefined) {
      refresh(callId);
      setTab("log");
    }
  }, [callId]);

  return (
    <main className="flex-1 min-w-0 flex bg-paper">
      <div className="flex-1 min-w-0 overflow-y-auto hairline-scroll">
        <div className="max-w-4xl mx-auto px-7 py-6">
          <PanelHead
            title={t("audit.title")}
            sub={tab === "usage" ? t("p3.usage.sub") : t("audit.sub")}
          />

          <div className="p3-tabs mb-4" role="tablist" data-testid="activity-tabs">
            <button role="tab" aria-selected={tab === "log"} data-testid="activity-tab-log" onClick={() => setTab("log")}>
              {t("p3.usage.tab_log")}
            </button>
            <button role="tab" aria-selected={tab === "usage"} data-testid="activity-tab-usage" onClick={() => setTab("usage")}>
              {t("p3.usage.tab_usage")}
            </button>
          </div>
          {tab === "usage" ? <UsagePage onOpenTurn={onOpenTurn} onOpenPersona={onOpenPersona} /> : (<>

          <div className="flex items-center gap-2 flex-wrap mb-4">
            <input className={INPUT} placeholder={t("audit.placeholder_session")} value={sessionFilter} onChange={(e) => setSessionFilter(e.target.value)} />
            <input className={INPUT} placeholder={t("audit.placeholder_connector")} value={connectorFilter} onChange={(e) => setConnectorFilter(e.target.value)} />
            <input className={INPUT} placeholder={t("audit.placeholder_tool")} value={toolFilter} onChange={(e) => setToolFilter(e.target.value)} />
            <button className={BTN_ACCENT} onClick={() => refresh()}>
              {t("audit.filter")}
            </button>
          </div>
          {callFilter && (
            <div className="flex items-center gap-2 mb-4 text-[13px] text-muted" data-testid="audit-call-filter">
              <span>{t("audit.call_filter", { id: callFilter })}</span>
              <button
                className="text-accent hover:underline cursor-pointer"
                data-testid="audit-call-filter-clear"
                onClick={() => {
                  setCallFilter("");
                  refresh("");
                }}
              >
                {t("audit.call_filter_clear")}
              </button>
            </div>
          )}

          {loadFailed ? (
            <div className={CARD + " p-4 text-[13px] text-muted"}>
              <div>{t("audit.load_failed")}</div>
              <button className={BTN_ACCENT + " mt-3"} onClick={() => refresh()} data-testid="audit-retry">
                {t("common.retry")}
              </button>
            </div>
          ) : events.length === 0 ? (
            <div className={CARD + " p-4 text-[13px] text-muted"}>{t("audit.no_events")}</div>
          ) : (
            <div className="space-y-2">
              {events.map((ev) => (
                <AuditRow ev={ev} key={ev.id} />
              ))}
            </div>
          )}
          </>)}
        </div>
      </div>
    </main>
  );
}

function AuditRow({ ev }: { ev: AuditEvent }) {
  const { t } = useTranslation();
  return (
    <div className={CARD + " p-3.5"}>
      <div className="flex items-center gap-2 flex-wrap">
        <span className="font-mono text-[13px] font-medium text-ink">{ev.tool}</span>
        <span className="text-[12px] text-faint">
          {ev.connector || t("audit.fallback_tool")} · {ev.stage || ev.status || t("audit.fallback_event")} · {ev.timestamp}
        </span>
      </div>
      <div className="text-[12px] text-muted mt-0.5">
        {t("audit.session")} {ev.session_id || "-"} {ev.approval ? `· ${ev.approval}` : ""} {ev.status ? `· ${ev.status}` : ""}
      </div>
      {ev.resource && <div className="text-[12px] text-faint mt-0.5">{t("audit.resource", { value: ev.resource })}</div>}
      {ev.args && Object.keys(ev.args).length > 0 && (
        <div className="font-mono text-[12px] text-muted mt-1.5 break-words">{formatAuditArgs(ev.args)}</div>
      )}
      {(ev.reason || ev.result_preview) && (
        <div className="text-[12px] text-faint mt-1">{ev.reason || ev.result_preview}</div>
      )}
    </div>
  );
}

function formatAuditArgs(args: Record<string, any>) {
  return Object.entries(args)
    .map(([k, v]) => `${k}=${typeof v === "string" ? v : JSON.stringify(v)}`)
    .join("  ");
}
