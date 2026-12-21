import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { SkillsTab } from "./SkillsTab";

// SKILLS-SPEC §5/§6 GUI — Settings ▸ Skills: list + badges + rich-skill file counts, form
// validation, the doors (write form / upload-with-preview / doorway-to-conversation).

type Call = { url: string; method: string; body: any };

function stubFetch(routes: { match: string; method?: string; json: any }[]) {
  const calls: Call[] = [];
  const fn = vi.fn(async (url: string, init?: RequestInit) => {
    const method = (init?.method || "GET").toUpperCase();
    calls.push({ url, method, body: init?.body ? JSON.parse(String(init.body)) : undefined });
    for (const r of routes) {
      if (url.includes(r.match) && (!r.method || r.method === method)) {
        return { ok: true, json: async () => r.json } as Response;
      }
    }
    return { ok: true, json: async () => ({}) } as Response;
  });
  vi.stubGlobal("fetch", fn);
  return calls;
}

const ROW = {
  name: "weekly-report",
  description: "Monday status report",
  instructions: "1. Collect updates\n2. Write it up",
  scope: "global",
  source: "local",
  enabled: true,
  path: "/skills/weekly-report",
};

const UPLOADED_ROW = {
  ...ROW,
  name: "greet",
  description: "says hello",
  source: "uploaded",
  enabled: false,
};

const LIST = { skills: [ROW, UPLOADED_ROW] };

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

// The single add-action: open the "Add skill" menu, pick a door (SKILLS-SPEC §5).
const openWriteForm = async () => {
  fireEvent.click(await screen.findByRole("button", { name: /Add skill/ }));
  fireEvent.click(screen.getByText("Write it myself"));
};

describe("SkillsTab", () => {
  it("renders rows with provenance badges and dims disabled skills", async () => {
    stubFetch([{ match: "/v1/skills", method: "GET", json: LIST }]);
    render(<SkillsTab />);
    expect(await screen.findByText("weekly-report")).toBeTruthy();
    expect(screen.getByText("Monday status report")).toBeTruthy();
    expect(screen.queryByText("global")).toBeNull(); // no scope badges — global-only (§4.7)
    expect(screen.getByText("uploaded")).toBeTruthy(); // provenance badge stays
    const toggles = screen.getAllByRole("switch");
    // The shared Toggle is a button[role=switch]; its state lives in aria-checked.
    expect(toggles[0].getAttribute("aria-checked")).toBe("true");
    expect(toggles[1].getAttribute("aria-checked")).toBe("false");
  });

  it("blocks Save until name and instructions are filled", async () => {
    stubFetch([{ match: "/v1/skills", method: "GET", json: { skills: [] } }]);
    render(<SkillsTab />);
    await openWriteForm();
    const save = screen.getByText("Save skill") as HTMLButtonElement;
    expect(save.disabled).toBe(true);
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "greet" } });
    expect(save.disabled).toBe(true); // instructions still empty
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Say hello." },
    });
    expect(save.disabled).toBe(false);
  });

  it("creates a skill (global, no scope field) and refreshes the list", async () => {
    const calls = stubFetch([
      { match: "/v1/skills", method: "GET", json: { skills: [] } },
      { match: "/v1/skills", method: "POST", json: { ok: true } },
    ]);
    render(<SkillsTab />);
    await openWriteForm();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "greet" } });
    fireEvent.change(screen.getByLabelText("Instructions"), {
      target: { value: "Say hello." },
    });
    fireEvent.click(screen.getByText("Save skill"));
    await waitFor(() => {
      const post = calls.find((c) => c.method === "POST" && c.url.endsWith("/v1/skills"));
      expect(post?.body).toMatchObject({ name: "greet", instructions: "Say hello." });
      expect(post?.body.workspace).toBeUndefined(); // global-only: no scope/workspace sent
    });
    // list re-fetched after save
    expect(calls.filter((c) => c.method === "GET" && c.url.includes("/v1/skills")).length).toBeGreaterThan(1);
  });

  it("edit prefills the form (name locked, body loaded) and PATCHes on save", async () => {
    const calls = stubFetch([
      { match: "/v1/skills", method: "GET", json: LIST },
      { match: "/v1/skills/weekly-report", method: "PATCH", json: { ok: true } },
    ]);
    render(<SkillsTab />);
    await screen.findByText("weekly-report");
    fireEvent.click(screen.getAllByTitle("Edit")[0]);
    const name = screen.getByLabelText("Name") as HTMLInputElement;
    expect(name.value).toBe("weekly-report");
    expect(name.disabled).toBe(true);
    const body = screen.getByLabelText("Instructions") as HTMLTextAreaElement;
    expect(body.value).toContain("Collect updates");
    fireEvent.change(body, { target: { value: "New steps" } });
    fireEvent.click(screen.getByText("Save skill"));
    await waitFor(() => {
      const patch = calls.find((c) => c.method === "PATCH");
      expect(patch?.url).toContain("/v1/skills/weekly-report");
      expect(patch?.body.instructions).toBe("New steps");
    });
  });

  it("delete is two-step: arm, then DELETE on confirm", async () => {
    const calls = stubFetch([
      { match: "/v1/skills", method: "GET", json: LIST },
      { match: "/v1/skills/weekly-report", method: "DELETE", json: { ok: true } },
    ]);
    render(<SkillsTab />);
    await screen.findByText("weekly-report");
    // arm via the trash button (renders "Confirm delete" once armed)
    fireEvent.click(screen.getByLabelText("Delete weekly-report"));
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
    const confirm = await screen.findByText("Confirm delete");
    fireEvent.click(confirm);
    await waitFor(() => {
      expect(calls.some((c) => c.method === "DELETE" && c.url.includes("weekly-report"))).toBe(true);
    });
  });

  // WebKit (the macOS app's webview) does not focus a <button> on click — it CLEARS focus on
  // mousedown. The armed confirm button used to disarm on any blur, so on a Mac the press
  // that should confirm swapped the button away before the click landed and a skill could
  // never be deleted (user report 2026-10-13). fireEvent.click alone cannot see that; these
  // replay the events WebKit actually sends.
  it("the confirm button survives WebKit's mousedown blur and still deletes", async () => {
    const calls = stubFetch([
      { match: "/v1/skills", method: "GET", json: LIST },
      { match: "/v1/skills/weekly-report", method: "DELETE", json: { ok: true } },
    ]);
    render(<SkillsTab />);
    await screen.findByText("weekly-report");
    fireEvent.click(screen.getByLabelText("Delete weekly-report"));
    const confirm = await screen.findByText("Confirm delete");
    // The press keeps focus where it is (default prevented)…
    expect(fireEvent.mouseDown(confirm)).toBe(false);
    fireEvent.pointerDown(confirm);
    // …and a focus loss with nowhere to go (WebKit's) does not disarm.
    fireEvent.blur(confirm, { relatedTarget: null });
    expect(screen.getByText("Confirm delete")).toBeTruthy();
    fireEvent.click(screen.getByText("Confirm delete"));
    await waitFor(() => {
      expect(calls.some((c) => c.method === "DELETE" && c.url.includes("weekly-report"))).toBe(true);
    });
  });

  it("a press elsewhere, Escape, or tabbing away disarms the delete", async () => {
    const calls = stubFetch([{ match: "/v1/skills", method: "GET", json: LIST }]);
    render(<SkillsTab />);
    await screen.findByText("weekly-report");
    const arm = () => fireEvent.click(screen.getByLabelText("Delete weekly-report"));

    arm();
    fireEvent.pointerDown(screen.getByText("Monday status report"));
    expect(screen.queryByText("Confirm delete")).toBeNull();

    arm();
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByText("Confirm delete")).toBeNull();

    arm();
    fireEvent.blur(screen.getByText("Confirm delete"), {
      relatedTarget: screen.getAllByRole("switch")[0],
    });
    expect(screen.queryByText("Confirm delete")).toBeNull();
    expect(calls.some((c) => c.method === "DELETE")).toBe(false);
  });

  it("a delete the server could not carry out shows why, and never the 'removed' notice", async () => {
    // What a crashed handler looks like on the wire: HTTP 500 and a body with no `ok`.
    const fn = vi.fn(async (url: string, init?: RequestInit) => {
      const method = (init?.method || "GET").toUpperCase();
      if (method === "DELETE" && url.includes("/v1/skills/weekly-report"))
        return { ok: false, status: 500, json: async () => ({ error: "internal error" }) } as Response;
      if (method === "DELETE")
        return {
          ok: true,
          json: async () => ({ ok: false, error: "无法删除技能 greet：它的文件夹正被占用。" }),
        } as Response;
      return { ok: true, json: async () => LIST } as Response;
    });
    vi.stubGlobal("fetch", fn);
    render(<SkillsTab />);
    await screen.findByText("weekly-report");

    fireEvent.click(screen.getByLabelText("Delete weekly-report"));
    fireEvent.click(await screen.findByText("Confirm delete"));
    expect((await screen.findByRole("alert")).textContent).toBe("Something went wrong.");
    expect(screen.queryByRole("status")).toBeNull();
    expect(screen.getByText("weekly-report")).toBeTruthy(); // still listed

    fireEvent.click(screen.getByLabelText("Delete greet"));
    fireEvent.click(await screen.findByText("Confirm delete"));
    await waitFor(() => expect(screen.getByRole("alert").textContent).toContain("正被占用"));
    expect(screen.queryByRole("status")).toBeNull();
  });

  it("the enabled switch PATCHes {enabled} and teaches the off rule + physics footnote", async () => {
    const calls = stubFetch([
      { match: "/v1/skills", method: "GET", json: LIST },
      { match: "/v1/skills/weekly-report", method: "PATCH", json: { ok: true } },
    ]);
    render(<SkillsTab />);
    await screen.findByText("weekly-report");
    fireEvent.click(screen.getByLabelText("weekly-report enabled"));
    await waitFor(() => {
      const patch = calls.find((c) => c.method === "PATCH");
      expect(patch?.body).toMatchObject({ enabled: false });
    });
    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("weekly-report"); // name-first — WHICH skill
    expect(status.textContent).toContain("turned off everywhere");
    expect(status.textContent).toContain("clean slate"); // the guaranteed remedy, in place
  });

  it("upload shows the parsed preview and installs nothing until confirmed", async () => {
    const calls = stubFetch([
      { match: "/v1/skills/upload/confirm", method: "POST", json: { ok: true } },
      {
        match: "/v1/skills/upload",
        method: "POST",
        json: {
          ok: true,
          token: "t1",
          name: "greet",
          description: "says hello",
          instructions: "Say hello warmly.",
          files: ["notes.txt"],
        },
      },
      { match: "/v1/skills", method: "GET", json: { skills: [] } },
    ]);
    render(<SkillsTab />);
    const input = (await screen.findByLabelText("Upload a skill archive")) as HTMLInputElement;
    const file = new File([new Uint8Array([80, 75, 3, 4])], "greet.zip", { type: "application/zip" });
    fireEvent.change(input, { target: { files: [file] } });
    await screen.findByText("Review before installing");
    expect(screen.getByText("Say hello warmly.")).toBeTruthy();
    expect(screen.getByText(/notes\.txt/)).toBeTruthy();
    expect(calls.some((c) => c.url.includes("/upload/confirm"))).toBe(false); // preview ≠ install
    fireEvent.click(screen.getByText("Install skill"));
    await waitFor(() => {
      const confirm = calls.find((c) => c.url.includes("/upload/confirm"));
      expect(confirm?.body).toMatchObject({ token: "t1" });
    });
  });

  it("Add skill menu: three doors; Create with smjworker hands off to a conversation", async () => {
    const calls = stubFetch([{ match: "/v1/skills", method: "GET", json: { skills: [] } }]);
    const onCreateSkill = vi.fn();
    render(<SkillsTab onCreateSkill={onCreateSkill} />);
    fireEvent.click(await screen.findByRole("button", { name: /Add skill/ }));
    // The three doors (§5), each with its teaching subtitle.
    expect(screen.getByText("Write it myself")).toBeTruthy();
    expect(screen.getByText("Import a file")).toBeTruthy();
    expect(screen.getByText(/you review before it installs/)).toBeTruthy();
    expect(screen.getByText(/asks before adding it to\s+your skills/)).toBeTruthy();
    fireEvent.click(screen.getByText("Create with smjworker"));
    // Straight to the conversation — the composer is where you describe it (§5.2).
    expect(onCreateSkill).toHaveBeenCalledWith("");
    // Settings never drafts: no POST of any kind happened.
    expect(calls.some((c) => c.method === "POST")).toBe(false);
  });

  it("offers no scope UI at all — skills are global (§4.7)", async () => {
    stubFetch([{ match: "/v1/skills", method: "GET", json: { skills: [] } }]);
    render(<SkillsTab />);
    await openWriteForm();
    expect(screen.queryByText("Available in")).toBeNull();
    expect(screen.queryByLabelText("Everywhere")).toBeNull();
    expect(screen.queryByLabelText("Only one project")).toBeNull();
    expect(screen.queryByText(/Move to/)).toBeNull();
  });

  it("shows the new-session confirmation line after creating a skill", async () => {
    stubFetch([
      { match: "/v1/skills", method: "GET", json: { skills: [] } },
      { match: "/v1/skills", method: "POST", json: { ok: true } },
    ]);
    render(<SkillsTab />);
    await openWriteForm();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "greet" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "x" } });
    fireEvent.click(screen.getByText("Save skill"));
    const status = await screen.findByRole("status");
    expect(status.textContent).toContain("greet"); // name-first — WHICH skill
    expect(status.textContent).toContain("can now use it in every conversation");
  });

  it("the list is the page: no standing add-surfaces, no drafting remnants", async () => {
    stubFetch([{ match: "/v1/skills", method: "GET", json: { skills: [] } }]);
    render(<SkillsTab onCreateSkill={vi.fn()} />);
    await screen.findByRole("button", { name: /Add skill/ });
    // No permanently-open description box or draft-era UI (§5.2/§9) — adding is menu-only.
    expect(screen.queryByLabelText("Describe the skill")).toBeNull();
    expect(screen.queryByText("Start a conversation")).toBeNull();
    expect(screen.queryByText("Ask smjworker to revise")).toBeNull();
    expect(screen.queryByText(/Not a chat/)).toBeNull();
    // The menu closes after picking a door.
    await openWriteForm();
    expect(screen.queryByText("Write it myself")).toBeNull();
    expect(screen.getByText("Save skill")).toBeTruthy();
  });

  it("surfaces server-side validation errors", async () => {
    stubFetch([
      { match: "/v1/skills", method: "GET", json: { skills: [] } },
      { match: "/v1/skills", method: "POST", json: { ok: false, error: "A skill named 'x' already exists in that scope." } },
    ]);
    render(<SkillsTab />);
    await openWriteForm();
    fireEvent.change(screen.getByLabelText("Name"), { target: { value: "x" } });
    fireEvent.change(screen.getByLabelText("Instructions"), { target: { value: "y" } });
    fireEvent.click(screen.getByText("Save skill"));
    expect(await screen.findByRole("alert")).toBeTruthy();
    expect(screen.getByText(/already exists/)).toBeTruthy();
  });
});

describe("SkillsTab — load failure vs genuine empty", () => {
  it("shows a retryable failure (not the empty-state copy) when the initial fetch rejects, and recovers", async () => {
    let call = 0;
    const fn = vi.fn(async (url: string) => {
      if (url.includes("/v1/skills")) {
        call++;
        if (call === 1) throw new Error("network down");
        return { ok: true, json: async () => LIST } as Response;
      }
      return { ok: true, json: async () => ({}) } as Response;
    });
    vi.stubGlobal("fetch", fn);

    render(<SkillsTab />);

    expect(await screen.findByText("Could not load skills.")).toBeTruthy();
    expect(screen.queryByText(/No skills yet/)).toBeNull();

    fireEvent.click(screen.getByTestId("skills-retry"));
    expect(await screen.findByText("weekly-report")).toBeTruthy();
    expect(screen.queryByTestId("skills-retry")).toBeNull();
    expect(screen.queryByText("Could not load skills.")).toBeNull();
  });
});

describe("SkillsTab — rich-skill disclosure (§6)", () => {
  it("shows a file count only when a skill bundles resources", async () => {
    stubFetch([
      {
        match: "/v1/skills",
        method: "GET",
        json: {
          skills: [
            { name: "plain", description: "d", instructions: "i", scope: "global", source: "local", enabled: true, path: "/p", files: 0 },
            { name: "rich", description: "d", instructions: "i", scope: "global", source: "uploaded", enabled: true, path: "/r", files: 3 },
          ],
        },
      },
    ]);
    render(<SkillsTab />);
    const note = await screen.findByTitle("Show folder");
    expect(note.textContent).toContain("3 files");
    // The one-file skill carries no count at all — only rich skills are marked.
    expect(screen.getAllByTitle("Show folder")).toHaveLength(1);
  });
});

// The import gate (owner ask 2026-08-31): build junk is filtered automatically, but the
// user is told exactly what was dropped BEFORE they confirm — a silent filter is how
// someone ends up sure they installed something they did not.
describe("SkillsTab — import preview", () => {
  const PREVIEW = {
    ok: true,
    token: "t1",
    name: "pdf-translate-zh",
    description: "translates PDFs",
    instructions: "do the thing",
    files: ["references/pipeline.md", "scripts/extract.py"],
    skipped: ["scripts/__pycache__/ (39 files)", ".DS_Store"],
  };

  it("lists what was excluded alongside what will install", async () => {
    stubFetch([
      { match: "/v1/skills", method: "GET", json: { skills: [] } },
      { match: "/v1/skills/upload", method: "POST", json: PREVIEW },
    ]);
    render(<SkillsTab />);
    fireEvent.click(await screen.findByRole("button", { name: /Add skill/ }));
    fireEvent.click(screen.getByText("Import a file"));
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["x"], "s.zip")] } });

    const skipped = await screen.findByTestId("upload-skipped");
    expect(skipped.textContent).toContain("scripts/__pycache__/ (39 files)");
    expect(skipped.textContent).toContain(".DS_Store");
    // and the kept files are still shown, so the two lists read against each other
    expect(screen.getByText(/references\/pipeline\.md/)).toBeTruthy();
  });

  it("says nothing when nothing was excluded", async () => {
    stubFetch([
      { match: "/v1/skills", method: "GET", json: { skills: [] } },
      { match: "/v1/skills/upload", method: "POST", json: { ...PREVIEW, skipped: [] } },
    ]);
    render(<SkillsTab />);
    fireEvent.click(await screen.findByRole("button", { name: /Add skill/ }));
    fireEvent.click(screen.getByText("Import a file"));
    const input = document.querySelector('input[type="file"]') as HTMLInputElement;
    fireEvent.change(input, { target: { files: [new File(["x"], "s.zip")] } });

    await screen.findByText("Install skill");
    expect(screen.queryByTestId("upload-skipped")).toBeNull();
  });

  it("offers the folder door only on the desktop build", async () => {
    stubFetch([{ match: "/v1/skills", method: "GET", json: { skills: [] } }]);
    render(<SkillsTab />);
    fireEvent.click(await screen.findByRole("button", { name: /Add skill/ }));
    // isTauri() is false under jsdom — the browser build has no native folder picker,
    // so the zip door stays the only import path there.
    expect(screen.queryByTestId("import-folder")).toBeNull();
    expect(screen.getByText("Import a file")).toBeTruthy();
  });
});

// 来源与升级 §1–§7 GUI — external sources, read-only external rows, invocation switch,
// update filter, default selection, the confirm step for local changes, errors.

const SOURCES = {
  ok: true,
  sources: [
    { id: "agents", label: "Agents (npx skills)", path: "/home/u/.agents/skills", exists: true, count: 3, enabled: false, custom: false },
    { id: "codex", label: "Codex", path: "/home/u/.codex/skills", exists: false, count: 0, enabled: false, custom: false },
  ],
};

const EXT = {
  name: "pretty-mermaid",
  description: "Pretty diagrams",
  instructions: "",
  scope: "external",
  source: "external",
  enabled: true,
  path: "/home/u/.agents/skills/pretty-mermaid",
  origin: "external",
  source_id: "agents",
  source_label: "Agents (npx skills)",
  read_only: true,
  invocation: "manual",
  invocation_locked: false,
  update: { status: "available", origin: "external" },
};

const EXT_MODIFIED = {
  ...EXT,
  name: "pdf-translate",
  path: "/home/u/.agents/skills/pdf-translate",
  update: { status: "modified_and_available", origin: "external", changes: ["改动 SKILL.md"], changes_count: 1 },
};

const LIB_OK = {
  ...ROW,
  name: "scanpy",
  origin: "library",
  update: { status: "up_to_date", origin: "library" },
};

function routes(extra: { match: string; method?: string; json: any }[] = []) {
  return [
    ...extra,
    { match: "/v1/skills/sources", method: "GET", json: SOURCES },
    { match: "/v1/skills/updates", method: "GET", json: { ok: true, checked_at: 1, stale: false, available_count: 2 } },
    { match: "/v1/skills", method: "GET", json: { skills: [ROW, LIB_OK, EXT, EXT_MODIFIED] } },
  ];
}

describe("SkillsTab external sources and updates", () => {
  it("lists sources off by default and switches one on", async () => {
    const calls = stubFetch(
      routes([{ match: "/v1/skills/sources/agents", method: "PATCH", json: { ...SOURCES, ok: true } }]),
    );
    render(<SkillsTab />);
    const toggle = await screen.findByRole("switch", { name: /Use skills from Shared folder/ });
    expect(toggle.getAttribute("aria-checked")).toBe("false");
    expect(screen.getByText("Not found")).toBeTruthy(); // codex folder missing
    fireEvent.click(toggle);
    await waitFor(() =>
      expect(calls.some((c) => c.method === "PATCH" && c.url.endsWith("/v1/skills/sources/agents"))).toBe(true),
    );
    const patch = calls.find((c) => c.method === "PATCH" && c.url.includes("/sources/agents"));
    expect(patch?.body).toEqual({ enabled: true });
  });

  it("external rows are read-only and switch between manual and auto", async () => {
    const calls = stubFetch(routes([{ match: "/v1/skills/pretty-mermaid", method: "PATCH", json: { ok: true } }]));
    render(<SkillsTab />);
    const row = await screen.findByTestId("skill-row-external:pretty-mermaid");
    expect(row.textContent).toContain("Read-only");
    expect(row.textContent).toContain("Shared folder (npx skills)");
    expect(row.querySelector('[aria-label="Edit"]')).toBeNull();
    expect(row.querySelector('[aria-label^="Delete"]')).toBeNull();
    const own = screen.getByTestId("skill-row-own:weekly-report");
    expect(own.querySelector('[aria-label="Edit"]')).not.toBeNull();
    const auto = row.querySelector('[role="radio"][aria-checked="false"]') as HTMLElement;
    expect(auto.textContent).toBe("Auto");
    fireEvent.click(auto);
    await waitFor(() =>
      expect(calls.find((c) => c.method === "PATCH" && c.url.includes("/pretty-mermaid"))?.body).toEqual({
        invocation: "auto",
      }),
    );
  });

  it("filters to skills with updates and ticks only untouched ones by default", async () => {
    stubFetch(routes());
    render(<SkillsTab />);
    await screen.findByTestId("skill-row-external:pretty-mermaid");
    fireEvent.click(screen.getByRole("tab", { name: /Updates \(2\)/ }));
    expect(screen.queryByTestId("skill-row-own:weekly-report")).toBeNull();
    expect(screen.queryByTestId("skill-row-library:scanpy")).toBeNull();
    const plain = screen.getByRole("checkbox", { name: /pretty-mermaid/ }) as HTMLInputElement;
    const changed = screen.getByRole("checkbox", { name: /pdf-translate/ }) as HTMLInputElement;
    expect(plain.checked).toBe(true);
    expect(changed.checked).toBe(false);
    expect(screen.getByTestId("upgrade-bar").textContent).toContain("1 selected");
    expect(screen.getByText(/Local changes: 改动 SKILL.md/)).toBeTruthy();
  });

  it("asks before overwriting local changes and sends the confirmation", async () => {
    const calls = stubFetch(
      routes([
        {
          match: "/v1/skills/updates/apply",
          method: "POST",
          json: {
            ok: true,
            results: [
              { name: "pretty-mermaid", origin: "external", ok: true },
              { name: "pdf-translate", origin: "external", ok: true },
            ],
          },
        },
      ]),
    );
    render(<SkillsTab />);
    fireEvent.click(await screen.findByRole("checkbox", { name: /pdf-translate/ }));
    fireEvent.click(screen.getByRole("button", { name: "Upgrade selected" }));
    const dialog = await screen.findByTestId("confirm-modified");
    expect(dialog.textContent).toContain("pdf-translate");
    expect(calls.some((c) => c.url.includes("/updates/apply"))).toBe(false); // nothing yet
    fireEvent.click(screen.getByRole("button", { name: "Upgrade anyway" }));
    await screen.findByTestId("upgrade-results");
    const apply = calls.find((c) => c.url.includes("/updates/apply"));
    expect(apply?.body.items).toEqual([
      { name: "pretty-mermaid", origin: "external", overwrite_modified: false },
      { name: "pdf-translate", origin: "external", overwrite_modified: true },
    ]);
  });

  it("shows a refused upgrade's error", async () => {
    stubFetch(
      routes([
        {
          match: "/v1/skills/updates/apply",
          method: "POST",
          json: {
            ok: true,
            results: [{ name: "pretty-mermaid", origin: "external", ok: false, error: "GitHub 接口额度用完了" }],
          },
        },
      ]),
    );
    render(<SkillsTab />);
    await screen.findByTestId("skill-row-external:pretty-mermaid");
    fireEvent.click(screen.getByRole("button", { name: "Upgrade selected" }));
    expect((await screen.findByTestId("upgrade-results")).textContent).toContain("GitHub 接口额度用完了");
  });

  it("checks in the background when the last check is stale", async () => {
    const calls = stubFetch(
      routes([
        { match: "/v1/skills/updates/check", method: "POST", json: { ok: true, checked_at: 2, stale: false } },
        { match: "/v1/skills/updates", method: "GET", json: { ok: true, checked_at: null, stale: true } },
      ]),
    );
    render(<SkillsTab />);
    await waitFor(() => expect(calls.some((c) => c.url.includes("/updates/check"))).toBe(true));
  });

  it("reports the upgradable count for the nav badge", async () => {
    stubFetch(routes());
    const onUpdateCount = vi.fn();
    render(<SkillsTab onUpdateCount={onUpdateCount} />);
    await waitFor(() => expect(onUpdateCount).toHaveBeenCalledWith(2));
  });

  it("offers inline GitHub token configuration when upgrade fails with rate limit", async () => {
    const calls = stubFetch(
      routes([
        {
          match: "/v1/skills/updates/apply",
          method: "POST",
          json: {
            ok: true,
            results: [{ name: "pretty-mermaid", origin: "external", ok: false, error: "GitHub 接口额度用完了" }],
          },
        },
        {
          match: "/v1/skills/github-token",
          method: "GET",
          json: { ok: true, configured: false, source: "none" },
        },
        {
          match: "/v1/skills/github-token",
          method: "PUT",
          json: { ok: true, configured: true, source: "saved" },
        },
      ]),
    );
    render(<SkillsTab />);
    await screen.findByTestId("skill-row-external:pretty-mermaid");
    fireEvent.click(screen.getByRole("button", { name: "Upgrade selected" }));
    fireEvent.click(await screen.findByTestId("rate-limit-token-btn"));
    fireEvent.change(screen.getByTestId("rate-limit-token-input"), { target: { value: "github_pat_test123" } });
    fireEvent.click(screen.getByTestId("rate-limit-token-save"));
    await waitFor(() => {
      const put = calls.find((c) => c.method === "PUT" && c.url.includes("/v1/skills/github-token"));
      expect(put).toBeTruthy();
      expect(put?.body).toEqual({ token: "github_pat_test123" });
    });
  });
});
