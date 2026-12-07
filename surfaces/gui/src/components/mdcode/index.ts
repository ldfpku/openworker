// Markdown code rendering, in one place: fenced code, Mermaid diagrams and KaTeX math for every
// surface that renders markdown through <Markdown> (transcript, artifact viewer, help, library…).
//
//   remarkPlugins  — add MD_REMARK_PLUGINS (GFM + math syntax)
//   source         — run the text through normalizeMath() and provide it on MdSourceContext
//   components     — { pre: MdCodeBlock, code: MdInlineCode }
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";

export { MdCodeBlock, MdInlineCode, MdSourceContext, codeText } from "./MdCode";
export { MermaidBlock } from "./MermaidBlock";
export { MathBlock, InlineMath } from "./MathBlock";
export { normalizeMath } from "./normalizeMath";
export { repairMermaid } from "./mermaidRepair";
export { isMath, isMermaid, langOf } from "./lang";

export const MD_REMARK_PLUGINS = [remarkGfm, remarkMath];
