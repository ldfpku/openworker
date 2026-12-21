import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ProjectModal } from "./ProjectModal";
import { RemoveProjectDialog } from "./RemoveProjectDialog";
import type { ProjectInfo } from "../types";

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.clearAllMocks();
});

const SAMPLE_PROJ: ProjectInfo = {
  project_id: "proj_1",
  name: "Q4 Report",
  path: "D:/OpenWorker/Projects/Q4 Report",
  project_key: "D:/OpenWorker/Projects/Q4 Report",
  pinned: false,
  archived: false,
  exists: true,
  is_git: false,
  session_count: 2,
};

describe("ProjectModal", () => {
  it("creates an auto-folder project with name and optional instructions", async () => {
    const fn = vi.fn(async (_url: string, init?: RequestInit) => {
      const body = init?.body ? JSON.parse(String(init.body)) : {};
      return { ok: true, json: async () => ({ ok: true, project: { ...SAMPLE_PROJ, name: body.name } }) } as Response;
    });
    vi.stubGlobal("fetch", fn);
    const onSaved = vi.fn();
    render(
      <ProjectModal
        mode="create"
        defaultParentDir="D:/OpenWorker/Projects"
        personas={[]}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    );
    fireEvent.change(screen.getByLabelText("Project name"), { target: { value: "My New Project" } });
    fireEvent.click(screen.getByTestId("project-modal-submit"));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const callBody = JSON.parse(String(fn.mock.calls[0][1]?.body));
    expect(callBody).toMatchObject({
      name: "My New Project",
      mode: "auto",
      parent_dir: "D:/OpenWorker/Projects",
    });
  });

  it("switches to existing folder mode and guards IME Enter", async () => {
    const fn = vi.fn(async (_url: string, _init?: RequestInit) => ({
      ok: true,
      json: async () => ({ ok: true, project: SAMPLE_PROJ }),
    }) as Response);
    vi.stubGlobal("fetch", fn);
    const onSaved = vi.fn();
    render(
      <ProjectModal
        mode="create"
        defaultParentDir="D:/OpenWorker/Projects"
        personas={[]}
        onClose={vi.fn()}
        onSaved={onSaved}
      />,
    );
    const nameInput = screen.getByLabelText("Project name");
    fireEvent.change(nameInput, { target: { value: "中文项目" } });
    fireEvent.keyDown(nameInput, { key: "Enter", isComposing: true });
    expect(fn).not.toHaveBeenCalled();

    fireEvent.click(screen.getByTestId("project-mode-existing"));
    fireEvent.change(screen.getByPlaceholderText("Enter or browse for an existing folder"), {
      target: { value: "D:/existing/repo" },
    });
    fireEvent.click(screen.getByTestId("project-modal-submit"));
    await waitFor(() => expect(onSaved).toHaveBeenCalled());
    const callBody = JSON.parse(String(fn.mock.calls[0][1]?.body));
    expect(callBody).toMatchObject({
      name: "中文项目",
      mode: "existing",
      path: "D:/existing/repo",
    });
  });
});

describe("RemoveProjectDialog", () => {
  it("reassures disk files stay untouched and defaults to keeping sessions in Recent", async () => {
    const onConfirm = vi.fn();
    render(
      <RemoveProjectDialog
        project={SAMPLE_PROJ}
        sessionCount={3}
        onCancel={vi.fn()}
        onConfirm={onConfirm}
      />,
    );
    expect(screen.getByText(SAMPLE_PROJ.path)).toBeTruthy();
    fireEvent.click(screen.getByTestId("remove-project-confirm"));
    await waitFor(() => expect(onConfirm).toHaveBeenCalledWith(false));
  });

  it("passes deleteSessions=true when the user opts to delete project sessions", async () => {
    const onConfirm = vi.fn();
    render(
      <RemoveProjectDialog
        project={SAMPLE_PROJ}
        sessionCount={3}
        onCancel={vi.fn()}
        onConfirm={onConfirm}
      />,
    );
    fireEvent.click(screen.getByTestId("remove-project-delete-sessions"));
    fireEvent.click(screen.getByTestId("remove-project-confirm"));
    await waitFor(() => expect(onConfirm).toHaveBeenCalledWith(true));
  });
});
