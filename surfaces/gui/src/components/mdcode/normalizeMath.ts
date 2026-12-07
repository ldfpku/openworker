// Math delimiters, normalized BEFORE remark parses the message.
//
// remark-math only knows `$…$` / `$$…$$`, but models — the local Qwen line especially — write
// LaTeX's own `\(…\)` and `\[…\]` just as often, and markdown would eat those as escaped
// brackets. And a single `$` is also money: "预算 $5 到 $10" must not typeset "5 到 " as math.
// So, outside code (fenced blocks and inline spans, which are left byte-for-byte alone):
//   - `\[ … \]` (own lines, or a whole line) and a whole-line `$$ … $$` become a `$$` block;
//   - inline `\( … \)` becomes `$…$`; inline `\[ … \]` becomes `$$…$$` when it reads as TeX
//     (a bare `\[1\]` is a citation someone escaped, and stays one);
//   - a `$` that cannot open/close inline math under Pandoc's rule — the opener is followed by
//     a non-space, the closer preceded by a non-space and not followed by a digit — is
//     escaped to `\$`, so it renders as a dollar sign instead of swallowing the text after it.

const FENCE = /^([ \t>]*)(`{3,}|~{3,})/;

export function normalizeMath(src: string): string {
  if (!/[$\\]/.test(src)) return src;
  const lines = src.split("\n");
  const out: string[] = [];
  let fence: string | null = null;
  let block: "dollar" | "bracket" | null = null;

  for (const line of lines) {
    if (fence) {
      out.push(line);
      const m = FENCE.exec(line);
      if (m && m[2][0] === fence[0] && m[2].length >= fence.length && !line.slice(m[0].length).trim()) {
        fence = null;
      }
      continue;
    }
    const prefix = /^[ \t>]*/.exec(line)![0];
    const body = line.slice(prefix.length).trim();

    if (block) {
      const closer = block === "dollar" ? "$$" : "\\]";
      if (body === closer) {
        out.push(prefix + "$$");
        block = null;
      } else if (body.endsWith(closer)) {
        out.push(prefix + body.slice(0, -closer.length).trimEnd(), prefix + "$$");
        block = null;
      } else {
        out.push(line);
      }
      continue;
    }

    const f = FENCE.exec(line);
    if (f) {
      fence = f[2];
      out.push(line);
      continue;
    }
    if (body === "$$") {
      block = "dollar";
      out.push(line);
      continue;
    }
    if (body === "\\[") {
      block = "bracket";
      out.push(prefix + "$$");
      continue;
    }
    // A whole line of display math: `$$ x $$` or `\[ x \]` → its own block, so it is centered
    // display math rather than inline math sitting alone in a paragraph.
    const whole = /^\$\$(.+?)\$\$$/.exec(body) || /^\\\[(.+?)\\\]$/.exec(body);
    if (whole && !whole[1].includes("$$") && looksLikeTex(whole[1], body.startsWith("$$"))) {
      out.push(prefix + "$$", prefix + whole[1].trim(), prefix + "$$");
      continue;
    }
    // An opener carrying the first line of content: `$$ x = 1` / `\[ x = 1` (closed later).
    const open = /^\$\$([^$]+)$/.exec(body) || /^\\\[((?:(?!\\\]).)+)$/.exec(body);
    if (open && looksLikeTex(open[1], body.startsWith("$$"))) {
      block = body.startsWith("$$") ? "dollar" : "bracket";
      out.push(prefix + "$$", prefix + open[1].trim());
      continue;
    }
    out.push(fixInline(line));
  }
  return out.join("\n");
}

// `\[…\]` is ambiguous: markdown authors escape brackets for literal `[1]`. Treat it as math only
// when the inside reads as TeX. `$$…$$` is unambiguous and always qualifies.
function looksLikeTex(inner: string, dollars: boolean): boolean {
  return dollars || /[\\^_=+{}]/.test(inner);
}

// Walk one line, leaving inline code spans untouched (a run of N backticks closes on the next
// run of exactly N; an unmatched run is literal text, as CommonMark has it).
function fixInline(line: string): string {
  let res = "";
  let i = 0;
  while (i < line.length) {
    const tick = line.indexOf("`", i);
    if (tick === -1) {
      res += fixText(line.slice(i));
      break;
    }
    res += fixText(line.slice(i, tick));
    let j = tick;
    while (line[j] === "`") j++;
    const run = j - tick;
    const close = findTickRun(line, run, j);
    if (close === -1) {
      res += line.slice(tick, j);
      i = j;
    } else {
      res += line.slice(tick, close + run);
      i = close + run;
    }
  }
  return res;
}

function findTickRun(line: string, run: number, from: number): number {
  let k = from;
  while (k < line.length) {
    const t = line.indexOf("`", k);
    if (t === -1) return -1;
    let e = t;
    while (line[e] === "`") e++;
    if (e - t === run) return t;
    k = e;
  }
  return -1;
}

function fixText(s: string): string {
  if (!/[$\\]/.test(s)) return s;
  const converted = s
    .replace(/\\\((.+?)\\\)/g, (_m, x: string) => "$" + x.trim() + "$")
    .replace(/\\\[(.+?)\\\]/g, (m, x: string) => (looksLikeTex(x, false) ? "$$" + x.trim() + "$$" : m));
  return escapeStrayDollars(converted);
}

const SPACE = /\s/;
const DIGIT = /[0-9]/;

function escapeStrayDollars(s: string): string {
  let out = "";
  let i = 0;
  while (i < s.length) {
    const c = s[i];
    if (c === "\\") {
      out += s.slice(i, i + 2);
      i += 2;
      continue;
    }
    if (c !== "$") {
      out += c;
      i++;
      continue;
    }
    if (s[i + 1] === "$") {
      // Inline `$$…$$`: keep a closed pair as math; a lone `$$` is literal.
      const end = s.indexOf("$$", i + 2);
      if (end > i + 2) {
        out += s.slice(i, end + 2);
        i = end + 2;
      } else {
        out += "\\$\\$";
        i += 2;
      }
      continue;
    }
    const close = closerFor(s, i);
    if (close === -1) {
      out += "\\$";
      i++;
    } else {
      out += s.slice(i, close + 1);
      i = close + 1;
    }
  }
  return out;
}

// remark-math closes inline math at the FIRST following `$`, so only that one is considered:
// if it fails Pandoc's closer test, the opener is money and gets escaped, and the next `$` is
// judged on its own.
function closerFor(s: string, open: number): number {
  const next = s[open + 1];
  if (next === undefined || SPACE.test(next)) return -1;
  for (let k = open + 1; k < s.length; k++) {
    if (s[k] === "\\") {
      k++;
      continue;
    }
    if (s[k] !== "$") continue;
    if (s[k + 1] === "$") return -1;
    if (SPACE.test(s[k - 1])) return -1;
    if (s[k + 1] !== undefined && DIGIT.test(s[k + 1])) return -1;
    return k;
  }
  return -1;
}
