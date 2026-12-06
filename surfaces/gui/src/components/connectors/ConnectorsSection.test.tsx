// The Connectors page must not make a person wait out its 5s poll after something they
// just did elsewhere: a sign-in from the account row (CLOUD_CHANGED) shows at once, and a
// managed connect (CONNECT_STARTED, consent in the system browser) is watched closely so
// the new account appears as soon as it lands. Before, both waited for the next tick:
// "Add account" opened the manual token form right after signing in, and a new account
// took up to 5s to show (the accounts-page e2e flow hit its time limit on exactly that).
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, screen } from "@testing-library/react";
import * as api from "../../api";
import {
  CONNECT_WATCH_FAST_POLLS,
  CONNECT_WATCH_MAX_POLLS,
  ConnectorsSection,
} from "./ConnectorsSection";

vi.mock("../../api", async (importOriginal) => {
  const actual = await importOriginal<typeof import("../../api")>();
  return {
    ...actual,
    getConnectors: vi.fn(),
    getMcpServers: vi.fn(async () => []),
    getCloudStatus: vi.fn(),
    getSlackStatus: vi.fn(async () => null),
    disconnectConnector: vi.fn(async () => ({ ok: true })),
  };
});

// The list itself is not under test: show only what the section hands it.
vi.mock("./ConnectorsList", () => ({
  ConnectorsList: ({
    connectors,
    cloud,
  }: {
    connectors: { name: string; accounts?: unknown[] }[];
    cloud: { signed_in?: boolean } | null;
  }) => (
    <div>
      <span data-testid="signed-in">{cloud?.signed_in ? "yes" : "no"}</span>
      {connectors.map((c) => (
        <span key={c.name} data-testid={`accounts-${c.name}`}>
          {(c.accounts ?? []).length}
        </span>
      ))}
    </div>
  ),
}));

const server = {
  signedIn: false,
  notionAccounts: [{ account_id: "ws-1", name: "Rohit's Workspace", default: true, managed: true }],
};

function notion() {
  return {
    name: "notion",
    title: "Notion",
    connected: server.notionAccounts.length > 0,
    managed: true,
    accounts: server.notionAccounts.map((a) => ({ ...a })),
  };
}

const flush = () => act(async () => {
  await vi.advanceTimersByTimeAsync(0);
});
const advance = (ms: number) => act(async () => {
  await vi.advanceTimersByTimeAsync(ms);
});

beforeEach(() => {
  vi.useFakeTimers();
  server.signedIn = false;
  server.notionAccounts = [
    { account_id: "ws-1", name: "Rohit's Workspace", default: true, managed: true },
  ];
  vi.mocked(api.getConnectors).mockReset();
  vi.mocked(api.getConnectors).mockImplementation(async () => [notion()] as never);
  vi.mocked(api.getCloudStatus).mockReset();
  vi.mocked(api.getCloudStatus).mockImplementation(
    async () => ({ signed_in: server.signedIn }) as never,
  );
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("ConnectorsSection refreshes on what the person just did", () => {
  it("a sign-in broadcast shows at once, without waiting for the 5s poll", async () => {
    render(<ConnectorsSection />);
    await flush();
    expect(screen.getByTestId("signed-in").textContent).toBe("no");

    server.signedIn = true;
    window.dispatchEvent(new CustomEvent(api.CLOUD_CHANGED));
    await flush();

    expect(screen.getByTestId("signed-in").textContent).toBe("yes");
  });

  it("after a managed connect starts, the new account shows within a second and the watch stops", async () => {
    render(<ConnectorsSection />);
    await flush();
    expect(screen.getByTestId("accounts-notion").textContent).toBe("1");

    // The consent lands in the browser; the sidecar now lists a second workspace.
    server.notionAccounts = [
      ...server.notionAccounts,
      { account_id: "ws-2", name: "Ops Space", default: false, managed: true },
    ];
    api.announceConnectStarted("notion");
    await advance(500);
    expect(screen.getByTestId("accounts-notion").textContent).toBe("2");

    // The accounts changed, so the close watch is over: nothing more until the 5s poll.
    const calls = vi.mocked(api.getConnectors).mock.calls.length;
    await advance(3_000);
    expect(vi.mocked(api.getConnectors).mock.calls.length).toBe(calls);
  });

  it("keeps watching while the consent is pending, then falls back to the regular poll", async () => {
    render(<ConnectorsSection />);
    await flush();
    const atStart = vi.mocked(api.getConnectors).mock.calls.length;

    api.announceConnectStarted("notion");
    // First 20s: every 0.5s (plus the four regular 5s ticks).
    await advance(CONNECT_WATCH_FAST_POLLS * 500);
    expect(vi.mocked(api.getConnectors).mock.calls.length - atStart).toBe(
      CONNECT_WATCH_FAST_POLLS + 4,
    );

    // Past the whole watch (~2 min) only the 5s poll is left: two calls in 10s.
    const watchMs =
      CONNECT_WATCH_FAST_POLLS * 500 + (CONNECT_WATCH_MAX_POLLS - CONNECT_WATCH_FAST_POLLS) * 2_000;
    await advance(watchMs - CONNECT_WATCH_FAST_POLLS * 500 + 7_000);
    const before = vi.mocked(api.getConnectors).mock.calls.length;
    await advance(10_000);
    expect(vi.mocked(api.getConnectors).mock.calls.length - before).toBe(2);
  });

  it("while the connector is unchanged, the watch keeps going", async () => {
    render(<ConnectorsSection />);
    await flush();
    api.announceConnectStarted("notion");
    await advance(500);
    const afterFirst = vi.mocked(api.getConnectors).mock.calls.length;
    // Notion unchanged: the watch is still going a second later.
    await advance(1_000);
    expect(vi.mocked(api.getConnectors).mock.calls.length - afterFirst).toBe(2);
  });
});
