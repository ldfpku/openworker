// Lazy engines. Mermaid (~2 MB with its diagram chunks) and KaTeX (+ fonts) are only fetched the
// first time a message actually contains a diagram or a formula, so a plain chat never pays for
// them. Both are bundled (no CDN): the app runs offline next to local models.
import { useEffect, useState } from "react";
import type { Mermaid, MermaidConfig } from "mermaid";
import type katexType from "katex";

type Katex = typeof katexType;

let katexInstance: Katex | null = null;
let katexPromise: Promise<Katex> | null = null;

export function loadKatex(): Promise<Katex> {
  if (!katexPromise) {
    katexPromise = Promise.all([import("katex"), import("katex/dist/katex.min.css")]).then(async ([m]) => {
      // \ce{H2O} / \pu{} — chemistry shows up in reports more than one would think.
      await import("katex/contrib/mhchem").catch(() => undefined);
      katexInstance = m.default;
      return m.default;
    });
    katexPromise.catch(() => {
      katexPromise = null;
    });
  }
  return katexPromise;
}

/** KaTeX once loaded; null on the very first render (callers show the raw TeX meanwhile). */
export function useKatex(): Katex | null {
  const [k, setK] = useState<Katex | null>(katexInstance);
  useEffect(() => {
    if (k) return;
    let live = true;
    loadKatex()
      .then((v) => live && setK(() => v))
      .catch(() => {});
    return () => {
      live = false;
    };
  }, [k]);
  return k;
}

/** Follows the app's light/dark switch (theme.ts writes it to <html data-theme>). */
export function useDarkTheme(): boolean {
  const read = () => document.documentElement.dataset.theme === "dark";
  const [dark, setDark] = useState(read);
  useEffect(() => {
    const obs = new MutationObserver(() => setDark(read()));
    obs.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme"] });
    return () => obs.disconnect();
  }, []);
  return dark;
}

let mermaidPromise: Promise<Mermaid> | null = null;

function loadMermaid(): Promise<Mermaid> {
  if (!mermaidPromise) {
    mermaidPromise = import("mermaid").then((m) => m.default);
    mermaidPromise.catch(() => {
      mermaidPromise = null;
    });
  }
  return mermaidPromise;
}

// The app's own palette (styles.css :root / [data-theme=dark]) as Mermaid's `base` theme
// variables — Mermaid derives shades from real colors, so CSS variables can't be passed through.
function themeConfig(dark: boolean): MermaidConfig {
  const font =
    getComputedStyle(document.body).fontFamily ||
    '-apple-system, system-ui, "PingFang SC", "Microsoft YaHei", sans-serif';
  return {
    startOnLoad: false,
    securityLevel: "strict",
    suppressErrorRendering: true,
    theme: "base",
    fontFamily: font,
    themeVariables: dark
      ? {
          darkMode: true,
          background: "#1c1e22",
          fontFamily: font,
          fontSize: "14px",
          primaryColor: "#1c2a44",
          primaryBorderColor: "#4c8dff",
          primaryTextColor: "#e6e8eb",
          secondaryColor: "#23262c",
          tertiaryColor: "#1a1c20",
          lineColor: "#9aa1ab",
          textColor: "#e6e8eb",
          noteBkgColor: "#36280f",
          noteTextColor: "#e8b04b",
        }
      : {
          darkMode: false,
          background: "#ffffff",
          fontFamily: font,
          fontSize: "14px",
          primaryColor: "#e9f0fd",
          primaryBorderColor: "#2563eb",
          primaryTextColor: "#17191c",
          secondaryColor: "#f5f6f7",
          tertiaryColor: "#ffffff",
          lineColor: "#6f7680",
          textColor: "#17191c",
          noteBkgColor: "#fef3c7",
          noteTextColor: "#92400e",
        },
  };
}

// Mermaid keeps global config and measures text in a scratch node it adds to <body>, so renders
// go one at a time.
let queue: Promise<unknown> = Promise.resolve();
let seq = 0;

/** Parse, then render to an SVG string. Throws the parser's message on bad syntax. */
export function renderMermaid(code: string, dark: boolean): Promise<string> {
  const run = async () => {
    const mermaid = await loadMermaid();
    mermaid.initialize(themeConfig(dark));
    const id = `ocw-mmd-${++seq}`;
    try {
      await mermaid.parse(code);
      const { svg } = await mermaid.render(id, code);
      return svg;
    } finally {
      // On failure Mermaid can leave its scratch container behind.
      document.getElementById(id)?.remove();
      document.getElementById("d" + id)?.remove();
    }
  };
  const p = queue.then(run, run);
  queue = p.catch(() => undefined);
  return p;
}
