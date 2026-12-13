"""Render real command output as an animated terminal SVG (stdlib only).

Usage:
    python scripts/render_terminal_svg.py --out docs/img/demo.svg \
        --step "tokenscope demo --out demo" --step "tokenscope profile --home demo" ...

Each --step is run with the current Python (``python -m <cmd>`` when the
command starts with ``tokenscope``), its stdout is captured verbatim, and the
frames are played one after another: the command is typed, then its output
appears. The SVG uses CSS animations only (no JavaScript), so it renders as an
<img> on GitHub. Output is never edited; long outputs can be cut with
``--max-lines`` and the cut is marked.
"""
from __future__ import annotations

import argparse
import html
import os
import shlex
import subprocess
import sys

CHAR_W = 7.8
LINE_H = 17
PAD = 16
BAR = 28
FONT = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"


def run(cmd: str, env: dict) -> str:
    argv = shlex.split(cmd)
    if argv and argv[0] == "tokenscope":
        argv = [sys.executable, "-m", "tokenscope", *argv[1:]]
    out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", env=env)
    return (out.stdout or "") + (out.stderr if out.returncode not in (0, 1) else "")


def build(frames: list[tuple[str, list[str]]], cols: int, rows: int, title: str,
          type_s: float, hold_s: float) -> str:
    width = int(cols * CHAR_W + 2 * PAD)
    height = int(rows * LINE_H + 2 * PAD + BAR)
    durs = [type_s + 0.4 + hold_s for _ in frames]
    total = sum(durs)
    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
        f'viewBox="0 0 {width} {height}" role="img" aria-label="{html.escape(title)}">',
        f"<title>{html.escape(title)}</title>",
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
                 f'style="fill:#8badc1;font-size:12px">{html.escape(title)}</text>')
    for i, (cmd, lines) in enumerate(frames):
        y = BAR + PAD + 12
        parts.append(f'<g class="f f{i}">')
        parts.append(f'<text x="{PAD}" y="{y}"><tspan class="p">$ </tspan>'
                     f'<tspan class="c">{html.escape(cmd)}</tspan></text>')
        parts.append(f'<rect class="t{i}" x="{PAD + 2 * CHAR_W}" y="{y - 13}" width="{width}" '
                     f'height="{LINE_H + 2}" fill="#011627"/>')
        parts.append(f'<g class="o{i}">')
        for j, line in enumerate(lines[: rows - 1]):
            parts.append(f'<text x="{PAD}" y="{y + (j + 1) * LINE_H}">{html.escape(line[:cols])}</text>')
        parts.append("</g></g>")
    parts.append("</svg>")
    return "\n".join(parts) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--step", action="append", required=True, help="command to run and show")
    ap.add_argument("--display", action="append", default=[],
                    help="text to show instead of the real command for the matching --step (same order)")
    ap.add_argument("--cols", type=int, default=100)
    ap.add_argument("--rows", type=int, default=34)
    ap.add_argument("--max-lines", type=int, default=0, help="cut output after N lines (marked)")
    ap.add_argument("--title", default="tokenscope")
    ap.add_argument("--type-seconds", type=float, default=1.6)
    ap.add_argument("--hold-seconds", type=float, default=6.0)
    a = ap.parse_args(argv)
    env = dict(os.environ, PYTHONIOENCODING="utf-8", COLUMNS=str(a.cols), NO_COLOR="1")
    frames = []
    for i, cmd in enumerate(a.step):
        text = run(cmd, env).rstrip("\n").expandtabs()
        lines = text.splitlines()
        cap = a.max_lines or a.rows - 1
        if len(lines) > cap:
            lines = lines[: cap - 1] + [f"... ({len(lines) - cap + 1} more lines)"]
        shown = a.display[i] if i < len(a.display) else cmd
        frames.append((shown, lines))
    svg = build(frames, a.cols, a.rows, a.title, a.type_seconds, a.hold_seconds)
    with open(a.out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(svg)
    print(f"wrote {a.out}: {len(frames)} frames, {len(svg)} bytes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
