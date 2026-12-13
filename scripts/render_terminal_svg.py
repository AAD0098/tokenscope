"""Render real command output as an animated terminal SVG (stdlib only).

Usage:
    python scripts/render_terminal_svg.py --out docs/img/demo.svg \
        --step "tokenscope demo --out demo" --step "tokenscope profile --home demo" ...

Each --step is run in a throw-away sandbox directory, with the current Python (``python -m tokenscope`` when the
command starts with ``tokenscope``). Its stdout is captured and the frames are played one after another: the command
is typed, then its output appears. The SVG uses CSS animations only (no JavaScript), so it renders as an <img> on
GitHub.

Safety rules (the SVG is meant to be committed):
* HOME, USERPROFILE, APPDATA, LOCALAPPDATA, HERMES_HOME, CLAUDE_CONFIG_DIR and TOKENSCOPE_HOME all point into the
  sandbox, so a step can never read a real ledger or transcript, even by mistake. Pass `--home <dir>` explicitly.
* A step must exit 0 (or a code named with --allow-exit); otherwise nothing is written.
* Before writing, the whole SVG text is searched for leak markers (home folder, user name, host name, working
  directory, temp folder, Python prefix, this repository's path). Any hit means nothing is written.
* Paths in --step use forward slashes (``--home C:/tmp/demo``); backslashes are not parsed.
* The sandbox folder in output is shown as `./` (the only edit to output; it is the steps' working directory).
* ANSI escapes and XML-illegal control characters are removed; lines longer than --cols end in an ellipsis; output
  longer than the screen is cut and the cut is marked. --display may only change the command text shown, one per
  --step, and the real commands are recorded in the SVG <desc>.
"""
from __future__ import annotations

import argparse
import getpass
import html
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile

CHAR_W = 7.8
LINE_H = 17
PAD = 16
BAR = 28
FONT = "ui-monospace,SFMono-Regular,Menlo,Consolas,'Liberation Mono',monospace"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")
ILLEGAL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


class RenderError(Exception):
    pass


def clean(text: str) -> str:
    """Remove ANSI sequences and characters that are not legal in XML 1.0."""
    return ILLEGAL.sub("", ANSI.sub("", text))


def sandbox_env(box: str, cols: int) -> dict:
    """A minimal environment: nothing from the real user profile, every home-like variable inside ``box``."""
    keep = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "TEMP", "TMP", "TMPDIR")
            if k in os.environ}
    here = {k: box for k in ("HOME", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "HERMES_HOME", "CLAUDE_CONFIG_DIR",
                             "TOKENSCOPE_HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME")}
    return {**keep, **here, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": ROOT, "COLUMNS": str(cols), "NO_COLOR": "1"}


def run(cmd: str, env: dict, cwd: str, allowed: set[int]) -> str:
    argv = shlex.split(cmd)
    if not argv:
        raise RenderError("empty --step")
    if argv[0] == "tokenscope":
        argv = [sys.executable, "-m", "tokenscope", *argv[1:]]
    out = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, cwd=cwd)
    if out.returncode not in allowed:
        raise RenderError(f"step {cmd!r} exited {out.returncode} (allowed: {sorted(allowed)}); nothing written")
    return out.stdout or ""


def scrub_box(text: str, box: str) -> str:
    """The only edit made to output: the sandbox folder (where every step runs) is shown as its working directory, ``.``."""
    for form in {box, box.replace("\\", "/"), os.path.realpath(box), os.path.realpath(box).replace("\\", "/")}:
        text = re.sub(re.escape(form) + r"[\/]?", lambda m: "./" if "/" in form else ".\\", text, flags=re.I)
    return text


def leak_markers(extra: tuple[str, ...] = ()) -> list[str]:
    """Strings that must not appear in the SVG: where the real user, machine and checkout live."""
    home = os.path.expanduser("~")
    cands = [home, home.replace("\\", "/"), home.replace("/", "\\"), getpass.getuser(), os.getcwd(), ROOT,
             ROOT.replace("\\", "/"), tempfile.gettempdir(), tempfile.gettempdir().replace("\\", "/"), sys.prefix,
             sys.prefix.replace("\\", "/"), os.environ.get("COMPUTERNAME", ""), os.environ.get("HOSTNAME", ""),
             socket.gethostname(), *extra]
    return sorted({c for c in cands if c and len(c) >= 3 and c not in ("/", "\\")}, key=len, reverse=True)


def find_leaks(text: str, markers: list[str]) -> list[str]:
    low = text.lower()
    return [m for m in markers if m.lower() in low]


def fit_line(line: str, cols: int) -> str:
    return line if len(line) <= cols else line[: max(cols - 1, 0)] + "…"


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
            parts.append(f'<text x="{PAD}" y="{y + (j + 1) * LINE_H}">{esc(fit_line(line, cols))}</text>')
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
        desc = "Real output of: " + "; ".join(shown)
        svg = build(frames, out_cols, rows, title, type_s, hold_s, desc)
        # the sandbox folder is checked as well: output that names it would name the machine's temp location
        hits = find_leaks(svg, leak_markers((box, *extra_markers)))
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
