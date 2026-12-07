import { useMemo } from "react";
import { useTranslation } from "react-i18next";
import { CopyButton } from "../CopyButton";
import { Icon } from "../Icon";
import { useKatex } from "./loaders";

type Rendered = { html: string } | { error: string } | null;

function useTypeset(tex: string, displayMode: boolean): Rendered {
  const katex = useKatex();
  return useMemo(() => {
    if (!katex) return null;
    try {
      return {
        html: katex.renderToString(tex, {
          displayMode,
          throwOnError: true,
          // Models write \text{} with CJK, \\ in inline math, etc. — typeset, don't lecture.
          strict: "ignore",
          trust: false,
          output: "htmlAndMathml",
        }),
      };
    } catch (e) {
      return { error: e instanceof Error ? e.message : String(e) };
    }
  }, [katex, tex, displayMode]);
}

/** `$…$` inside a sentence. Until KaTeX loads, or if the TeX is bad, the source shows as code. */
export function InlineMath({ tex }: { tex: string }) {
  const r = useTypeset(tex, false);
  if (r && "html" in r) {
    return <span className="mdcode-math-inline" data-testid="math-inline" dangerouslySetInnerHTML={{ __html: r.html }} />;
  }
  return (
    <code className="mdcode-math-raw" title={r && "error" in r ? r.error : undefined}>
      {tex}
    </code>
  );
}

/** `$$…$$` and ```math / ```latex fences: centered display math with the TeX one click away. */
export function MathBlock({ tex, complete }: { tex: string; complete: boolean }) {
  const { t } = useTranslation();
  const r = useTypeset(tex, true);
  if (r && "html" in r) {
    return (
      <div className="mdcode-math" data-testid="math-block">
        <div className="mdcode-math-body" dangerouslySetInnerHTML={{ __html: r.html }} />
        <CopyButton text={tex} size={12} className="mdcode-math-copy" title={t("mdcode.copy_tex")} />
      </div>
    );
  }
  // Still loading, still streaming, or bad TeX: the source as a code block. The error line only
  // once the block is closed — a half-written formula is not a mistake yet.
  return (
    <div className="codeblock" data-testid="math-source">
      <div className="codeblock-head">
        <span className="codeblock-lang">math</span>
        <CopyButton text={tex} size={12} testId="codeblock-copy" className="ml-auto" />
      </div>
      {complete && r && "error" in r && (
        <div className="mdcode-error" data-testid="math-error">
          <Icon name="warning" size={12} />
          <span>
            {t("mdcode.math_error")} {r.error}
          </span>
        </div>
      )}
      <pre>
        <code>{tex}</code>
      </pre>
    </div>
  );
}
