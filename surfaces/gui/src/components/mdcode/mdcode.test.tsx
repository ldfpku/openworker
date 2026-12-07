import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { Markdown } from "../Markdown";
import { isMath, isMermaid, langOf } from "./lang";
import { normalizeMath } from "./normalizeMath";
import { repairMermaid } from "./mermaidRepair";

// Mermaid can parse under jsdom but not lay out (no getBBox), so rendering is stubbed for the
// component tests; repairMermaid is still checked against the real parser below.
const renderMermaid = vi.fn<(code: string, dark: boolean) => Promise<string>>();
vi.mock("./loaders", async (orig) => ({
  ...(await orig<typeof import("./loaders")>()),
  renderMermaid: (code: string, dark: boolean) => renderMermaid(code, dark),
}));

afterEach(cleanup);

describe("normalizeMath", () => {
  it("turns LaTeX delimiters into remark-math ones", () => {
    expect(normalizeMath("面积 \\(S = \\pi r^2\\) 即可")).toBe("面积 $S = \\pi r^2$ 即可");
    expect(normalizeMath("\\[\nE = mc^2\n\\]")).toBe("$$\nE = mc^2\n$$");
    expect(normalizeMath("\\[ a^2 + b^2 = c^2 \\]")).toBe("$$\na^2 + b^2 = c^2\n$$");
    expect(normalizeMath("$$E = mc^2$$")).toBe("$$\nE = mc^2\n$$");
    expect(normalizeMath("$$ x = 1\ny = 2 $$")).toBe("$$\nx = 1\ny = 2\n$$");
  });

  it("keeps an escaped citation bracket a citation", () => {
    expect(normalizeMath("见文献 \\[1\\]。")).toBe("见文献 \\[1\\]。");
  });

  it("escapes money dollars but keeps real inline math", () => {
    expect(normalizeMath("预算 $5 到 $10 之间")).toBe("预算 \\$5 到 \\$10 之间");
    expect(normalizeMath("区间 $5-$10")).toBe("区间 \\$5-\\$10");
    expect(normalizeMath("当 $x$ 与 $y_1$ 相等")).toBe("当 $x$ 与 $y_1$ 相等");
    expect(normalizeMath("$a+b$.")).toBe("$a+b$.");
    expect(normalizeMath("仅 $ 符号")).toBe("仅 \\$ 符号");
  });

  it("never touches code", () => {
    const fenced = "```bash\necho $HOME $5\n\\(x\\)\n```\n费用 $5";
    expect(normalizeMath(fenced)).toBe("```bash\necho $HOME $5\n\\(x\\)\n```\n费用 \\$5");
    expect(normalizeMath("运行 `echo $PATH` 和 $3")).toBe("运行 `echo $PATH` 和 \\$3");
  });

  it("leaves $$ blocks' bodies alone", () => {
    const src = "$$\n\\text{成本 $} = a\n$$";
    expect(normalizeMath(src)).toBe(src);
  });
});

describe("lang dispatch", () => {
  it("reads the fence tag", () => {
    expect(langOf("language-Mermaid")).toBe("mermaid");
    expect(langOf("foo language-math math-display")).toBe("math");
    expect(langOf(undefined)).toBeUndefined();
  });

  it("spots an untagged Mermaid fence only from its first line", () => {
    expect(isMermaid(undefined, "graph TD\n  A --> B")).toBe(true);
    expect(isMermaid(undefined, "%% org\nflowchart LR\n  A --> B")).toBe(true);
    expect(isMermaid(undefined, "sequenceDiagram\n  A->>B: hi")).toBe(true);
    expect(isMermaid(undefined, "timeline = load()\nprint(timeline)")).toBe(false);
    expect(isMermaid(undefined, "x = 1\ngraph TD")).toBe(false);
    expect(isMermaid("python", "graph TD")).toBe(false);
    expect(isMermaid("mmd", "anything")).toBe(true);
  });

  it("typesets latex fences only when they hold a formula", () => {
    expect(isMath("latex", "\\frac{a}{b}")).toBe(true);
    expect(isMath("tex", "\\documentclass{article}\n\\begin{document}x\\end{document}")).toBe(false);
    expect(isMath("math", "x")).toBe(true);
    expect(isMath(undefined, "x")).toBe(false);
  });
});

describe("repairMermaid", () => {
  // Each source fails mermaid@11's parser as written (asserted) and parses once repaired.
  const broken: Record<string, string> = {
    parenInLabel: "flowchart TD\n  A[部长(兼)] --> B",
    squareInRound: "flowchart TD\n  A(部长[兼]) --> B",
    curlyInLabel: "flowchart TD\n  A[x{y}] --> B",
    pipeInLabel: "flowchart TD\n  A[a|b] --> B",
    parenInEdge: "flowchart TD\n  A -->|汇报(月度)| B",
    unicodeArrow: "flowchart TD\n  A → B\n  B ⟶ C",
    singleDash: "flowchart LR\n  A -> B",
    fullWidthPipes: "flowchart TD\n  A -->｜标签｜ B",
    endAsId: "flowchart TD\n  start --> end",
    subgraphTitle: "flowchart TD\n  subgraph g1[行政组(3人)]\n    A --> B\n  end",
    lowerDirection: "flowchart td\n  A --> B",
    mixed: 'graph TD\n  GM["总经理"]\n  M[部长(兼)] --> AG[行政后勤组(3人)]\n  GM → M\n  M -->|管理(直属)| HR["人力"]',
  };

  it.each(Object.entries(broken))("%s", async (_name, src) => {
    const mermaid = (await import("mermaid")).default;
    mermaid.initialize({ startOnLoad: false, securityLevel: "strict" });
    await expect(mermaid.parse(src)).rejects.toBeTruthy();
    const fixed = repairMermaid(src);
    expect(fixed).not.toBe(src);
    await expect(mermaid.parse(fixed)).resolves.toBeTruthy();
  });

  it("keeps quoted labels, shapes and other diagram types as written", () => {
    const ok = 'flowchart TD\n  A["部长(兼)"] --> B([开始])\n  B --> C((圆))\n  C -.-> D{判断}';
    expect(repairMermaid(ok)).toBe(ok);
    const seq = "sequenceDiagram\n  A->>B: 你好(测试)";
    expect(repairMermaid(seq)).toBe(seq);
  });
});

describe("<Markdown> code rendering", () => {
  beforeEach(() => {
    renderMermaid.mockReset();
  });

  it("typesets inline and display math", async () => {
    render(<Markdown text={"勾股定理 \\(a^2+b^2=c^2\\)，以及\n\n$$\n\\int_0^1 x\\,dx = \\tfrac12\n$$"} />);
    const inline = await screen.findByTestId("math-inline");
    expect(inline.querySelector(".katex")).not.toBeNull();
    const block = await screen.findByTestId("math-block");
    expect(block.querySelector(".katex-display")).not.toBeNull();
  });

  it("renders money as text, not math", async () => {
    const { container } = render(<Markdown text="预算 $5 到 $10 之间" />);
    expect(container.textContent).toBe("预算 $5 到 $10 之间");
    expect(screen.queryByTestId("math-inline")).toBeNull();
  });

  it("shows bad TeX as source with the error once the block is closed", async () => {
    render(<Markdown text={"```math\n\\frac{a}{\n```"} />);
    expect(await screen.findByTestId("math-error")).toBeTruthy();
    expect(screen.getByTestId("math-source").textContent).toContain("\\frac{a}{");
  });

  it("keeps a LaTeX document a code block", () => {
    render(<Markdown text={"```latex\n\\documentclass{article}\n```"} />);
    expect(screen.queryByTestId("math-block")).toBeNull();
    expect(screen.queryByTestId("math-source")).toBeNull();
    expect(screen.getByText("latex")).toBeTruthy();
  });

  it("draws a closed mermaid fence and toggles to its source", async () => {
    renderMermaid.mockResolvedValue('<svg data-x="ok"><text>总经理</text></svg>');
    render(<Markdown text={'```mermaid\nflowchart TD\n  GM["总经理"] --> M\n```'} />);
    const diagram = await screen.findByTestId("mermaid-diagram");
    expect(diagram.querySelector("svg")).not.toBeNull();
    expect(renderMermaid).toHaveBeenCalledWith('flowchart TD\n  GM["总经理"] --> M', false);
    fireEvent.click(screen.getByTestId("mermaid-tab-source"));
    expect(screen.queryByTestId("mermaid-diagram")).toBeNull();
    expect(screen.getByTestId("mermaid-block").textContent).toContain('GM["总经理"]');
  });

  it("falls back to the auto-repaired source and says so", async () => {
    renderMermaid.mockRejectedValueOnce(new Error("Parse error on line 2:\nA[部长(兼)]\n---^\nExpecting 'SQE'"));
    renderMermaid.mockResolvedValueOnce("<svg></svg>");
    render(<Markdown text={"```mermaid\nflowchart TD\n  A[部长(兼)] --> B\n```"} />);
    expect(await screen.findByTestId("mermaid-repaired")).toBeTruthy();
    expect(renderMermaid.mock.calls[1][0]).toBe('flowchart TD\n  A["部长(兼)"] --> B');
  });

  it("reports an unfixable diagram with the source still on screen", async () => {
    renderMermaid.mockRejectedValue(new Error("Parse error on line 2:\nfoo\n---^\nExpecting 'EOF'"));
    render(<Markdown text={"```mermaid\nflowchart TD\n  A --> \n```"} />);
    const err = await screen.findByTestId("mermaid-error");
    expect(err.textContent).toContain("Parse error on line 2: Expecting 'EOF'");
    expect(screen.getByTestId("mermaid-block").querySelector("pre")).not.toBeNull();
  });

  it("waits for a still-streaming fence to settle and never flags it as an error", async () => {
    vi.useFakeTimers();
    try {
      renderMermaid.mockRejectedValue(new Error("Parse error"));
      render(<Markdown text={"前文\n\n```mermaid\nflowchart TD\n  A --> "} />);
      expect(renderMermaid).not.toHaveBeenCalled();
      await act(async () => {
        await vi.advanceTimersByTimeAsync(1600);
      });
      expect(renderMermaid).toHaveBeenCalled();
      expect(screen.queryByTestId("mermaid-error")).toBeNull();
      expect(screen.getByTestId("mermaid-block").textContent).toContain("A -->");
    } finally {
      vi.useRealTimers();
    }
  });

  it("shows an already-drawn diagram at once when the message remounts", async () => {
    renderMermaid.mockResolvedValue("<svg><text>cached</text></svg>");
    const text = "```mermaid\nflowchart LR\n  s1 --> s2\n```";
    const first = render(<Markdown text={text} />);
    await screen.findByTestId("mermaid-diagram");
    first.unmount();
    render(<Markdown text={text} />);
    expect(screen.getByTestId("mermaid-diagram").textContent).toBe("cached");
    expect(renderMermaid).toHaveBeenCalledTimes(1);
  });

  it("draws an untagged fence that opens with a Mermaid header", async () => {
    renderMermaid.mockResolvedValue("<svg></svg>");
    render(<Markdown text={"```\ngraph LR\n  A --> B\n```"} />);
    await waitFor(() => expect(screen.getByTestId("mermaid-block").dataset.status).toBe("ok"));
  });

  it("leaves ordinary code blocks as they were", () => {
    render(<Markdown text={"```python\nprint('$5')\n```"} />);
    expect(screen.getByText("python")).toBeTruthy();
    expect(screen.getByTestId("codeblock-copy")).toBeTruthy();
    expect(screen.queryByTestId("mermaid-block")).toBeNull();
  });
});
