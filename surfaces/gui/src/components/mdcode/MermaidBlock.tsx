import { useEffect, useState } from "react";
import { createPortal } from "react-dom";
import { useTranslation } from "react-i18next";
import { CopyButton } from "../CopyButton";
import { Icon } from "../Icon";
import { renderMermaid, useDarkTheme } from "./loaders";
import { repairMermaid } from "./mermaidRepair";

type Result =
  | { status: "pending" }
  | { status: "ok"; svg: string; repaired: boolean }
  | { status: "error"; error: string };

// An unclosed fence is still streaming: wait for the text to sit still before drawing, so a
// half-written diagram isn't parsed (and failed) on every token.
const STREAMING_SETTLE_MS = 1500;

// Drawn diagrams by theme + source. The transcript hands a finished reply from its streaming
// <Markdown> to the settled one (a remount), and scrolling a long history remounts too — both
// should show the diagram at once instead of flashing the source while Mermaid redraws it.
const drawn = new Map<string, { svg: string; repaired: boolean }>();
const DRAWN_MAX = 60;

function remember(key: string, value: { svg: string; repaired: boolean }) {
  drawn.delete(key);
  drawn.set(key, value);
  if (drawn.size > DRAWN_MAX) drawn.delete(drawn.keys().next().value as string);
}

function message(e: unknown): string {
  const raw = e instanceof Error ? e.message : String(e ?? "");
  // Mermaid's parser message is "Parse error on line N:\n<source>\n----^\nExpecting …" — the
  // first and last lines say what and where; the caret art doesn't survive a proportional font.
  const lines = raw.split("\n").map((l) => l.trim()).filter(Boolean);
  return lines.length > 2 ? `${lines[0]} ${lines[lines.length - 1]}` : lines.join(" ");
}

/**
 * A ```mermaid fence drawn as a diagram. Falls back to the source whenever there is no diagram
 * to show (loading, streaming, or a syntax error the auto-repair could not fix) — the user always
 * has the text and its copy button.
 */
export function MermaidBlock({ code, complete }: { code: string; complete: boolean }) {
  const { t } = useTranslation();
  const dark = useDarkTheme();
  const key = `${dark ? "d" : "l"}\n${code}`;
  const [result, setResult] = useState<Result>(() => {
    const hit = drawn.get(key);
    return hit ? { status: "ok", ...hit } : { status: "pending" };
  });
  const [showSource, setShowSource] = useState(false);
  const [zoomed, setZoomed] = useState(false);

  useEffect(() => {
    const hit = drawn.get(key);
    if (hit) {
      setResult((r) => (r.status === "ok" && r.svg === hit.svg ? r : { status: "ok", ...hit }));
      return;
    }
    let live = true;
    const timer = window.setTimeout(
      async () => {
        try {
          const svg = await renderMermaid(code, dark);
          remember(key, { svg, repaired: false });
          if (live) setResult({ status: "ok", svg, repaired: false });
        } catch (first) {
          const fixed = repairMermaid(code);
          if (fixed !== code) {
            try {
              const svg = await renderMermaid(fixed, dark);
              remember(key, { svg, repaired: true });
              if (live) setResult({ status: "ok", svg, repaired: true });
              return;
            } catch {
              /* report the original error: it points at what the author wrote */
            }
          }
          if (live) setResult({ status: "error", error: message(first) });
        }
      },
      complete ? 0 : STREAMING_SETTLE_MS,
    );
    return () => {
      live = false;
      window.clearTimeout(timer);
    };
  }, [key, code, dark, complete]);

  useEffect(() => {
    if (!zoomed) return;
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setZoomed(false);
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [zoomed]);

  const svg = result.status === "ok" ? result.svg : null;
  const showDiagram = !!svg && !showSource;

  return (
    <div className="codeblock mdcode-mermaid" data-testid="mermaid-block" data-status={result.status}>
      <div className="codeblock-head">
        <span className="codeblock-lang">mermaid</span>
        {svg && (
          <div className="mdcode-tabs" role="tablist">
            <button
              type="button"
              role="tab"
              aria-selected={!showSource}
              className={!showSource ? "on" : ""}
              data-testid="mermaid-tab-diagram"
              onClick={() => setShowSource(false)}
            >
              {t("mdcode.diagram")}
            </button>
            <button
              type="button"
              role="tab"
              aria-selected={showSource}
              className={showSource ? "on" : ""}
              data-testid="mermaid-tab-source"
              onClick={() => setShowSource(true)}
            >
              {t("mdcode.source")}
            </button>
          </div>
        )}
        <span className="ml-auto" />
        {showDiagram && (
          <button
            type="button"
            className="flex items-center cursor-pointer hover:text-muted"
            title={t("mdcode.enlarge")}
            data-testid="mermaid-zoom"
            onClick={() => setZoomed(true)}
          >
            <Icon name="stretch" size={12} />
          </button>
        )}
        <CopyButton text={code} size={12} testId="codeblock-copy" title={t("mdcode.copy_source")} />
      </div>
      {result.status === "ok" && result.repaired && !showSource && (
        <div className="mdcode-note" data-testid="mermaid-repaired">
          {t("mdcode.mermaid_repaired")}
        </div>
      )}
      {result.status === "error" && complete && (
        <div className="mdcode-error" data-testid="mermaid-error">
          <Icon name="warning" size={12} />
          <span>
            {t("mdcode.mermaid_error")} {result.error}
          </span>
        </div>
      )}
      {showDiagram ? (
        <div
          className="mdcode-diagram"
          data-testid="mermaid-diagram"
          onDoubleClick={() => setZoomed(true)}
          dangerouslySetInnerHTML={{ __html: svg }}
        />
      ) : (
        <pre>
          <code className="language-mermaid">{code}</code>
        </pre>
      )}
      {zoomed &&
        svg &&
        createPortal(
          <div className="mdcode-zoom" data-testid="mermaid-zoom-overlay" onClick={() => setZoomed(false)}>
            <div className="mdcode-zoom-card" onClick={(e) => e.stopPropagation()}>
              <button
                type="button"
                className="mdcode-zoom-close"
                aria-label={t("mdcode.close")}
                onClick={() => setZoomed(false)}
              >
                <Icon name="x" size={14} />
              </button>
              <div className="mdcode-zoom-body" dangerouslySetInnerHTML={{ __html: svg }} />
            </div>
          </div>,
          document.body,
        )}
    </div>
  );
}
