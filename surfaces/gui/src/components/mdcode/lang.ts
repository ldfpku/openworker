// Which renderer a markdown code node goes to. Kept apart from the components so the rules are
// unit-testable without a DOM, and so the prompt-side guidance (coworker/agent.py
// _RICH_OUTPUT_GUIDANCE) and the renderer agree on one list of fence tags.

const MERMAID_LANGS = new Set(["mermaid", "mmd"]);
const MATH_LANGS = new Set(["math", "katex"]);
const TEX_LANGS = new Set(["latex", "tex"]);

/** The fence tag from a `language-xxx` className, lowercased; undefined for an untagged fence. */
export function langOf(className: string | undefined | null): string | undefined {
  return /(?:^|\s)language-(\S+)/.exec(className || "")?.[1]?.toLowerCase();
}

// Diagram keywords Mermaid opens with. Local models often drop the fence tag (``` alone) but
// still write `graph TD` on the first line — that is unambiguous enough to draw. Only the FIRST
// non-comment line counts, and a bare keyword must stand alone on it, so a Python block that
// opens with `timeline = load()` stays code.
const MERMAID_FIRST_LINE =
  /^(?:(?:graph|flowchart)[ \t]+(?:TD|TB|BT|LR|RL)\b.*|(?:sequenceDiagram|classDiagram(?:-v2)?|stateDiagram(?:-v2)?|erDiagram|gantt|mindmap|timeline|journey|gitGraph|quadrantChart|xychart-beta|sankey-beta|block-beta|requirementDiagram|C4Context|C4Container|C4Component|architecture-beta|kanban)[ \t]*|pie(?:[ \t]+(?:title|showData)\b.*)?[ \t]*)$/;

export function isMermaid(lang: string | undefined, text: string): boolean {
  if (lang) return MERMAID_LANGS.has(lang);
  const first = text
    .split("\n")
    .map((l) => l.trim())
    .find((l) => l && !l.startsWith("%%"));
  return !!first && MERMAID_FIRST_LINE.test(first);
}

// A ```latex fence is a formula unless it is a whole document or preamble: KaTeX typesets math
// only, so `\documentclass…` stays a code block (with its copy button) instead of an error.
const TEX_DOCUMENT = /\\(?:documentclass|usepackage|begin\{document\}|section\*?\{|chapter\*?\{|input\{|include\{|maketitle)/;

export function isMath(lang: string | undefined, text: string): boolean {
  if (!lang) return false;
  if (MATH_LANGS.has(lang)) return true;
  if (TEX_LANGS.has(lang)) return !TEX_DOCUMENT.test(text);
  return false;
}
