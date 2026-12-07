// Second-chance fixes for flowcharts that fail Mermaid's parser. The renderer always tries the
// source as written first and only reaches for this when that throws, so a repair can never make
// a diagram that already parsed worse. Every rule below is a failure seen in model output and
// re-checked against mermaid@11's parser (mdcode.test.ts):
//   - labels with ( ) [ ] { } | left unquoted:  A[部长(兼)]   → A["部长(兼)"]
//   - edge labels with brackets:               -->|汇报(月)|  → -->|"汇报(月)"|
//   - non-Mermaid arrows:                       A → B, A -> B  → A --> B
//   - full-width pipes around edge labels:      -->｜标签｜     → -->|标签|
//   - `end` used as a node id (a keyword):      x --> end      → x --> end_
//   - lowercase direction:                      flowchart td   → flowchart TD
// Other diagram types come back unchanged: their grammars differ enough that guessing does
// more harm than good, and the prompt (coworker/agent.py) covers them.

const HEADER = /^(\s*(?:flowchart|graph)[ \t]+)(td|tb|bt|lr|rl)\b/i;
const OPEN_TO_CLOSE: Record<string, string> = { "[": "]", "(": ")", "{": "}" };
const RISKY_IN_LABEL = /[()[\]{}|]/;
const ID_CHAR = /[\p{L}\p{N}_]/u;
const ARROWS = /\s*(?:⟶|⟹|→|⇒|——>|—>|－－>|－>|(?<![-=.<])->(?!>))\s*/g;

export function repairMermaid(src: string): string {
  const lines = src.split("\n");
  const headerAt = lines.findIndex((l) => l.trim() && !l.trim().startsWith("%%"));
  if (headerAt === -1 || !/^\s*(?:flowchart|graph)\b/i.test(lines[headerAt])) return src;
  lines[headerAt] = lines[headerAt].replace(HEADER, (_m, lead: string, dir: string) => lead + dir.toUpperCase());
  for (let n = headerAt + 1; n < lines.length; n++) {
    const line = lines[n];
    const t = line.trim();
    if (!t || t.startsWith("%%") || t === "end" || /^(?:classDef|style|linkStyle|click)\b/.test(t)) continue;
    lines[n] = repairLine(line.replace(/｜([^｜\n]*)｜/g, "|$1|"));
  }
  return lines.join("\n");
}

function quote(label: string): string {
  return '"' + label.replace(/"/g, "#quot;") + '"';
}

// One pass over a statement line. Quoted strings are copied through; shape labels and edge
// labels are cut out whole (quoted when risky); everything else at depth 0 — the "syntax" part
// of the line — gets the arrow and `end` fixes.
function repairLine(line: string): string {
  let out = "";
  let plain = "";
  const flush = () => {
    out += fixSyntax(plain);
    plain = "";
  };
  let i = 0;
  while (i < line.length) {
    const c = line[i];
    if (c === '"') {
      const end = line.indexOf('"', i + 1);
      const stop = end === -1 ? line.length : end + 1;
      flush();
      out += line.slice(i, stop);
      i = stop;
      continue;
    }
    if (c in OPEN_TO_CLOSE && i > 0 && ID_CHAR.test(line[i - 1])) {
      const next = line[i + 1];
      // Multi-char shapes (([ ]), [[ ]], (( )), {{ }}, [/ /], [( )]) and already-quoted labels
      // are left as they are.
      if (next === '"' || (next !== undefined && "[({/\\>".includes(next))) {
        plain += c;
        i++;
        continue;
      }
      const close = matchClose(line, i);
      if (close !== -1) {
        const label = line.slice(i + 1, close);
        flush();
        out += c + (RISKY_IN_LABEL.test(label) ? quote(label.trim()) : label) + line[close];
        i = close + 1;
        continue;
      }
    }
    if (c === "|") {
      const close = line.indexOf("|", i + 1);
      if (close !== -1) {
        const label = line.slice(i + 1, close);
        flush();
        out += "|" + (RISKY_IN_LABEL.test(label) && !label.trim().startsWith('"') ? quote(label.trim()) : label) + "|";
        i = close + 1;
        continue;
      }
    }
    plain += c;
    i++;
  }
  flush();
  return out;
}

// The closing bracket for the shape opened at `open`: same-type brackets nest, other types are
// just label text — which is exactly why `A[部长(兼)]` needs quoting in the first place.
function matchClose(line: string, open: number): number {
  const o = line[open];
  const cl = OPEN_TO_CLOSE[o];
  let depth = 0;
  for (let k = open; k < line.length; k++) {
    if (line[k] === o) depth++;
    else if (line[k] === cl && --depth === 0) return k;
  }
  return -1;
}

function fixSyntax(s: string): string {
  if (!s) return s;
  return s
    .replace(ARROWS, " --> ")
    .replace(/(^|[^\p{L}\p{N}_])end(?![\p{L}\p{N}_])/gu, "$1end_");
}
