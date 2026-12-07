import { createContext, isValidElement, useContext, type ReactNode } from "react";
import { CopyButton } from "../CopyButton";
import { isMath, isMermaid, langOf } from "./lang";
import { InlineMath, MathBlock } from "./MathBlock";
import { MermaidBlock } from "./MermaidBlock";

// The markdown source react-markdown is rendering (after normalizeMath). Code renderers read it
// back through the hast node's offsets to tell a closed fence from one that is still streaming.
export const MdSourceContext = createContext<string | null>(null);

type Position = { start?: { offset?: number }; end?: { offset?: number } };
type HastNode = { position?: Position } | undefined;

const CLOSING_FENCE = /^[ \t>]*(?:`{3,}|~{3,}|\${2,})[ \t]*$/;

function useBlockComplete(node: HastNode): boolean {
  const src = useContext(MdSourceContext);
  const start = node?.position?.start?.offset;
  const end = node?.position?.end?.offset;
  // No source or positions (a caller rendering hast without them): nothing says it's partial.
  if (src == null || start == null || end == null) return true;
  const lines = src.slice(start, end).split("\n");
  return lines.length > 1 && CLOSING_FENCE.test(lines[lines.length - 1]);
}

// react-markdown v10's `pre` renderer hands us the `<code>` element as `children` (not raw
// text) — the language lives on ITS className ("language-xxx"), and the text has to be
// reassembled from ITS children (a string, or an array when rehype/remark split it into runs).
export function codeText(node: ReactNode): string {
  if (typeof node === "string") return node;
  if (typeof node === "number") return String(node);
  if (Array.isArray(node)) return node.map(codeText).join("");
  if (isValidElement(node)) return codeText((node.props as { children?: ReactNode }).children);
  return "";
}

/**
 * Every block-level code node of a markdown message goes through here (react-markdown's `pre`):
 *   ```mermaid (or an untagged fence opening with `graph TD`, `sequenceDiagram`, …) → diagram
 *   $$…$$, ```math, ```latex / ```tex holding a formula                          → KaTeX
 *   anything else                                                                → code block
 */
export function MdCodeBlock({ node, children, ...props }: any) {
  const complete = useBlockComplete(node);
  const codeEl = Array.isArray(children) ? children[0] : children;
  const className: string = (isValidElement(codeEl) && (codeEl.props as { className?: string }).className) || "";
  const lang = langOf(className);
  const raw = codeText(codeEl);
  const text = raw.replace(/\n$/, "");

  if (isMermaid(lang, text)) return <MermaidBlock code={text} complete={complete} />;
  if (isMath(lang, text)) return <MathBlock tex={text} complete={complete} />;
  return (
    <div className="codeblock">
      <div className="codeblock-head">
        {lang && <span className="codeblock-lang">{lang}</span>}
        <CopyButton text={raw} size={12} testId="codeblock-copy" className="ml-auto" />
      </div>
      <pre {...props}>{children}</pre>
    </div>
  );
}

/** react-markdown's `code`: inline `$…$` math becomes KaTeX; all other code renders as is. */
export function MdInlineCode({ node: _n, className, children, ...props }: any) {
  if (typeof className === "string" && /(?:^|\s)math-inline(?:\s|$)/.test(className)) {
    return <InlineMath tex={codeText(children)} />;
  }
  return (
    <code className={className} {...props}>
      {children}
    </code>
  );
}
