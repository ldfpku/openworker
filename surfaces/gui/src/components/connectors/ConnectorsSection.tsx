import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import {
  CLOUD_CHANGED,
  CONNECT_STARTED,
  disconnectConnector,
  getCloudStatus,
  getConnectors,
  getMcpServers,
  getSlackStatus,
  type CloudStatus,
  type Connector,
  type McpServer,
  type SlackStatus,
} from "../../api";
import { McpServerDetail } from "./CustomMcp";
import { BackLink } from "../BackLink";
import { ConnectorBadge } from "../../connectors/ConnectorIcon";
import {
  AllowlistBlock,
  ConnectorTools,
  DmHowItWorks,
  DmRouteBlock,
  ListeningSessionsBlock,
  TelegramApprovalOwnersBlock,
  UnauthorizedBlock,
} from "../ManageTabs";
import { AccountsDetail } from "./AccountsDetail";
import { AddConnectionModal } from "./AddConnectionModal";
import { AvailableDetail } from "./AvailableDetail";
import { CalendarDetail } from "./CalendarDetail";
import { ConnectorsList } from "./ConnectorsList";
import { GithubDetail } from "./GithubDetail";
import { GmailDetail } from "./GmailDetail";
import { HubSpotDetail } from "./HubSpotDetail";
import { SlackDetail } from "./SlackDetail";
import { GRP } from "./ui";
import { BTN_BORDERED_SM } from "../buttons";

// Connectors surface = LIST ⇄ per-connector DETAIL SUBPAGE (UX-DECISIONS §21). The
// Integrations sub-nav never grows per-connector items; detail pages live behind a
// `‹ Connectors` breadcrumb. Connectors without a bespoke page get GenericDetail so
// every connected row navigates from day one.

export interface DetailProps {
  c: Connector;
  cloud: CloudStatus | null;
  slack: SlackStatus | null; // live Slack health (relay/sign-in/tokens); null elsewhere
  onChanged: () => void;
}

// Bespoke pages register here; everything else gets GenericDetail below.
const DETAIL_PAGES: Record<string, (p: DetailProps) => JSX.Element> = {
  slack: (p) => <SlackDetail {...p} />,
  gmail: (p) => <GmailDetail {...p} />,
  google_calendar: (p) => <CalendarDetail {...p} />,
  hubspot: (p) => <HubSpotDetail {...p} />,
  github: (p) => <GithubDetail {...p} />,
  // Generic multi-account connectors (accounts.py layer) share one page.
  notion: (p) => <AccountsDetail {...p} />,
  attio: (p) => <AccountsDetail {...p} />,
  posthog: (p) => <AccountsDetail {...p} />,
  mixpanel: (p) => <AccountsDetail {...p} />,
  amplitude: (p) => <AccountsDetail {...p} />,
  apollo: (p) => <AccountsDetail {...p} />,
  hunter: (p) => <AccountsDetail {...p} />,
};

// A managed connect finishes in the system browser. Once one starts (CONNECT_STARTED),
// the page watches that connector closely — every 0.5s for the first 20s, then every 2s,
// about 2 min in all (the cadence of `waitForCloudSignIn`) — and stops the moment its
// accounts change, so a new account shows up as soon as the consent lands instead of on
// the next 5s tick.
export const CONNECT_WATCH_FAST_POLLS = 40;
export const CONNECT_WATCH_MAX_POLLS = 90;

/** What a finished connect changes on a connector: connected, and the set of accounts
 *  (accounts layer, Gmail/Calendar), portals (HubSpot) or workspaces (Slack). */
function connectSignature(c: Connector | undefined): string {
  if (!c) return "";
  const ids = (xs: unknown) =>
    (Array.isArray(xs) ? xs : [])
      .map((x) => {
        const r = (x ?? {}) as Record<string, unknown>;
        return String(r.account_id ?? r.email ?? r.portal_id ?? r.team_id ?? r.id ?? JSON.stringify(r));
      })
      .sort()
      .join(",");
  return [c.connected ? 1 : 0, ids(c.accounts), ids(c.portals), ids(c.workspaces)].join("|");
}

export function ConnectorsSection() {
  const { t } = useTranslation();
  const [detail, setDetail] = useState<string | null>(null);
  const [connectors, setConnectors] = useState<Connector[]>([]);
  const [mcpServers, setMcpServers] = useState<McpServer[]>([]);
  const [cloud, setCloud] = useState<CloudStatus | null>(null);
  const [slack, setSlack] = useState<SlackStatus | null>(null);

  const refresh = () => {
    getConnectors().then(setConnectors).catch(() => setConnectors([]));
    getMcpServers().then(setMcpServers).catch(() => setMcpServers([]));
    getCloudStatus().then(setCloud).catch(() => setCloud(null));
    getSlackStatus().then(setSlack).catch(() => setSlack(null));
  };
  useEffect(() => {
    refresh();
    // Poll: recent senders/parked arrive over time; sign-in + managed connects finish
    // in the system browser and surface on the next tick.
    const t = setInterval(refresh, 5000);
    return () => clearInterval(t);
  }, []);

  // A sign-in finished elsewhere in the app (the account row): show it now. Until the next
  // tick the page still read signed out, so "Add account" opened the manual token form and
  // the Connect sheet asked to sign in again.
  useEffect(() => {
    window.addEventListener(CLOUD_CHANGED, refresh);
    return () => window.removeEventListener(CLOUD_CHANGED, refresh);
  }, []);

  // The latest list, for the watch below to take its "before" from.
  const latest = useRef<Connector[]>([]);
  latest.current = connectors;
  useEffect(() => {
    let cancelled = false;
    const timers = new Set<ReturnType<typeof setTimeout>>();
    const later = (fn: () => void, ms: number) => {
      const id = setTimeout(() => {
        timers.delete(id);
        fn();
      }, ms);
      timers.add(id);
    };
    const watch = (name: string) => {
      const before = connectSignature(latest.current.find((x) => x.name === name));
      let polls = 0;
      const tick = async () => {
        polls += 1;
        const list = await getConnectors().catch(() => null);
        if (cancelled) return;
        if (list) {
          setConnectors(list);
          if (connectSignature(list.find((x) => x.name === name)) !== before) return;
        }
        if (polls >= CONNECT_WATCH_MAX_POLLS) return; // the 5s poll carries on
        later(tick, polls < CONNECT_WATCH_FAST_POLLS ? 500 : 2000);
      };
      later(tick, 500);
    };
    const onStarted = (e: Event) => {
      const name = (e as CustomEvent<unknown>).detail;
      if (typeof name === "string" && name) watch(name);
    };
    window.addEventListener(CONNECT_STARTED, onStarted);
    return () => {
      cancelled = true;
      timers.forEach(clearTimeout);
      window.removeEventListener(CONNECT_STARTED, onStarted);
    };
  }, []);

  // While an MCP test/sign-in is in flight, poll fast so the chip flips to its
  // result (Live / Error / Needs sign-in) without the user touching anything.
  const mcpBusy = mcpServers.some((s) => s.status === "authorizing");
  useEffect(() => {
    if (!mcpBusy) return;
    const t = setInterval(refresh, 2000);
    return () => clearInterval(t);
  }, [mcpBusy]);

  // Custom MCP entries route as "mcp:<name>" so they can never collide with a
  // connector detail page of the same name.
  if (detail?.startsWith("mcp:")) {
    const s = mcpServers.find((x) => "mcp:" + x.name === detail);
    return (
      <div>
        <BackLink className="mb-3" data-testid="connectors-breadcrumb" onClick={() => setDetail(null)}>
          {t("connector.back_to_connectors")}
        </BackLink>
        {!s ? (
          <div className="text-[13px] text-muted">{t("connector.loading")}</div>
        ) : (
          <McpServerDetail server={s} onChanged={refresh} onGone={() => setDetail(null)} />
        )}
      </div>
    );
  }

  if (detail) {
    const c = connectors.find((x) => x.name === detail);
    const Page = DETAIL_PAGES[detail];
    return (
      <div>
        <BackLink className="mb-3" data-testid="connectors-breadcrumb" onClick={() => setDetail(null)}>
          {t("connector.back_to_connectors")}
        </BackLink>
        {!c ? (
          <div className="text-[13px] text-muted">{t("connector.loading")}</div>
        ) : !c.connected ? (
          /* Pre-connect page (§38). When a connect completes, the poll flips
             c.connected and this same route re-renders as the connected page. */
          <AvailableDetail c={c} cloud={cloud} onChanged={refresh} />
        ) : Page ? (
          <Page c={c} cloud={cloud} slack={slack} onChanged={refresh} />
        ) : (
          <GenericDetail
            c={c}
            cloud={cloud}
            slack={slack}
            onChanged={refresh}
            onGone={() => setDetail(null)}
          />
        )}
      </div>
    );
  }

  return (
    <ConnectorsList
      connectors={connectors}
      mcpServers={mcpServers}
      cloud={cloud}
      slack={slack}
      onOpen={setDetail}
      onChanged={refresh}
    />
  );
}

// Fallback detail page: status header + the connector's existing config blocks
// (tools; allow-list/parked/listening for two-way) + Disconnect. Bespoke pages
// (Slack/Gmail/HubSpot) replace this one connector at a time.
function GenericDetail({
  c,
  cloud: _cloud,
  slack: _slack,
  onChanged,
  onGone,
}: DetailProps & { onGone: () => void }) {
  // QR connectors (WeChat) re-authenticate without disconnecting — the merge kept this
  // component's "Scan again" button and its modal but dropped the state behind them.
  const [rescan, setRescan] = useState(false);
  const { t } = useTranslation();
  return (
    <div>
      <div className="flex items-center gap-3.5 mb-5">
        <ConnectorBadge connector={c} size={44} title={c.title} />
        <div className="min-w-0 flex-1">
          <h2 className="text-[20px] font-semibold tracking-tight leading-tight">{c.title}</h2>
          <div className="text-[13px] text-muted flex items-center gap-1.5">
            <span className="w-2 h-2 rounded-full bg-ok" />
            {c.account || (c.auth === "none" ? t("connector.built_in") : t("connector.connected"))}
          </div>
        </div>
        {c.auth === "qr" && (
          <button
            className={BTN_BORDERED_SM}
            data-testid={`rescan-${c.name}`}
            title={t("Sign in again without losing who you've allowed")}
            onClick={() => setRescan(true)}
          >
            {t("Scan again")}
          </button>
        )}
        {c.auth !== "none" && (
          <button
            className="text-[13px] text-danger/80 hover:text-danger shrink-0"
            onClick={async () => {
              await disconnectConnector(c.name);
              onChanged();
              onGone();
            }}
          >
            {t("connector.disconnect")}
          </button>
        )}
      </div>

      {rescan && (
        <AddConnectionModal
          c={c}
          cloud={_cloud}
          title={t("Sign in to {{title}} again", { title: c.title })}
          onClose={() => setRescan(false)}
          onChanged={() => {
            setRescan(false);
            onChanged();
          }}
        />
      )}

      <div className={GRP}>
        <ConnectorTools c={c} onChanged={onChanged} />
      </div>

      {c.two_way && (
        <div className={GRP + " mt-4"}>
          {/* No channels means every inbound message is a DM, so this page owns the whole
              delivery path — explain it here and put the DM route here too, instead of
              leaving both to Inbox ▸ Configure where nobody thinks to look (WeChat). */}
          {!c.channels && <DmHowItWorks c={c} />}
          <AllowlistBlock c={c} onChanged={onChanged} />
          {c.name === "telegram" && <TelegramApprovalOwnersBlock c={c} onChanged={onChanged} />}
          <UnauthorizedBlock c={c} onChanged={onChanged} />
          {!c.channels && <DmRouteBlock c={c} />}
          {/* Channel subscriptions are a chat-platform concept — GitHub is two_way via the
              relay (inbound mentions) but has no channels. */}
          {c.channels && <ListeningSessionsBlock c={c} />}
        </div>
      )}
    </div>
  );
}
