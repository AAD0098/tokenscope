"""Render real command output as an animated terminal SVG (stdlib only).

Usage:
    python scripts/render_terminal_svg.py --out docs/img/demo.svg \
        --step "tokenscope demo --out demo" --step "tokenscope profile --home demo" ...

Each --step is run in a throw-away sandbox directory, with the current Python (``python -m tokenscope`` when the
command starts with ``tokenscope``). Its stdout is captured and the frames are played one after another: the command
is typed, then its output appears. The SVG uses CSS animations only (no JavaScript), so it renders as an <img> on
GitHub.

Safety rules (the SVG is meant to be committed):
* Steps run in a throw-away working directory with HOME, USERPROFILE, APPDATA, LOCALAPPDATA, HERMES_HOME,
  CLAUDE_CONFIG_DIR, TOKENSCOPE_HOME and the temp variables pointing into it and a trimmed PATH, so default locations
  never reach a real ledger or transcript. This is NOT a security boundary: a step could name any path, so steps
  containing `..` or an absolute path (other than the Python interpreter) are rejected.
* A step must exit 0 (or a code named with --allow-exit); otherwise nothing is written.
* Before writing, the whole SVG text is searched for leak markers (home folder, user name, host name, working
  directory, temp folder, Python prefix, this repository's path). Any hit means nothing is written.
* Paths in --step use forward slashes (``--home C:/tmp/demo``); backslashes are not parsed.
* Edits made to output: the sandbox folder is shown as `./` (it is the steps' working directory), ANSI/control
  characters are removed, and long output is cut (marked).
* ANSI escapes and XML-illegal control characters are removed; lines longer than --cols end in an ellipsis; output
  longer than the screen is cut and the cut is marked. --display may only change the command text shown, one per
  --step, and the real commands are recorded in the SVG <desc>.
"""
from __future__ import annotations

import argparse
import getpass
import html
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
import unicodedata

CHAR_W = 7.8
LINE_H = 17
PAD = 16
BAR = 28
FONT = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
# XML 1.0 forbids these: C0 controls except tab/newline/CR, DEL, and the U+FFFE/U+FFFF noncharacters
ILLEGAL = {c: None for c in [*range(0, 9), 11, 12, *range(14, 32), 127, 0xFFFE, 0xFFFF]}


class RenderError(Exception):
    pass


def clean(text: str) -> str:
    """Remove ANSI sequences and characters that are not legal in XML 1.0."""
    return ANSI.sub("", text).translate(ILLEGAL)


def sandbox_env(box: str, cols: int) -> dict:
    """A minimal environment: nothing from the real user profile, every home-like variable inside ``box``."""
    keep = {k: os.environ[k] for k in ("SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT") if k in os.environ}
    path = os.pathsep.join(dict.fromkeys(p for p in (os.path.dirname(sys.executable), os.environ.get("SYSTEMROOT", ""),
                                                      os.path.join(os.environ.get("SYSTEMROOT", ""), "System32")) if p))
    here = {k: box for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HERMES_HOME", "CLAUDE_CONFIG_DIR",
                             "TOKENSCOPE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "TEMP", "TMP", "TMPDIR")}
    return {**keep, **here, "PATH": path, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": ROOT, "COLUMNS": str(cols), "NO_COLOR": "1"}


def check_step(argv: list[str]) -> None:
    """Refuse arguments that point outside the sandbox working directory (the sandbox itself is not a boundary)."""
    exe = os.path.normcase(os.path.abspath(sys.executable))
    for i, tok in enumerate(argv):
        for part in re.split(r"[=,;]", tok):
            if ".." in re.split(r"[\\/]", part):
                raise RenderError(f"step argument {tok!r} contains '..': use paths inside the working directory")
            if i == 0 and os.path.normcase(os.path.abspath(part)) == exe:
                continue
            if part and (os.path.isabs(part) or re.match(r"^[A-Za-z]:", part) or part.startswith(("\\", "/", "~"))):
                raise RenderError(f"step argument {tok!r} is an absolute path: use a relative path (steps run in a "
                                  "throw-away working directory)")


def run(cmd: str, env: dict, cwd: str, allowed: set[int]) -> str:
    argv = shlex.split(cmd)
    if not argv:
        raise RenderError("empty --step")
    check_step(argv)
    if argv[0] == "tokenscope":
        argv = [sys.executable, "-m", "tokenscope", *argv[1:]]
    out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd)
    if out.returncode not in allowed:
        print(out.stderr[-2000:], file=sys.stderr)  # console only, never the SVG
        raise RenderError(f"step {cmd!r} exited {out.returncode} (allowed: {sorted(allowed)}); nothing written")
    return out.stdout or ""


def scrub_box(text: str, box: str) -> str:
    """Show the sandbox folder (every step's working directory) as ``./``; the other edits are listed in the module doc."""
    real = os.path.realpath(box)
    forms = {box, box.replace("\\", "/"), real, real.replace("\\", "/")}
    for form in sorted(forms, key=len, reverse=True):  # longest first: /private/var/x contains /var/x
        text = re.sub(re.escape(form) + r"[\\/]?", "./", text, flags=re.I)
    return text


def variants(m: str) -> list[str]:
    """The same path or name as it may appear in output: slashes either way, JSON-escaped, real path, %20 for spaces.
    Known gaps: Windows 8.3 short names and percent-encoded non-ASCII (the bare user-name marker usually still fires)."""
    out = {m, m.replace("\\", "/"), m.replace("/", "\\"), os.path.realpath(m) if os.sep in m or "/" in m else m}
    out |= {json.dumps(v)[1:-1] for v in list(out)} | {v.replace(" ", "%20") for v in list(out)}
    return [unicodedata.normalize("NFC", v) for v in out if v]


def leak_markers(extra: tuple[str, ...] = ()) -> list[str]:
    """Strings that must not appear in the SVG: where the real user, machine and checkout live."""
    home = os.path.expanduser("~")
    cands = [home, home.replace("\\", "/"), home.replace("/", "\\"), getpass.getuser(), os.getcwd(), ROOT,
             ROOT.replace("\\", "/"), tempfile.gettempdir(), tempfile.gettempdir().replace("\\", "/"), sys.prefix,
             sys.prefix.replace("\\", "/"), os.environ.get("COMPUTERNAME", ""), os.environ.get("HOSTNAME", ""),
             socket.gethostname(), *extra]
    full = {v for c in cands if c and len(c) >= 3 and c not in ("/", "\\") for v in variants(c)}
    return sorted(full, key=len, reverse=True)


def find_leaks(text: str, markers: list[str]) -> list[str]:
    low = unicodedata.normalize("NFC", html.unescape(text)).casefold()
    return [m for m in markers if unicodedata.normalize("NFC", m).casefold() in low]


def fit_line(line: str, cols: int) -> str:
    return line if len(line) <= cols else line[: max(cols - 1, 0)] + "…"


BLOCKS = re.compile(r"[█▓▒░]+")
# Shade glyphs fall back to different fonts per platform: they come out as tall, speckled light boxes that overlap
# the line above. Bars are drawn as rectangles on the character grid instead; each text run gets its own x so a
# font with a different advance width cannot shift the text against the bars.
BLOCK_FILL = {"█": "#7fdbca", "▓": "#7fdbca", "▒": "#3a6f7a", "░": "#1d3b53"}


def line_svg(line: str, y: float, x0: float = PAD) -> list[str]:
    """SVG elements for one output line: text runs plus rectangles for any block/shade characters."""
    out, pos = [], 0
    for m in [*BLOCKS.finditer(line), None]:
        end = m.start() if m else len(line)
        seg = line[pos:end]
        if seg.strip():
            lead = len(seg) - len(seg.lstrip(" "))
            out.append(f'<text x="{x0 + (pos + lead) * CHAR_W:.1f}" y="{y}">{html.escape(clean(seg[lead:]))}</text>')
        if m:
            for k, ch in enumerate(m.group()):  # one rect per character: full cells with a thin seam hidden by overlap
                out.append(f'<rect x="{x0 + (m.start() + k) * CHAR_W:.1f}" y="{y - 9.5}" width="{CHAR_W + 0.3:.1f}" '
                           f'height="8" fill="{BLOCK_FILL[ch]}"/>')
            pos = m.end()
    return out


def build(frames: list[tuple[str, list[str]]], cols: int, rows: int, title: str, type_s: float, hold_s: float,
          desc: str = "") -> str:
    width = int(cols * CHAR_W + 2 * PAD)
    height = int(rows * LINE_H + 2 * PAD + BAR)
    durs = [type_s + 0.4 + hold_s for _ in frames]
    total = sum(durs)
    esc = lambda s: html.escape(clean(s))  # noqa: E731
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{esc(title)}">',
        f"<title>{esc(title)}</title>",
    ]
    if desc:
        parts.append(f"<desc>{esc(desc)}</desc>")
    parts += [
        "<style>",
        f"text{{font-family:{FONT};font-size:13px;white-space:pre;fill:#d6deeb}}",
        ".p{fill:#7fdbca}.c{fill:#ffffff}.f{opacity:0}",
    ]
    t0 = 0.0
    for i, d in enumerate(durs):
        a, b = t0 / total * 100, (t0 + d) / total * 100
        eps = 0.01
        parts.append(
            f"@keyframes v{i}{{0%,{max(a - eps, 0):.3f}%{{opacity:0}}{a:.3f}%,{b - eps:.3f}%{{opacity:1}}"
            f"{b:.3f}%,100%{{opacity:0}}}}"
            f".f{i}{{animation:v{i} {total:.2f}s linear infinite}}"
        )
        ty = type_s / total * 100
        parts.append(
            f"@keyframes t{i}{{0%,{a:.3f}%{{transform:translateX(0px)}}{a + ty:.3f}%,100%{{transform:translateX({width}px)}}}}"
            f".t{i}{{animation:t{i} {total:.2f}s steps(40,end) infinite}}"
        )
        o = (t0 + type_s + 0.3) / total * 100
        parts.append(
            f"@keyframes o{i}{{0%,{o:.3f}%{{opacity:0}}{o + eps:.3f}%,100%{{opacity:1}}}}"
            f".o{i}{{animation:o{i} {total:.2f}s linear infinite}}"
        )
        t0 += d
    parts.append("</style>")
    parts.append(f'<rect width="{width}" height="{height}" rx="8" fill="#011627"/>')
    parts.append(f'<rect width="{width}" height="{BAR}" rx="8" fill="#0b2942"/>')
    parts.append(f'<rect y="{BAR - 8}" width="{width}" height="8" fill="#0b2942"/>')
    for k, col in enumerate(("#ff5f56", "#ffbd2e", "#27c93f")):
        parts.append(f'<circle cx="{PAD + k * 18}" cy="{BAR / 2}" r="5.5" fill="{col}"/>')
    parts.append(f'<text x="{width / 2}" y="{BAR / 2 + 4}" text-anchor="middle" '
                 f'style="fill:#8badc1;font-size:12px">{esc(title)}</text>')
    for i, (cmd, lines) in enumerate(frames):
        y = BAR + PAD + 12
        parts.append(f'<g class="f f{i}">')
        parts.append(f'<text x="{PAD}" y="{y}"><tspan class="p">$ </tspan>'
                     f'<tspan class="c">{esc(fit_line(cmd, cols - 2))}</tspan></text>')
        parts.append(f'<rect class="t{i}" x="{PAD + 2 * CHAR_W}" y="{y - 13}" width="{width}" '
                     f'height="{LINE_H + 2}" fill="#011627"/>')
        parts.append(f'<g class="o{i}">')
        for j, line in enumerate(lines[: rows - 1]):
            parts += line_svg(fit_line(line, cols), y + (j + 1) * LINE_H)
        parts.append("</g></g>")
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def cut(lines: list[str], cap: int) -> list[str]:
    if len(lines) > cap:
        return lines[: cap - 1] + [f"... ({len(lines) - cap + 1} more lines)"]
    return lines


def render(steps: list[str], display: list[str], *, out_cols: int = 100, rows: int = 34, max_lines: int = 0,
           title: str = "tokenscope", type_s: float = 1.6, hold_s: float = 6.0, allowed: set[int] | None = None,
           extra_markers: tuple[str, ...] = ()) -> str:
    """The SVG text for ``steps``; raises RenderError instead of returning anything that could leak or mislead."""
    if display and len(display) != len(steps):
        raise RenderError(f"--display given {len(display)} times for {len(steps)} --step; give one per step or none")
    if max_lines < 0 or rows < 2 or out_cols < 20:
        raise RenderError("--max-lines must be >= 1 when given, --rows >= 2, --cols >= 20")
    cap = min(max_lines or rows - 1, rows - 1)
    allowed = allowed if allowed is not None else {0}
    exe = sys.executable.replace("\\", "/")
    shown = [c.replace(sys.executable, "python").replace(exe, "python") for c in steps]  # never show the interpreter path
    frames = []
    with tempfile.TemporaryDirectory(prefix="tsrender-") as box:
        env = sandbox_env(box, out_cols)
        for i, cmd in enumerate(steps):
            text = scrub_box(clean(run(cmd, env, box, allowed)), box).rstrip("\n").expandtabs()
            frames.append((display[i] if display else shown[i], cut(text.splitlines(), cap)))
        raw_text = "\n".join([*(c for c, _ in frames), *(line for _, ls in frames for line in ls), title, *shown])
        desc = "Real output of: " + "; ".join(shown)
        svg = build(frames, out_cols, rows, title, type_s, hold_s, desc)
        # the sandbox folder is checked as well: output that names it would name the machine's temp location
        markers = leak_markers((box, *extra_markers))
        hits = find_leaks(svg, markers) or find_leaks(raw_text, markers)  # raw text too: escaping or cutting can hide a hit
    if hits:
        raise RenderError(f"refusing to write: the output contains {len(hits)} private-looking value(s) "
                          f"(first: {hits[0][:3]}..., {len(hits[0])} chars). Use --home with a relative path, or edit the step.")
    return svg


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--step", action="append", required=True, help="command to run and show")
    ap.add_argument("--display", action="append", default=[],
                    help="text to show instead of the real command; give once per --step or not at all")
    ap.add_argument("--allow-exit", action="append", type=int, default=[], help="extra exit code that is expected")
    ap.add_argument("--cols", type=int, default=100)
    ap.add_argument("--rows", type=int, default=34)
    ap.add_argument("--max-lines", type=int, default=0, help="cut output after N lines (marked); at most rows-1")
    ap.add_argument("--title", default="tokenscope")
    ap.add_argument("--type-seconds", type=float, default=1.6)
    ap.add_argument("--hold-seconds", type=float, default=6.0)
    a = ap.parse_args(argv)
    try:
        svg = render(a.step, a.display, out_cols=a.cols, rows=a.rows, max_lines=a.max_lines, title=a.title,
                     type_s=a.type_seconds, hold_s=a.hold_seconds, allowed={0, *a.allow_exit})
    except RenderError as e:
        print(f"render_terminal_svg: {e}", file=sys.stderr)
        return 2
    with open(a.out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(svg)
    print(f"wrote {a.out}: {len(a.step)} frames, {len(svg)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
