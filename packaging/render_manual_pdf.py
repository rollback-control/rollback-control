"""Cross-platform Markdown-to-PDF renderer for the rollback_control User Manual.

Pure Python standard library (zero third-party pip dependencies required), using
locally installed headless Chromium / Microsoft Edge / Google Chrome for PDF
printing. Renders:
  - Executive cover page, running headers, and "Page X of Y" footers via CSS @page
  - Full GitHub-flavored Markdown (headings + clickable TOC anchors, tables,
    syntax-highlighted code blocks, callout blockquotes, nested lists)
  - Currency-safe LaTeX math (display equations and inline symbols without
    affecting USD/EUR monetary values such as $400 or $1,100)
  - Crisp, offline vector SVG rendering for Mermaid sequence diagrams and
    flowcharts (including subgraphs, diamonds, database cylinders, alt/else/opt)
  - Fail-closed output validation (%PDF- signature and minimum payload size)

This module is build-time only and is never imported by `rollback_control` at
runtime.
"""

from __future__ import annotations

import argparse
import html
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import tomllib
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_INPUT_MD = REPO_ROOT / "docs" / "USER_MANUAL.md"
CANONICAL_REPO_URL = "https://github.com/rollback-control/rollback-control"


def _load_scm_version_module() -> Any:
    """Load the shared stdlib-only version resolver by path (same logic as the build backend)."""
    module_path = REPO_ROOT / "src" / "rollback_control" / "_scm_version.py"
    spec = importlib.util.spec_from_file_location("_rollback_control_scm_version", module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load version resolver from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_scm_version = _load_scm_version_module()

# Minimal sane PDF payload size threshold (empty/corrupt prints are < 4 KB)
MIN_VALID_PDF_BYTES = 16_384

# ---------------------------------------------------------------------------
# Metadata & Link Rewriting
# ---------------------------------------------------------------------------


def load_package_metadata(repo_root: Path = REPO_ROOT) -> dict[str, str]:
    """Read package name, license and URLs from pyproject.toml; the version comes from the Git release tag."""
    pyproject_path = repo_root / "pyproject.toml"
    meta = {
        "name": "rollback_control",
        "version": _scm_version.resolve_version(repo_root),
        "description": (
            "Distributed Recovery Controller with Retained Obligations & "
            "Two-Gate Authorization"
        ),
        "license": "MIT",
        "repo_url": CANONICAL_REPO_URL,
    }
    if not pyproject_path.is_file():
        return meta
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project", {})
    if isinstance(project, dict):
        if isinstance(project.get("name"), str):
            meta["name"] = project["name"]
        if isinstance(project.get("description"), str):
            meta["description"] = project["description"]
        lic = project.get("license")
        if isinstance(lic, str):
            meta["license"] = lic
        elif isinstance(lic, dict) and isinstance(lic.get("text"), str):
            meta["license"] = lic["text"]
        urls = project.get("urls")
        if isinstance(urls, dict) and isinstance(urls.get("Repository"), str):
            meta["repo_url"] = urls["Repository"].rstrip("/")
    return meta


def github_heading_slug(heading_text: str) -> str:
    """Compute GitHub-compatible anchor slug matching USER_MANUAL.md TOC links."""
    # Strip markdown formatting (`code`, **bold**, *italic*, links) while keeping literal underscores
    plain = re.sub(r"`([^`]*)`", r"\1", heading_text)
    plain = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", plain)
    plain = re.sub(r"[*~]", "", plain)
    plain = plain.strip().lower()
    # Replace whitespace with hyphen, keep alphanumerics, underscores, and hyphens
    out_chars: list[str] = []
    for ch in plain:
        if ch.isalnum() or ch in ("_", "-"):
            out_chars.append(ch)
        elif ch.isspace():
            out_chars.append("-")
    slug = "".join(out_chars)
    return slug.strip("-")


def rewrite_relative_link(label: str, href: str, repo_url: str) -> tuple[str, str | None]:
    """Rewrite relative repo links that would break inside a standalone PDF."""
    normalized = href.strip()
    if normalized in ("../LICENSE", "LICENSE"):
        return ("LICENSE.txt", None)
    if normalized in ("../NOTICE", "NOTICE"):
        return ("NOTICE.txt", None)
    if normalized in ("../SECURITY.md", "SECURITY.md"):
        return (label, f"{repo_url}/blob/main/SECURITY.md")
    if normalized.startswith("../"):
        rel = normalized[3:].lstrip("/")
        return (label, f"{repo_url}/blob/main/{rel}")
    return (label, normalized)


# ---------------------------------------------------------------------------
# Currency-Safe LaTeX Math Rendering
# ---------------------------------------------------------------------------

_LATEX_SYMBOLS: dict[str, str] = {
    r"\rightarrow": "→",
    r"\to": "→",
    r"\leftarrow": "←",
    r"\leftrightarrow": "↔",
    r"\Rightarrow": "⇒",
    r"\ne": "≠",
    r"\neq": "≠",
    r"\le": "≤",
    r"\leq": "≤",
    r"\ge": "≥",
    r"\geq": "≥",
    r"\times": "×",
    r"\cdot": "·",
    r"\pm": "±",
    r"\infty": "∞",
    r"\approx": "≈",
    r"\langle": "⟨",
    r"\rangle": "⟩",
    r"\tau": "τ",
    r"\xi": "ξ",
    r"\epsilon": "ε",
    r"\varepsilon": "ε",
    r"\rho": "ρ",
    r"\alpha": "α",
    r"\beta": "β",
    r"\gamma": "γ",
    r"\delta": "δ",
    r"\Delta": "Δ",
    r"\lambda": "λ",
    r"\mu": "μ",
    r"\sigma": "σ",
    r"\omega": "ω",
    r"\min": "min",
    r"\max": "max",
}

_INLINE_MATH_PATTERN = re.compile(r"(?<!\$)\$(?!\$)([^$\n]+?)\$(?!\$)")


def _is_probable_latex_math(expr: str) -> bool:
    """Return True only when `$expr$` is genuine LaTeX math, never USD currency."""
    stripped = expr.strip()
    if not stripped:
        return False
    # Currency guard: starts with digit or comma/space after dollar (e.g. "$400 ... $800")
    if stripped[0].isdigit():
        return False
    # Never match multi-word English prose caught between two currency amounts
    if len(stripped) > 64:
        return False
    if "\\" in stripped or "_" in stripped or "^" in stripped:
        return True
    # Single-letter mathematical variables (e.g. $L$, $N$, $t$)
    if len(stripped) == 1 and stripped.isalpha():
        return True
    # Short mathematical tuple / variable expressions like "(a, b)" or "x = 1"
    return bool(re.fullmatch(r"[A-Za-z0-9(),=<>+\-/*.\s]{1,20}", stripped) and not stripped.isalpha())


def _render_latex_fragment(expr: str) -> str:
    """Convert a LaTeX math expression into clean typographic HTML."""
    work = expr.strip()

    # Handle \frac{num}{den} recursively (handles simple non-nested braces cleanly)
    frac_re = re.compile(r"\\frac\{([^{}]+)\}\{([^{}]+)\}")
    while True:
        match = frac_re.search(work)
        if not match:
            break
        num_html = _render_latex_fragment(match.group(1))
        den_html = _render_latex_fragment(match.group(2))
        frac_html = (
            '<span class="math-frac">'
            f'<span class="math-num">{num_html}</span>'
            f'<span class="math-den">{den_html}</span>'
            "</span>"
        )
        work = work[: match.start()] + f"\x00RAW:{frac_html}\x00" + work[match.end() :]

    # Protect already-rendered raw HTML blocks before escaping
    raw_slots: list[str] = []

    def _stash_raw(html_snippet: str) -> str:
        idx = len(raw_slots)
        raw_slots.append(html_snippet)
        return f"\x01SLOT{idx}\x01"

    work = re.sub(r"\x00RAW:(.*?)\x00", lambda m: _stash_raw(m.group(1)), work)

    # \mathbf{...} -> bold upright math
    work = re.sub(
        r"\\mathbf\{([^{}]+)\}",
        lambda m: _stash_raw(f'<strong class="math-bf">{html.escape(m.group(1))}</strong>'),
        work,
    )
    # \text{...} -> upright text inside math
    work = re.sub(
        r"\\text\{([^{}]+)\}",
        lambda m: _stash_raw(f'<span class="math-text">{html.escape(m.group(1))}</span>'),
        work,
    )

    # Replace LaTeX commands (longest first so \rightarrow precedes \to)
    for cmd in sorted(_LATEX_SYMBOLS, key=len, reverse=True):
        work = re.sub(re.escape(cmd) + r"(?![A-Za-z])", _LATEX_SYMBOLS[cmd], work)

    # Subscripts: _{...} or _x
    def _sub_brace(m: re.Match[str]) -> str:
        inner = m.group(1)
        return _stash_raw(f"<sub>{inner}</sub>")

    work = re.sub(r"_\{([^{}]+)\}", _sub_brace, work)
    work = re.sub(r"_([A-Za-z0-9])", lambda m: _stash_raw(f"<sub>{html.escape(m.group(1))}</sub>"), work)

    # Superscripts: ^{...} or ^x
    work = re.sub(r"\^\{([^{}]+)\}", lambda m: _stash_raw(f"<sup>{m.group(1)}</sup>"), work)
    work = re.sub(r"\^([A-Za-z0-9])", lambda m: _stash_raw(f"<sup>{html.escape(m.group(1))}</sup>"), work)

    # Escape any remaining literal HTML characters outside slots
    escaped = html.escape(work)

    # Restore stashed HTML (iteratively in case subscripts wrapped \text{} slots)
    for _ in range(4):
        if "\x01SLOT" not in escaped:
            break
        escaped = re.sub(
            r"\x01SLOT(\d+)\x01",
            lambda m: raw_slots[int(m.group(1))],
            escaped,
        )

    return escaped


def render_display_math(expr: str) -> str:
    """Render a `$$ ... $$` display equation block."""
    inner = _render_latex_fragment(expr)
    return f'<div class="math-display"><span class="math-expr">{inner}</span></div>'


def replace_inline_math(text: str, stash_fn: Any) -> str:
    """Replace valid inline `$...$` LaTeX tokens while leaving currency `$400` untouched."""

    def _repl(match: re.Match[str]) -> str:
        expr = match.group(1)
        if not _is_probable_latex_math(expr):
            return match.group(0)
        rendered = _render_latex_fragment(expr)
        # Single arrows or comparison symbols don't need italic math wrapper
        if rendered in ("→", "←", "↔", "⇒", "≠", "≤", "≥"):
            return stash_fn(f'<span class="math-op">{rendered}</span>')
        return stash_fn(f'<span class="math-inline">{rendered}</span>')

    return _INLINE_MATH_PATTERN.sub(_repl, text)


# ---------------------------------------------------------------------------
# Pure-Python Vector SVG Renderer for Mermaid Diagrams
# ---------------------------------------------------------------------------


def _svg_escape(text: str) -> str:
    return html.escape(text, quote=True)


def _wrap_svg_lines(text: str, max_chars: int) -> list[str]:
    """Split text on explicit <br/> or newlines and wrap long lines cleanly."""
    clean = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    lines: list[str] = []
    for raw_part in clean.split("\n"):
        part = raw_part.strip()
        if not part:
            continue
        wrapped = textwrap.wrap(part, width=max_chars, break_long_words=False, break_on_hyphens=False)
        lines.extend(wrapped if wrapped else [part])
    return lines or [""]


@dataclass
class _SeqParticipant:
    alias: str
    label: str
    is_actor: bool = False


@dataclass
class _SeqStep:
    kind: str  # "arrow", "note", "block_start", "block_else", "block_end"
    src: str = ""
    dst: str = ""
    style: str = ""  # "->>", "-->>", "--x", "->"
    text: str = ""
    number: int | None = None


@dataclass
class _SeqBlock:
    tag: str
    label: str
    y_start: float
    elses: list[tuple[float, str]] = field(default_factory=list)
    y_end: float = 0.0


def _render_sequence_svg(lines: list[str]) -> str:
    """Render a Mermaid sequenceDiagram block into a crisp vector SVG."""
    participants: list[_SeqParticipant] = []
    p_index: dict[str, int] = {}
    steps: list[_SeqStep] = []
    autonumber = False
    step_num = 0

    def _ensure_participant(alias: str, label: str | None = None, is_actor: bool = False) -> None:
        if alias not in p_index:
            p_index[alias] = len(participants)
            participants.append(_SeqParticipant(alias=alias, label=label or alias, is_actor=is_actor))

    for raw in lines[1:]:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        if line == "autonumber":
            autonumber = True
            continue
        m_part = re.match(r"^(participant|actor)\s+([A-Za-z0-9_]+)(?:\s+as\s+(.+))?$", line)
        if m_part:
            _ensure_participant(
                alias=m_part.group(2),
                label=(m_part.group(3) or m_part.group(2)).strip(),
                is_actor=(m_part.group(1) == "actor"),
            )
            continue
        m_note = re.match(r"^Note\s+over\s+([A-Za-z0-9_,\s]+):\s*(.+)$", line, flags=re.IGNORECASE)
        if m_note:
            targets = [t.strip() for t in m_note.group(1).split(",") if t.strip()]
            for t in targets:
                _ensure_participant(t)
            steps.append(_SeqStep(kind="note", src=targets[0], dst=targets[-1], text=m_note.group(2).strip()))
            continue
        m_block = re.match(r"^(alt|opt|loop)\s+(.+)$", line)
        if m_block:
            steps.append(_SeqStep(kind="block_start", style=m_block.group(1).upper(), text=m_block.group(2).strip()))
            continue
        m_else = re.match(r"^else\s*(.*)$", line)
        if m_else:
            steps.append(_SeqStep(kind="block_else", text=m_else.group(1).strip()))
            continue
        if line == "end":
            steps.append(_SeqStep(kind="block_end"))
            continue
        m_arrow = re.match(r"^([A-Za-z0-9_]+)\s*(-->>|->>|--x|->|-->)\s*([A-Za-z0-9_]+)\s*:\s*(.+)$", line)
        if m_arrow:
            src, style, dst, text = m_arrow.group(1), m_arrow.group(2), m_arrow.group(3), m_arrow.group(4).strip()
            _ensure_participant(src)
            _ensure_participant(dst)
            if autonumber:
                step_num += 1
            steps.append(
                _SeqStep(kind="arrow", src=src, dst=dst, style=style, text=text, number=step_num if autonumber else None)
            )

    if not participants:
        return ""

    num_p = len(participants)
    svg_width = 880
    margin_x = 34
    usable_w = svg_width - 2 * margin_x
    col_step = usable_w / max(num_p, 1)
    col_x = [margin_x + col_step * (i + 0.5) for i in range(num_p)]
    box_w = min(142.0, col_step - 14.0)
    header_y = 18.0
    header_h = 44.0

    # First pass: compute vertical layout & block frames
    y = header_y + header_h + 20.0
    elements_meta: list[tuple[_SeqStep, float, float, list[str]]] = []
    block_stack: list[_SeqBlock] = []
    finished_blocks: list[_SeqBlock] = []

    for st in steps:
        if st.kind == "block_start":
            blk = _SeqBlock(tag=st.style, label=st.text, y_start=y, y_end=y)
            block_stack.append(blk)
            y += 30.0
        elif st.kind == "block_else":
            if block_stack:
                block_stack[-1].elses.append((y, st.text))
            y += 28.0
        elif st.kind == "block_end":
            if block_stack:
                blk = block_stack.pop()
                blk.y_end = y + 6.0
                finished_blocks.append(blk)
            y += 14.0
        elif st.kind == "note":
            wrapped = _wrap_svg_lines(st.text, 76)
            h = max(28.0, 14.0 + len(wrapped) * 14.5)
            elements_meta.append((st, y, h, wrapped))
            y += h + 12.0
        elif st.kind == "arrow":
            i_src = p_index[st.src]
            i_dst = p_index[st.dst]
            if i_src == i_dst:
                wrapped = _wrap_svg_lines(st.text, 44)
                h = max(36.0, 18.0 + len(wrapped) * 14.0)
            else:
                span_px = abs(col_x[i_dst] - col_x[i_src])
                max_ch = max(28, int(span_px / 5.7))
                wrapped = _wrap_svg_lines(st.text, max_ch)
                h = max(32.0, 18.0 + len(wrapped) * 14.0)
            elements_meta.append((st, y, h, wrapped))
            y += h + 10.0

    footer_y = y + 10.0
    svg_height = int(footer_y + header_h + 18)

    out: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {svg_width} {svg_height}" '
        f'width="100%" class="mermaid-svg" role="img" aria-label="Sequence Diagram">',
        "<defs>",
        '  <marker id="seq-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">',
        '    <path d="M 0 1 L 10 5 L 0 9 z" fill="#1E3A5F"/>',
        "  </marker>",
        '  <marker id="seq-arrow-dash" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse">',
        '    <path d="M 0 1 L 10 5 L 0 9 z" fill="#475569"/>',
        "  </marker>",
        '  <marker id="seq-cross" viewBox="0 0 12 12" refX="6" refY="6" markerWidth="9" markerHeight="9" orient="auto">',
        '    <path d="M 2 2 L 10 10 M 10 2 L 2 10" stroke="#DC2626" stroke-width="2.2" stroke-linecap="round"/>',
        "  </marker>",
        "</defs>",
        f'<rect x="0" y="0" width="{svg_width}" height="{svg_height}" rx="8" fill="#FFFFFF" stroke="#E2E8F0" stroke-width="1"/>',
    ]

    # Lifelines
    out.extend(
        f'<line x1="{x:.1f}" y1="{header_y + header_h:.1f}" x2="{x:.1f}" y2="{footer_y:.1f}" '
        'stroke="#CBD5E1" stroke-width="1.4" stroke-dasharray="5,4"/>'
        for x in col_x
    )

    # Alt / Opt blocks (behind arrows)
    for blk in finished_blocks:
        bx = margin_x - 10
        bw = usable_w + 20
        by = blk.y_start
        bh = blk.y_end - by
        out.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bw:.1f}" height="{bh:.1f}" rx="5" '
            'fill="#F8FAFC" fill-opacity="0.72" stroke="#94A3B8" stroke-width="1.2" stroke-dasharray="5,3"/>'
        )
        tag = blk.tag
        tag_w = max(44, len(tag) * 9 + 16)
        out.append(
            f'<path d="M {bx:.1f} {by:.1f} h {tag_w} l -8 20 h -{tag_w - 8} z" fill="#1E3A5F"/>'
        )
        out.append(
            f'<text x="{bx + 8:.1f}" y="{by + 13.5:.1f}" font-family="Segoe UI, Arial, sans-serif" '
            f'font-size="10" font-weight="700" fill="#FFFFFF">{_svg_escape(tag)}</text>'
        )
        out.append(
            f'<text x="{bx + tag_w + 8:.1f}" y="{by + 14:.1f}" font-family="Segoe UI, Arial, sans-serif" '
            f'font-size="10.5" font-weight="600" fill="#334155">[{_svg_escape(blk.label)}]</text>'
        )
        for ey, elabel in blk.elses:
            out.append(
                f'<line x1="{bx:.1f}" y1="{ey:.1f}" x2="{bx + bw:.1f}" y2="{ey:.1f}" '
                'stroke="#94A3B8" stroke-width="1.1" stroke-dasharray="4,3"/>'
            )
            out.append(
                f'<text x="{bx + 10:.1f}" y="{ey + 14:.1f}" font-family="Segoe UI, Arial, sans-serif" '
                f'font-size="10.5" font-weight="600" fill="#334155">[else: {_svg_escape(elabel)}]</text>'
            )

    # Participant Header & Footer boxes
    def _draw_participant_box(px: float, py: float, part: _SeqParticipant) -> None:
        left = px - box_w / 2
        fill = "#EFF6FF" if part.is_actor else "#0F172A"
        stroke = "#2563EB" if part.is_actor else "#0F172A"
        txt_fill = "#1E3A8A" if part.is_actor else "#FFFFFF"
        out.append(
            f'<rect x="{left:.1f}" y="{py:.1f}" width="{box_w:.1f}" height="{header_h:.1f}" '
            f'rx="6" fill="{fill}" stroke="{stroke}" stroke-width="1.3"/>'
        )
        max_ch = max(12, int(box_w / 7.2))
        if " " not in part.label and "_" in part.label and len(part.label) > max_ch:
            # Wrap long underscore-delimited identifiers cleanly at underscore boundaries
            tokens = part.label.split("_")
            plines: list[str] = []
            cur = ""
            for tok in tokens:
                cand = f"{cur}_{tok}" if cur else tok
                if cur and len(cand) > max_ch:
                    plines.append(cur + "_")
                    cur = tok
                else:
                    cur = cand
            if cur:
                plines.append(cur)
            plines = plines[:2]
        else:
            plines = _wrap_svg_lines(part.label, max_ch)[:2]
        longest = max((len(p) for p in plines), default=1)
        p_font = 11.0 if longest * 6.4 <= (box_w - 10.0) else max(8.2, (box_w - 10.0) / max(longest, 1) * 1.55)
        base_y = py + (header_h / 2) - ((len(plines) - 1) * (p_font * 0.62)) + (p_font * 0.35)
        for idx, pl in enumerate(plines):
            out.append(
                f'<text x="{px:.1f}" y="{base_y + idx * (p_font * 1.25):.1f}" text-anchor="middle" '
                f'font-family="Segoe UI, Arial, sans-serif" font-size="{p_font:.1f}" font-weight="600" '
                f'fill="{txt_fill}">{_svg_escape(pl)}</text>'
            )

    for idx, part in enumerate(participants):
        _draw_participant_box(col_x[idx], header_y, part)
        _draw_participant_box(col_x[idx], footer_y, part)

    # Notes & Arrows
    for st, sy, sh, wrapped in elements_meta:
        if st.kind == "note":
            nx1 = margin_x + 8
            nw = usable_w - 16
            out.append(
                f'<rect x="{nx1:.1f}" y="{sy:.1f}" width="{nw:.1f}" height="{sh:.1f}" rx="4" '
                'fill="#FEF9C3" stroke="#EAB308" stroke-width="1.0"/>'
            )
            for li, ln in enumerate(wrapped):
                out.append(
                    f'<text x="{nx1 + 10:.1f}" y="{sy + 17 + li * 14.5:.1f}" '
                    'font-family="Segoe UI, Arial, sans-serif" font-size="10.5" font-weight="500" '
                    f'fill="#422006">{_svg_escape(ln)}</text>'
                )
        elif st.kind == "arrow":
            i_src = p_index[st.src]
            i_dst = p_index[st.dst]
            x1 = col_x[i_src]
            x2 = col_x[i_dst]
            is_dashed = st.style.startswith("--")
            is_cross = st.style.endswith("x")
            stroke_color = "#DC2626" if is_cross else ("#475569" if is_dashed else "#1E3A5F")
            dash_attr = ' stroke-dasharray="5,3"' if is_dashed else ""
            marker_id = "seq-cross" if is_cross else ("seq-arrow-dash" if is_dashed else "seq-arrow")

            line_y = sy + sh - 7.0
            if i_src == i_dst:
                loop_w = 42.0
                out.append(
                    f'<path d="M {x1:.1f} {line_y - 14:.1f} h {loop_w:.1f} v 14 h -{loop_w - 2:.1f}" '
                    f'fill="none" stroke="{stroke_color}" stroke-width="1.6"{dash_attr} '
                    f'marker-end="url(#{marker_id})"/>'
                )
                label_x = x1 + loop_w + 8.0
                anchor = "start"
                text_y_start = sy + 12.0
                if label_x + 220 > svg_width - 14:
                    label_x = x1 - 10.0
                    anchor = "end"
            else:
                # Shorten slightly near endpoints for crisp arrowhead landing
                dir_sign = 1.0 if x2 > x1 else -1.0
                end_x = x2 - (4.0 * dir_sign if not is_cross else 8.0 * dir_sign)
                out.append(
                    f'<line x1="{x1:.1f}" y1="{line_y:.1f}" x2="{end_x:.1f}" y2="{line_y:.1f}" '
                    f'stroke="{stroke_color}" stroke-width="1.6"{dash_attr} marker-end="url(#{marker_id})"/>'
                )
                label_x = (x1 + x2) / 2.0
                anchor = "middle"
                text_y_start = sy + 11.5

            # Step number badge
            if st.number is not None:
                badge_x = x1 + (11.0 if x2 >= x1 else -11.0)
                badge_y = line_y
                out.append(
                    f'<circle cx="{badge_x:.1f}" cy="{badge_y:.1f}" r="8" fill="#2563EB"/>'
                )
                out.append(
                    f'<text x="{badge_x:.1f}" y="{badge_y + 3.4:.1f}" text-anchor="middle" '
                    f'font-family="Segoe UI, Arial, sans-serif" font-size="9" font-weight="700" '
                    f'fill="#FFFFFF">{st.number}</text>'
                )

            # Label with subtle white halo for readability over lifelines
            for li, ln in enumerate(wrapped):
                ty = text_y_start + li * 13.5
                out.append(
                    f'<text x="{label_x:.1f}" y="{ty:.1f}" text-anchor="{anchor}" '
                    'font-family="Segoe UI, Arial, sans-serif" font-size="10.2" font-weight="500" '
                    'stroke="#FFFFFF" stroke-width="3.5" paint-order="stroke" '
                    f'fill="{"#991B1B" if is_cross else "#0F172A"}">{_svg_escape(ln)}</text>'
                )

    out.append("</svg>")
    return "\n".join(out)


@dataclass
class _FlowNode:
    node_id: str
    label: str
    shape: str = "rect"  # "rect", "diamond", "cylinder"
    subgraph: str | None = None


@dataclass
class _FlowEdge:
    src: str
    dst: str
    label: str = ""
    style: str = "solid"  # "solid", "dashed", "undirected"


def _parse_flow_node_token(token: str) -> tuple[str, str | None, str]:
    """Parse `ID`, `ID["Label"]`, `ID{"Label"}`, or `ID[("Label")]`."""
    tok = token.strip()
    m_cyl = re.match(r'^([A-Za-z0-9_]+)\[\("(.*)"\)\]$', tok)
    if m_cyl:
        return m_cyl.group(1), m_cyl.group(2), "cylinder"
    m_dia = re.match(r'^([A-Za-z0-9_]+)\{"?(.*?)"?\}$', tok)
    if m_dia:
        return m_dia.group(1), m_dia.group(2), "diamond"
    m_rect = re.match(r'^([A-Za-z0-9_]+)\["?(.*?)"?\]$', tok)
    if m_rect:
        return m_rect.group(1), m_rect.group(2), "rect"
    m_id = re.match(r"^([A-Za-z0-9_]+)$", tok)
    if m_id:
        return m_id.group(1), None, "rect"
    return tok, tok, "rect"


def _parse_flowchart(lines: list[str]) -> tuple[dict[str, _FlowNode], list[tuple[str, str, list[str]]], list[_FlowEdge]]:
    """Parse Mermaid flowchart TD syntax including subgraphs and chained edges."""
    nodes: dict[str, _FlowNode] = {}
    subgraphs: list[tuple[str, str, list[str]]] = []
    sg_members: dict[str, list[str]] = {}
    edges: list[_FlowEdge] = []
    current_sg: str | None = None

    def _register_node(tok: str) -> str:
        nid, lbl, shp = _parse_flow_node_token(tok)
        if nid not in nodes:
            nodes[nid] = _FlowNode(node_id=nid, label=lbl or nid, shape=shp, subgraph=current_sg)
        else:
            if lbl is not None:
                nodes[nid].label = lbl
                nodes[nid].shape = shp
            if current_sg is not None and nodes[nid].subgraph is None:
                nodes[nid].subgraph = current_sg
        if current_sg is not None and nid not in sg_members[current_sg]:
            sg_members[current_sg].append(nid)
        return nid

    edge_split_re = re.compile(
        r'\s+(--\s*"([^"]*)"\s*-->|-\.\s*"([^"]*)"\s*\.->|-->|---|-\.->)\s+'
    )

    for raw in lines[1:]:
        line = raw.strip()
        if not line or line.startswith("%%"):
            continue
        m_sg = re.match(r'^subgraph\s+([A-Za-z0-9_]+)\["?(.*?)"?\]$', line)
        if m_sg:
            current_sg = m_sg.group(1)
            sg_members[current_sg] = []
            subgraphs.append((current_sg, m_sg.group(2), sg_members[current_sg]))
            continue
        if line == "end":
            current_sg = None
            continue

        # Split chained edges on the same line (e.g. A --> B -- "Yes" --> C)
        parts = edge_split_re.split(line)
        if len(parts) == 1:
            _register_node(parts[0])
            continue

        # parts layout: [node0, op0, solid_lbl0, dash_lbl0, node1, op1, ...]
        idx = 0
        prev_id = _register_node(parts[0])
        idx = 1
        while idx + 3 < len(parts):
            op = parts[idx]
            solid_lbl = parts[idx + 1] or ""
            dash_lbl = parts[idx + 2] or ""
            next_tok = parts[idx + 3]
            next_id = _register_node(next_tok)
            if op == "---":
                style = "undirected"
                label = ""
            elif op.startswith("-."):
                style = "dashed"
                label = dash_lbl
            else:
                style = "solid"
                label = solid_lbl
            edges.append(_FlowEdge(src=prev_id, dst=next_id, label=label, style=style))
            prev_id = next_id
            idx += 4

    return nodes, subgraphs, edges


def _render_flowchart_svg(lines: list[str]) -> str:
    """Render Mermaid flowchart TD (both layered subgraph architecture and decision flows)."""
    nodes, subgraphs, edges = _parse_flowchart(lines)
    if not nodes:
        return ""

    if subgraphs:
        return _render_subgraph_architecture_svg(nodes, subgraphs, edges)
    return _render_layered_flowchart_svg(nodes, edges)


def _draw_flow_node_svg(
    out: list[str],
    node: _FlowNode,
    cx: float,
    cy: float,
    w: float,
    h: float,
    font_size: float = 10.0,
) -> None:
    """Draw a flowchart rectangle, diamond, or database cylinder node."""
    x = cx - w / 2.0
    y = cy - h / 2.0
    wrap_w = max(14, int((w - 18) / (font_size * 0.56)))
    text_lines = _wrap_svg_lines(node.label, wrap_w)

    if node.shape == "diamond":
        pts = f"{cx:.1f},{y:.1f} {x + w:.1f},{cy:.1f} {cx:.1f},{y + h:.1f} {x:.1f},{cy:.1f}"
        out.append(
            f'<polygon points="{pts}" fill="#EFF6FF" stroke="#2563EB" stroke-width="1.5"/>'
        )
        txt_fill = "#1E3A8A"
    elif node.shape == "cylinder":
        ry = 9.0
        out.append(
            f'<path d="M {x:.1f} {y + ry:.1f} L {x:.1f} {y + h - ry:.1f} '
            f'A {w / 2:.1f} {ry:.1f} 0 0 0 {x + w:.1f} {y + h - ry:.1f} '
            f'L {x + w:.1f} {y + ry:.1f} Z" fill="#ECFEFF" stroke="#0891B2" stroke-width="1.6"/>'
        )
        out.append(
            f'<ellipse cx="{cx:.1f}" cy="{y + ry:.1f}" rx="{w / 2:.1f}" ry="{ry:.1f}" '
            'fill="#CFFAFE" stroke="#0891B2" stroke-width="1.6"/>'
        )
        txt_fill = "#164E63"
    else:
        out.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}" rx="6" '
            'fill="#FFFFFF" stroke="#1E3A5F" stroke-width="1.4"/>'
        )
        txt_fill = "#0F172A"

    line_h = font_size * 1.32
    total_th = len(text_lines) * line_h
    start_y = cy - total_th / 2.0 + line_h * 0.78
    if node.shape == "cylinder":
        start_y += 4.5
    for idx, ln in enumerate(text_lines):
        weight = "700" if idx == 0 else "400"
        out.append(
            f'<text x="{cx:.1f}" y="{start_y + idx * line_h:.1f}" text-anchor="middle" '
            f'font-family="Segoe UI, Arial, sans-serif" font-size="{font_size:.1f}" '
            f'font-weight="{weight}" fill="{txt_fill}">{_svg_escape(ln)}</text>'
        )


def _render_subgraph_architecture_svg(
    nodes: dict[str, _FlowNode],
    subgraphs: list[tuple[str, str, list[str]]],
    edges: list[_FlowEdge],
) -> str:
    """Render stacked architectural subgraph bands with clean internal & cross-band arrows."""
    svg_w = 920.0
    band_x = 34.0
    band_w = svg_w - 68.0
    pad_x = 18.0
    gap_x = 16.0
    gap_y = 20.0
    band_gap = 26.0
    font_size = 9.5

    band_palettes = [
        ("#F8FAFC", "#CBD5E1", "#0F172A"),
        ("#EFF6FF", "#93C5FD", "#1E3A8A"),
        ("#F0FDF4", "#86EFAC", "#14532D"),
        ("#FFF7ED", "#FDBA74", "#7C2D12"),
    ]

    pos: dict[str, tuple[float, float, float, float]] = {}  # id -> (cx, cy, w, h)
    band_boxes: list[tuple[str, str, float, float, int]] = []

    cursor_y = 16.0
    for b_idx, (sg_id, sg_title, members) in enumerate(subgraphs):
        # Arrange up to 3 nodes per row inside each architectural band
        per_row = 3 if len(members) <= 3 else (3 if len(members) <= 6 else 4)
        if len(members) == 4:
            per_row = 2
        if len(members) == 5:
            rows = [members[:3], members[3:]]
        else:
            rows = [members[i : i + per_row] for i in range(0, len(members), per_row)]

        band_top = cursor_y
        inner_y = band_top + 34.0
        for row in rows:
            n_cols = len(row)
            col_w = (band_w - 2 * pad_x - (n_cols - 1) * gap_x) / max(n_cols, 1)
            # Compute tallest node in this row
            row_h = 54.0
            for nid in row:
                node = nodes[nid]
                wrap_w = max(16, int((col_w - 18) / (font_size * 0.56)))
                nlines = len(_wrap_svg_lines(node.label, wrap_w))
                est_h = max(54.0, 22.0 + nlines * (font_size * 1.32))
                if node.shape == "cylinder":
                    est_h += 14.0
                row_h = max(row_h, est_h)

            for c_idx, nid in enumerate(row):
                cx = band_x + pad_x + c_idx * (col_w + gap_x) + col_w / 2.0
                cy = inner_y + row_h / 2.0
                pos[nid] = (cx, cy, col_w, row_h)

            inner_y += row_h + gap_y

        band_h = (inner_y - gap_y + 16.0) - band_top
        band_boxes.append((sg_id, sg_title, band_top, band_h, b_idx))
        cursor_y = band_top + band_h + band_gap

    svg_h = int(cursor_y + 6)
    out: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {int(svg_w)} {svg_h}" '
        f'width="100%" class="mermaid-svg" role="img" aria-label="Architecture Diagram">',
        "<defs>",
        '  <marker id="flow-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">',
        '    <path d="M 0 1 L 10 5 L 0 9 z" fill="#1E3A5F"/>',
        "  </marker>",
        '  <marker id="flow-arrow-dash" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">',
        '    <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748B"/>',
        "  </marker>",
        "</defs>",
        f'<rect x="0" y="0" width="{int(svg_w)}" height="{svg_h}" rx="8" fill="#FFFFFF" stroke="#E2E8F0" stroke-width="1"/>',
    ]

    # Draw subgraph bands
    for _sg_id, sg_title, b_top, b_h, b_idx in band_boxes:
        bg, brd, tcol = band_palettes[b_idx % len(band_palettes)]
        out.append(
            f'<rect x="{band_x:.1f}" y="{b_top:.1f}" width="{band_w:.1f}" height="{b_h:.1f}" '
            f'rx="8" fill="{bg}" stroke="{brd}" stroke-width="1.3"/>'
        )
        out.append(
            f'<text x="{band_x + 14:.1f}" y="{b_top + 21:.1f}" font-family="Segoe UI, Arial, sans-serif" '
            f'font-size="11.5" font-weight="700" fill="{tcol}">{_svg_escape(sg_title)}</text>'
        )

    # Draw edges BEFORE nodes so arrow shafts never cross over node text; draw labels last
    edge_labels: list[tuple[float, float, str, str, str]] = []
    for edge in edges:
        if edge.src not in pos or edge.dst not in pos:
            continue
        sx, sy, sw, sh = pos[edge.src]
        dx, dy, dw, dh = pos[edge.dst]
        stroke = "#64748B" if edge.style == "dashed" else "#1E3A5F"
        dash = ' stroke-dasharray="5,3"' if edge.style == "dashed" else ""
        marker = "" if edge.style == "undirected" else (
            ' marker-end="url(#flow-arrow-dash)"' if edge.style == "dashed" else ' marker-end="url(#flow-arrow)"'
        )

        same_row = abs(sy - dy) < 25.0
        anchor = "middle"
        if same_row:
            if dx >= sx:
                x1, y1 = sx + sw / 2.0, sy
                x2, y2 = dx - dw / 2.0 - 2.0, dy
            else:
                x1, y1 = sx - sw / 2.0, sy
                x2, y2 = dx + dw / 2.0 + 2.0, dy
            path_d = f"M {x1:.1f} {y1:.1f} L {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + x2) / 2.0, (y1 + y2) / 2.0 - 7.0
        elif dy > sy:
            x1, y1 = sx, sy + sh / 2.0
            x2, y2 = dx, dy - dh / 2.0 - 2.0
            mid_y = (y1 + y2) / 2.0
            path_d = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {mid_y:.1f}, {x2:.1f} {mid_y:.1f}, {x2:.1f} {y2:.1f}"
            lx, ly = (x1 + x2) / 2.0, mid_y - 4.0
        else:
            # Upward feedback edge routed neatly along outer left/right gutter
            use_right = sx >= svg_w / 2.0
            gutter_x = svg_w - 14.0 if use_right else 14.0
            x1 = sx + (sw / 2.0 if use_right else -sw / 2.0)
            y1 = sy
            x2 = dx + (dw / 2.0 + 2.0 if use_right else -dw / 2.0 - 2.0)
            y2 = dy
            path_d = f"M {x1:.1f} {y1:.1f} L {gutter_x:.1f} {y1:.1f} L {gutter_x:.1f} {y2:.1f} L {x2:.1f} {y2:.1f}"
            lx = (svg_w - 22.0) if use_right else 22.0
            ly = (y1 + y2) / 2.0
            anchor = "end" if use_right else "start"

        out.append(
            f'<path d="{path_d}" fill="none" stroke="{stroke}" stroke-width="1.5"{dash}{marker}/>'
        )
        if edge.label:
            short_lbl = edge.label if len(edge.label) <= 44 else edge.label[:41] + "..."
            edge_labels.append((lx, ly, short_lbl, stroke, anchor))

    # Draw nodes cleanly on top of edge shafts
    for nid, (cx, cy, w, h) in pos.items():
        _draw_flow_node_svg(out, nodes[nid], cx, cy, w, h, font_size=font_size)

    # Overlay edge labels on top with crisp white halo
    for lx, ly, short_lbl, stroke, anchor in edge_labels:
        out.append(
            f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="{anchor}" '
            'font-family="Segoe UI, Arial, sans-serif" font-size="8.8" font-weight="600" '
            'stroke="#FFFFFF" stroke-width="3.6" paint-order="stroke" '
            f'fill="{stroke}">{_svg_escape(short_lbl)}</text>'
        )

    out.append("</svg>")
    return "\n".join(out)


def _render_layered_flowchart_svg(nodes: dict[str, _FlowNode], edges: list[_FlowEdge]) -> str:
    """Render a top-down decision flowchart using BFS layering + curved routing."""
    order = list(nodes.keys())
    in_deg: dict[str, int] = dict.fromkeys(order, 0)
    adj: dict[str, list[str]] = defaultdict(list)
    for e in edges:
        adj[e.src].append(e.dst)
        in_deg[e.dst] = in_deg.get(e.dst, 0) + 1

    roots = [nid for nid in order if in_deg.get(nid, 0) == 0] or [order[0]]
    rank: dict[str, int] = {}
    q: deque[str] = deque()
    for r in roots:
        rank[r] = 0
        q.append(r)

    while q:
        curr = q.popleft()
        for nxt in adj[curr]:
            if nxt not in rank:
                rank[nxt] = rank[curr] + 1
                q.append(nxt)
    for nid in order:
        if nid not in rank:
            rank[nid] = max(rank.values(), default=0) + 1

    layers: dict[int, list[str]] = defaultdict(list)
    for nid in order:
        layers[rank[nid]].append(nid)

    svg_w = 880.0
    pad_x = 34.0
    gap_x = 20.0
    gap_y = 32.0
    font_size = 9.8

    pos: dict[str, tuple[float, float, float, float]] = {}
    cursor_y = 24.0
    for r_idx in sorted(layers):
        row = layers[r_idx]
        n_cols = len(row)
        max_w = min(280.0, (svg_w - 2 * pad_x - (n_cols - 1) * gap_x) / max(n_cols, 1))
        row_h = 46.0
        for nid in row:
            node = nodes[nid]
            wrap_w = max(16, int((max_w - 22) / (font_size * 0.56)))
            nlines = len(_wrap_svg_lines(node.label, wrap_w))
            est_h = max(46.0, 20.0 + nlines * (font_size * 1.32))
            if node.shape == "diamond":
                est_h += 14.0
            row_h = max(row_h, est_h)

        total_row_w = n_cols * max_w + (n_cols - 1) * gap_x
        start_x = (svg_w - total_row_w) / 2.0
        for c_idx, nid in enumerate(row):
            cx = start_x + c_idx * (max_w + gap_x) + max_w / 2.0
            cy = cursor_y + row_h / 2.0
            pos[nid] = (cx, cy, max_w, row_h)

        cursor_y += row_h + gap_y

    svg_h = int(cursor_y + 10)
    out: list[str] = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {int(svg_w)} {svg_h}" '
        f'width="100%" class="mermaid-svg" role="img" aria-label="Workflow Flowchart">',
        "<defs>",
        '  <marker id="fc-arrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">',
        '    <path d="M 0 1 L 10 5 L 0 9 z" fill="#1E3A5F"/>',
        "  </marker>",
        '  <marker id="fc-arrow-back" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto">',
        '    <path d="M 0 1 L 10 5 L 0 9 z" fill="#64748B"/>',
        "  </marker>",
        "</defs>",
        f'<rect x="0" y="0" width="{int(svg_w)}" height="{svg_h}" rx="8" fill="#FFFFFF" stroke="#E2E8F0" stroke-width="1"/>',
    ]

    # Draw edges first (behind nodes for clean overlaps), then nodes, then edge labels
    label_overlays: list[tuple[float, float, str, str]] = []
    back_edge_idx = 0
    for edge in edges:
        if edge.src not in pos or edge.dst not in pos:
            continue
        sx, sy, sw, sh = pos[edge.src]
        dx, dy, dw, dh = pos[edge.dst]
        if dy > sy + 5.0:
            x1, y1 = sx, sy + sh / 2.0
            x2, y2 = dx, dy - dh / 2.0 - 2.0
            mid_y = y1 + (y2 - y1) * 0.5
            path_d = f"M {x1:.1f} {y1:.1f} C {x1:.1f} {mid_y:.1f}, {x2:.1f} {mid_y:.1f}, {x2:.1f} {y2:.1f}"
            out.append(
                f'<path d="{path_d}" fill="none" stroke="#1E3A5F" stroke-width="1.45" marker-end="url(#fc-arrow)"/>'
            )
            if edge.label:
                label_overlays.append(((x1 + x2) / 2.0, mid_y - 3.0, edge.label, "#1E3A5F"))
        elif abs(dy - sy) <= 5.0:
            dir_s = 1.0 if dx > sx else -1.0
            x1 = sx + dir_s * sw / 2.0
            x2 = dx - dir_s * (dw / 2.0 + 2.0)
            out.append(
                f'<line x1="{x1:.1f}" y1="{sy:.1f}" x2="{x2:.1f}" y2="{dy:.1f}" '
                'stroke="#1E3A5F" stroke-width="1.45" marker-end="url(#fc-arrow)"/>'
            )
            if edge.label:
                label_overlays.append(((x1 + x2) / 2.0, sy - 6.0, edge.label, "#1E3A5F"))
        else:
            # Return loop to menu routed cleanly along outer left/right margin
            use_left = (back_edge_idx % 2 == 0)
            gutter_x = (14.0 + (back_edge_idx // 2) * 8.0) if use_left else (svg_w - 14.0 - (back_edge_idx // 2) * 8.0)
            back_edge_idx += 1
            x1 = sx + (-sw / 2.0 if use_left else sw / 2.0)
            x2 = dx + (-dw / 2.0 - 2.0 if use_left else dw / 2.0 + 2.0)
            path_d = f"M {x1:.1f} {sy:.1f} L {gutter_x:.1f} {sy:.1f} L {gutter_x:.1f} {dy:.1f} L {x2:.1f} {dy:.1f}"
            out.append(
                f'<path d="{path_d}" fill="none" stroke="#64748B" stroke-width="1.2" '
                'stroke-dasharray="4,3" marker-end="url(#fc-arrow-back)"/>'
            )
            if edge.label:
                label_overlays.append((gutter_x, (sy + dy) / 2.0, edge.label, "#64748B"))

    for nid, (cx, cy, w, h) in pos.items():
        _draw_flow_node_svg(out, nodes[nid], cx, cy, w, h, font_size=font_size)

    for lx, ly, lbl, col in label_overlays:
        out.append(
            f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="middle" '
            'font-family="Segoe UI, Arial, sans-serif" font-size="9" font-weight="600" '
            'stroke="#FFFFFF" stroke-width="3.5" paint-order="stroke" '
            f'fill="{col}">{_svg_escape(lbl)}</text>'
        )

    out.append("</svg>")
    return "\n".join(out)


def render_mermaid_block(mermaid_source: str) -> str:
    """Render a Mermaid diagram block into a responsive SVG figure card."""
    lines = [ln for ln in mermaid_source.splitlines() if ln.strip()]
    if not lines:
        return ""
    header = lines[0].strip()
    svg = ""
    if header.startswith("sequenceDiagram"):
        svg = _render_sequence_svg(lines)
    elif header.startswith(("flowchart", "graph")):
        svg = _render_flowchart_svg(lines)

    if svg:
        return f'<figure class="diagram-card">{svg}</figure>'
    return f'<pre class="code-block"><code>{html.escape(mermaid_source)}</code></pre>'


# ---------------------------------------------------------------------------
# Lightweight Markdown -> Semantic HTML Converter (Pure Stdlib)
# ---------------------------------------------------------------------------


def _render_inline_markdown(text: str, repo_url: str) -> str:
    """Convert inline Markdown (code, math, links, bold, italic) to safe HTML."""
    slots: list[str] = []

    def _stash(snippet: str) -> str:
        idx = len(slots)
        slots.append(snippet)
        return f"\x02INL{idx}\x02"

    # 1. Inline code spans first so `$`, `*`, `_`, `<` inside code stay literal
    work = re.sub(
        r"`([^`]+)`",
        lambda m: _stash(f"<code>{html.escape(m.group(1))}</code>"),
        text,
    )

    # 2. Currency-safe inline LaTeX math
    work = replace_inline_math(work, _stash)

    # 3. Markdown links [label](href)
    def _format_inline_emphasis(fragment: str) -> str:
        escaped = html.escape(fragment)
        escaped = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", escaped)
        escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
        escaped = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", escaped)
        return escaped

    def _link_repl(m: re.Match[str]) -> str:
        raw_label = m.group(1)
        raw_href = m.group(2)
        new_label, new_href = rewrite_relative_link(raw_label, raw_href, repo_url)
        rendered_label = _format_inline_emphasis(new_label)
        if new_href is None:
            return _stash(f"<code>{rendered_label}</code>")
        if new_href.startswith("#"):
            return _stash(f'<a href="{html.escape(new_href, quote=True)}" class="toc-link">{rendered_label}</a>')
        return _stash(f'<a href="{html.escape(new_href, quote=True)}">{rendered_label}</a>')

    work = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", _link_repl, work)

    # 4. Escape raw HTML and apply bold/italic emphasis in remaining prose
    work = _format_inline_emphasis(work)

    # 6. Restore stashed inline HTML
    for _ in range(3):
        if "\x02INL" not in work:
            break
        work = re.sub(r"\x02INL(\d+)\x02", lambda m: slots[int(m.group(1))], work)

    return work


def _split_table_row(row: str) -> list[str]:
    """Split a GFM pipe table row respecting escaped `\\|` pipes."""
    stripped = row.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    cells: list[str] = []
    buf: list[str] = []
    i = 0
    while i < len(stripped):
        if stripped[i] == "\\" and i + 1 < len(stripped) and stripped[i + 1] == "|":
            buf.append("|")
            i += 2
        elif stripped[i] == "|":
            cells.append("".join(buf).strip())
            buf = []
            i += 1
        else:
            buf.append(stripped[i])
            i += 1
    cells.append("".join(buf).strip())
    return cells


def _parse_table_alignments(sep_row: str) -> list[str]:
    aligns: list[str] = []
    for cell in _split_table_row(sep_row):
        c = cell.strip()
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _highlight_code_html(code: str, lang: str) -> str:
    """Highlight code with Pygments if installed, otherwise clean stdlib HTML escaping."""
    clean_lang = lang.strip().lower()
    if clean_lang and clean_lang not in ("text", "txt", "plain"):
        try:
            import importlib

            pygments = importlib.import_module("pygments")
            formatters = importlib.import_module("pygments.formatters")
            lexers = importlib.import_module("pygments.lexers")

            lexer = lexers.get_lexer_by_name(clean_lang)
            formatter = formatters.HtmlFormatter(nowrap=True, noclasses=True, style="default")
            return str(pygments.highlight(code, lexer, formatter)).rstrip("\n")
        except Exception:  # noqa: BLE001 - optional Pygments fallback to plain escaped code
            pass
    return html.escape(code)


def _render_blockquote(bq_lines: list[str], repo_url: str) -> str:
    """Render a blockquote callout while preserving nested bullet items."""
    bq_blocks: list[str] = []
    cur_p: list[str] = []
    cur_ul: list[str] = []

    def _flush_p() -> None:
        if cur_p:
            bq_blocks.append(f"<p>{_render_inline_markdown(' '.join(cur_p), repo_url)}</p>")
            cur_p.clear()

    def _flush_ul() -> None:
        if cur_ul:
            lis = "".join(f"<li>{_render_inline_markdown(item, repo_url)}</li>" for item in cur_ul)
            bq_blocks.append(f"<ul>{lis}</ul>")
            cur_ul.clear()

    for bl in bq_lines:
        m_bul = re.match(r"^\s*[-*]\s+(.+)$", bl)
        if not bl.strip():
            _flush_p()
            _flush_ul()
        elif m_bul:
            _flush_p()
            cur_ul.append(m_bul.group(1).strip())
        else:
            _flush_ul()
            if bl.endswith("  "):
                cur_p.append(bl.strip())
                _flush_p()
            else:
                cur_p.append(bl.strip())
    _flush_p()
    _flush_ul()
    return f'<blockquote class="callout">{"".join(bq_blocks)}</blockquote>'


@dataclass
class _MarkdownRenderResult:
    title: str
    subtitle_meta: str
    body_html: str
    toc_entries: list[tuple[int, str, str]] = field(default_factory=list)


def markdown_to_html(md_text: str, repo_url: str = CANONICAL_REPO_URL) -> _MarkdownRenderResult:
    """Parse USER_MANUAL.md into semantic print-ready HTML with TOC & SVG diagrams."""
    lines = md_text.splitlines()
    n = len(lines)
    i = 0
    out: list[str] = []
    toc_entries: list[tuple[int, str, str]] = []
    seen_slugs: dict[str, int] = {}
    doc_title = "rollback_control User Manual"
    subtitle_meta = ""
    found_first_h1 = False

    def _unique_slug(raw_heading: str) -> str:
        base = github_heading_slug(raw_heading)
        count = seen_slugs.get(base, 0)
        seen_slugs[base] = count + 1
        return base if count == 0 else f"{base}-{count}"

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Blank line
        if not stripped:
            i += 1
            continue

        # Horizontal rule
        if re.fullmatch(r"[-*_]{3,}", stripped):
            out.append("<hr/>")
            i += 1
            continue

        # Fenced code block (``` or ~~~)
        m_fence = re.match(r"^(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)\s*$", stripped)
        if m_fence:
            fence_char = m_fence.group(1)[0]
            fence_len = len(m_fence.group(1))
            lang = m_fence.group(2).strip()
            code_lines: list[str] = []
            i += 1
            while i < n:
                if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", lines[i]):
                    i += 1
                    break
                code_lines.append(lines[i])
                i += 1
            code_src = "\n".join(code_lines)
            if lang.lower() == "mermaid":
                out.append(render_mermaid_block(code_src))
            else:
                badge = f'<div class="code-lang">{html.escape(lang.upper())}</div>' if lang else ""
                highlighted = _highlight_code_html(code_src, lang)
                cls = "code-wrap code-wrap-short" if len(code_lines) <= 18 else "code-wrap"
                out.append(f'<div class="{cls}">{badge}<pre class="code-block"><code>{highlighted}</code></pre></div>')
            continue

        # Display math block ($$...$$)
        if stripped.startswith("$$"):
            if stripped.endswith("$$") and len(stripped) > 4:
                math_src = stripped[2:-2].strip()
                i += 1
            else:
                math_lines: list[str] = [stripped[2:]]
                i += 1
                while i < n:
                    if lines[i].strip().endswith("$$"):
                        math_lines.append(lines[i].strip()[:-2])
                        i += 1
                        break
                    math_lines.append(lines[i])
                    i += 1
                math_src = "\n".join(math_lines).strip()
            out.append(render_display_math(math_src))
            continue

        # Headings (# .. ######)
        m_head = re.match(r"^(#{1,6})\s+(.+?)\s*#*$", stripped)
        if m_head:
            level = len(m_head.group(1))
            raw_heading = m_head.group(2).strip()
            slug = _unique_slug(raw_heading)
            if level == 1 and not found_first_h1:
                found_first_h1 = True
                doc_title = re.sub(r"`([^`]*)`", r"\1", raw_heading)
                # Capture immediate metadata line if present (`**Version:** ...`)
                if i + 2 < n and not lines[i + 1].strip() and lines[i + 2].strip().startswith("**Version:**"):
                    subtitle_meta = lines[i + 2].strip()
                    i += 3
                    continue
                i += 1
                continue
            if level <= 3:
                toc_entries.append((level, slug, raw_heading))
            sec_cls = " major-section" if level == 2 and re.match(r"^\d+\.\s", raw_heading) else ""
            out.append(
                f'<h{level} id="{html.escape(slug, quote=True)}" class="heading-h{level}{sec_cls}">'
                f"{_render_inline_markdown(raw_heading, repo_url)}</h{level}>"
            )
            i += 1
            continue

        # Blockquote callouts (`> ...`), preserving nested bullet lists cleanly
        if stripped.startswith(">"):
            bq_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                bq_lines.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append(_render_blockquote(bq_lines, repo_url))
            continue

        # GFM Pipe Table
        if "|" in line and i + 1 < n and re.match(r"^\s*\|?[\s:-]+\|[\s|:-]*$", lines[i + 1]):
            headers = _split_table_row(line)
            aligns = _parse_table_alignments(lines[i + 1])
            i += 2
            body_rows: list[list[str]] = []
            while i < n and lines[i].strip() and "|" in lines[i]:
                body_rows.append(_split_table_row(lines[i]))
                i += 1
            ncols = len(headers)
            tbl_cls = "doc-table wide-table" if ncols >= 5 else "doc-table"
            th_html = "".join(
                f'<th style="text-align:{aligns[c] if c < len(aligns) else "left"}">'
                f"{_render_inline_markdown(h_cell, repo_url)}</th>"
                for c, h_cell in enumerate(headers)
            )
            tr_list: list[str] = []
            for r_cells in body_rows:
                padded = r_cells + [""] * max(0, ncols - len(r_cells))
                tds = "".join(
                    f'<td style="text-align:{aligns[c] if c < len(aligns) else "left"}">'
                    f"{_render_inline_markdown(padded[c], repo_url)}</td>"
                    for c in range(ncols)
                )
                tr_list.append(f"<tr>{tds}</tr>")
            out.append(
                f'<div class="table-wrap"><table class="{tbl_cls}">'
                f"<thead><tr>{th_html}</tr></thead>"
                f"<tbody>{''.join(tr_list)}</tbody>"
                "</table></div>"
            )
            continue

        # Lists (ordered `1.` or unordered `- ` / `* `), supporting nested sub-items & fenced blocks
        m_list = re.match(r"^(\s*)([-*]|\d+\.)\s+(.+)$", line)
        if m_list:
            list_html, i = _parse_list(lines, i, repo_url)
            out.append(list_html)
            continue

        # Paragraph (collect consecutive non-special lines)
        para_lines: list[str] = []
        while i < n:
            cur = lines[i]
            cur_s = cur.strip()
            if (
                not cur_s
                or cur_s.startswith(("#", ">", "```", "~~~", "$$"))
                or re.fullmatch(r"[-*_]{3,}", cur_s)
                or re.match(r"^\s*([-*]|\d+\.)\s+", cur)
                or ("|" in cur and i + 1 < n and re.match(r"^\s*\|?[\s:-]+\|[\s|:-]*$", lines[i + 1]))
            ):
                break
            para_lines.append(cur_s)
            i += 1
        out.append(f"<p>{_render_inline_markdown(' '.join(para_lines), repo_url)}</p>")

    return _MarkdownRenderResult(
        title=doc_title,
        subtitle_meta=subtitle_meta,
        body_html="\n".join(out),
        toc_entries=toc_entries,
    )


def _parse_list(lines: list[str], start: int, repo_url: str) -> tuple[str, int]:
    """Parse an ordered or unordered Markdown list including nested sublists & indented code."""
    n = len(lines)
    m_first = re.match(r"^(\s*)([-*]|\d+\.)\s+(.+)$", lines[start])
    assert m_first is not None
    base_indent = len(m_first.group(1))
    is_ordered = m_first.group(2).endswith(".")
    tag = "ol" if is_ordered else "ul"
    items: list[str] = []
    i = start

    while i < n:
        line = lines[i]
        if not line.strip():
            # Look ahead: stop list if next non-empty line isn't part of this list
            j = i + 1
            while j < n and not lines[j].strip():
                j += 1
            if j >= n:
                i = j
                break
            nxt_indent = len(lines[j]) - len(lines[j].lstrip(" "))
            m_nxt_item = re.match(r"^(\s*)([-*]|\d+\.)\s+", lines[j])
            if m_nxt_item and len(m_nxt_item.group(1)) == base_indent:
                nxt_ordered = m_nxt_item.group(2).endswith(".")
                if nxt_ordered == is_ordered:
                    i = j
                    continue
            if nxt_indent > base_indent:
                i = j
                continue
            break

        m_item = re.match(r"^(\s*)([-*]|\d+\.)\s+(.+)$", line)
        if not m_item:
            break
        indent = len(m_item.group(1))
        item_ordered = m_item.group(2).endswith(".")
        if indent < base_indent or (indent == base_indent and item_ordered != is_ordered):
            break
        if indent > base_indent:
            # Nested list attached to previous item
            sub_html, i = _parse_list(lines, i, repo_url)
            if items:
                items[-1] += sub_html
            continue

        item_parts: list[str] = [_render_inline_markdown(m_item.group(3).strip(), repo_url)]
        i += 1

        # Collect continuation lines, nested lists, or indented fenced code blocks under this item
        while i < n:
            nxt = lines[i]
            if not nxt.strip():
                # Peek past blank lines for indented continuations (e.g. code blocks)
                j = i + 1
                while j < n and not lines[j].strip():
                    j += 1
                if j < n and (len(lines[j]) - len(lines[j].lstrip(" "))) > base_indent:
                    i = j
                    continue
                break
            nxt_indent = len(nxt) - len(nxt.lstrip(" "))
            if nxt_indent <= base_indent:
                break
            nxt_s = nxt.strip()
            # Indented fenced code block inside list item
            m_fence = re.match(r"^(`{3,}|~{3,})\s*([A-Za-z0-9_+-]*)\s*$", nxt_s)
            if m_fence:
                fchar = m_fence.group(1)[0]
                flen = len(m_fence.group(1))
                lang = m_fence.group(2).strip()
                c_lines: list[str] = []
                i += 1
                while i < n:
                    if re.match(rf"^\s*{re.escape(fchar)}{{{flen},}}\s*$", lines[i]):
                        i += 1
                        break
                    # Strip common list indentation
                    raw_c = lines[i]
                    c_lines.append(raw_c[min(nxt_indent, len(raw_c) - len(raw_c.lstrip(" "))):])
                    i += 1
                c_src = "\n".join(c_lines)
                badge = f'<div class="code-lang">{html.escape(lang.upper())}</div>' if lang else ""
                hl = _highlight_code_html(c_src, lang)
                item_parts.append(
                    f'<div class="code-wrap code-wrap-short">{badge}<pre class="code-block"><code>{hl}</code></pre></div>'
                )
                continue
            # Nested sublist
            if re.match(r"^\s*([-*]|\d+\.)\s+", nxt):
                sub_html, i = _parse_list(lines, i, repo_url)
                item_parts.append(sub_html)
                continue
            # Plain indented continuation line
            item_parts.append("<br/>" + _render_inline_markdown(nxt_s, repo_url))
            i += 1

        items.append("".join(item_parts))

    li_html = "".join(f"<li>{it}</li>" for it in items)
    return f"<{tag}>{li_html}</{tag}>", i


# ---------------------------------------------------------------------------
# Publication-Grade HTML Document & Print CSS Assembly
# ---------------------------------------------------------------------------


def build_styled_html(
    md_text: str,
    *,
    release_label: str = "",
    page_size: str = "Letter",
    repo_root: Path = REPO_ROOT,
) -> str:
    """Build a complete self-contained print-styled HTML document from Markdown."""
    meta = load_package_metadata(repo_root)
    parsed = markdown_to_html(md_text, repo_url=meta["repo_url"])
    pkg_version = meta["version"]
    version_badge = f"{release_label} (core v{pkg_version})" if release_label else f"v{pkg_version}"
    header_right = f"Version {release_label or pkg_version}"

    css_page_size = "A4" if page_size.lower() == "a4" else "letter"

    # Build concise chapter index for the cover page (top-level numbered H2 headings)
    chapters = [
        (slug, re.sub(r"`([^`]*)`", r"\1", title))
        for lvl, slug, title in parsed.toc_entries
        if lvl == 2 and re.match(r"^\d+\.\s", title)
    ]
    chapter_items = "".join(
        f'<li><a href="#{html.escape(slug, quote=True)}">{html.escape(title)}</a></li>'
        for slug, title in chapters
    )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8"/>
<title>{html.escape(parsed.title)} — {html.escape(version_badge)}</title>
<style>
  @page {{
    size: {css_page_size};
    margin: 0.78in 0.68in 0.76in 0.68in;
    @top-left {{
      content: "rollback_control — Official User Manual";
      font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
      font-size: 8.2pt;
      font-weight: 600;
      color: #64748B;
      border-bottom: 0.75pt solid #E2E8F0;
      padding-bottom: 6pt;
      margin-bottom: 10pt;
      white-space: nowrap;
    }}
    @top-right {{
      content: "{html.escape(header_right, quote=True)}";
      font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
      font-size: 8.2pt;
      color: #64748B;
      border-bottom: 0.75pt solid #E2E8F0;
      padding-bottom: 6pt;
      margin-bottom: 10pt;
      white-space: nowrap;
    }}
    @bottom-left {{
      content: "MIT License — See LICENSE.txt & NOTICE.txt";
      font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
      font-size: 8pt;
      color: #64748B;
      border-top: 0.75pt solid #E2E8F0;
      padding-top: 6pt;
    }}
    @bottom-right {{
      content: "Page " counter(page) " of " counter(pages);
      font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
      font-size: 8.2pt;
      font-weight: 600;
      color: #475569;
      border-top: 0.75pt solid #E2E8F0;
      padding-top: 6pt;
    }}
  }}

  @page :first {{
    margin: 0.55in 0.68in 0.60in 0.68in;
    @top-left {{ content: none; border: none; }}
    @top-right {{ content: none; border: none; }}
    @bottom-left {{ content: none; border: none; }}
    @bottom-right {{ content: none; border: none; }}
  }}

  * {{
    box-sizing: border-box;
    -webkit-print-color-adjust: exact !important;
    print-color-adjust: exact !important;
  }}

  html, body {{
    margin: 0;
    padding: 0;
    font-family: "Segoe UI", -apple-system, BlinkMacSystemFont, "Helvetica Neue", Arial, sans-serif;
    font-size: 9.6pt;
    line-height: 1.54;
    color: #0F172A;
    background: #FFFFFF;
  }}

  /* ---------------- Cover Page ---------------- */
  .cover-page {{
    page-break-after: always;
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    min-height: 9.6in;
  }}

  .cover-hero {{
    background: linear-gradient(135deg, #0F172A 0%, #1E3A5F 62%, #1D4ED8 100%);
    color: #FFFFFF;
    border-radius: 10pt;
    padding: 34pt 32pt 30pt 32pt;
    position: relative;
  }}

  .cover-eyebrow {{
    display: inline-block;
    background: rgba(255, 255, 255, 0.14);
    border: 0.75pt solid rgba(255, 255, 255, 0.28);
    color: #E0F2FE;
    font-size: 8.2pt;
    font-weight: 700;
    letter-spacing: 1.1pt;
    text-transform: uppercase;
    padding: 3.5pt 10pt;
    border-radius: 99pt;
    margin-bottom: 14pt;
  }}

  .cover-title {{
    margin: 0 0 8pt 0;
    font-size: 27pt;
    font-weight: 800;
    letter-spacing: -0.4pt;
    line-height: 1.15;
    color: #FFFFFF;
  }}

  .cover-title code {{
    font-family: "Cascadia Code", "SFMono-Regular", Consolas, Menlo, monospace;
    background: none;
    color: #FFFFFF;
    padding: 0;
    font-size: inherit;
    border: none;
  }}

  .cover-subtitle {{
    margin: 0;
    font-size: 11.8pt;
    line-height: 1.45;
    color: #CBD5E1;
    max-width: 92%;
  }}

  .cover-meta-grid {{
    display: grid;
    grid-template-columns: repeat(2, 1fr);
    gap: 10pt;
    margin-top: 22pt;
  }}

  .cover-meta-card {{
    background: #F8FAFC;
    border: 0.8pt solid #E2E8F0;
    border-left: 3pt solid #2563EB;
    border-radius: 6pt;
    padding: 10pt 12pt;
  }}

  .cover-meta-label {{
    font-size: 7.6pt;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.7pt;
    color: #64748B;
    margin-bottom: 3pt;
  }}

  .cover-meta-value {{
    font-size: 9.6pt;
    font-weight: 600;
    color: #0F172A;
  }}

  .cover-chapters {{
    margin-top: 18pt;
    background: #FFFFFF;
    border: 0.8pt solid #E2E8F0;
    border-radius: 8pt;
    padding: 14pt 18pt;
  }}

  .cover-chapters-title {{
    font-size: 9pt;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.8pt;
    color: #1E3A5F;
    margin: 0 0 8pt 0;
    padding-bottom: 5pt;
    border-bottom: 1pt solid #E2E8F0;
  }}

  .cover-chapters ul {{
    margin: 0;
    padding-left: 14pt;
    columns: 2;
    column-gap: 20pt;
    list-style: none;
  }}

  .cover-chapters li {{
    margin: 0 0 4.5pt 0;
    padding-left: 0;
    font-size: 8.6pt;
    line-height: 1.35;
    break-inside: avoid;
  }}

  .cover-chapters a {{
    color: #1E3A5F;
    text-decoration: none;
  }}

  .cover-footer {{
    margin-top: 18pt;
    padding-top: 10pt;
    border-top: 1pt solid #CBD5E1;
    display: flex;
    justify-content: space-between;
    font-size: 8.2pt;
    color: #64748B;
  }}

  /* ---------------- Headings & Body ---------------- */
  .doc-body {{
    color: #0F172A;
  }}

  h2, h3, h4, h5, h6 {{
    color: #0F172A;
    font-weight: 700;
    break-after: avoid;
    page-break-after: avoid;
  }}

  h2 {{
    font-size: 14.2pt;
    color: #0F172A;
    margin: 20pt 0 8pt 0;
    padding-bottom: 4pt;
    border-bottom: 1.5pt solid #2563EB;
  }}

  h2.major-section {{
    margin-top: 22pt;
  }}

  h3 {{
    font-size: 11.4pt;
    color: #1E3A5F;
    margin: 14pt 0 6pt 0;
  }}

  h4 {{
    font-size: 10.1pt;
    color: #1E293B;
    margin: 11pt 0 5pt 0;
  }}

  p {{
    margin: 0 0 7pt 0;
    orphans: 3;
    widows: 3;
  }}

  p:has(> strong:only-child) {{
    break-after: avoid;
    page-break-after: avoid;
  }}

  hr {{
    border: none;
    border-top: 0.8pt solid #E2E8F0;
    margin: 13pt 0;
  }}

  a {{
    color: #1D4ED8;
    text-decoration: none;
  }}

  a.toc-link {{
    color: #1E3A5F;
  }}

  ul, ol {{
    margin: 4pt 0 8pt 0;
    padding-left: 18pt;
  }}

  li {{
    margin-bottom: 3.5pt;
  }}

  li > ul, li > ol {{
    margin-top: 3pt;
    margin-bottom: 4pt;
  }}

  /* ---------------- Inline Code & Code Blocks ---------------- */
  code {{
    font-family: "Cascadia Code", "SFMono-Regular", Consolas, Menlo, monospace;
    font-size: 8.5pt;
    background: #F1F5F9;
    color: #0F172A;
    padding: 0.8pt 3.5pt;
    border-radius: 3pt;
    border: 0.4pt solid #E2E8F0;
    word-break: break-word;
  }}

  .code-wrap {{
    position: relative;
    margin: 7pt 0 10pt 0;
    border: 0.75pt solid #CBD5E1;
    border-radius: 6pt;
    background: #F8FAFC;
    overflow: hidden;
  }}

  .code-wrap-short {{
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  .code-lang {{
    position: absolute;
    top: 4pt;
    right: 7pt;
    font-family: "Segoe UI", Arial, sans-serif;
    font-size: 6.8pt;
    font-weight: 700;
    letter-spacing: 0.5pt;
    color: #475569;
    background: #E2E8F0;
    padding: 1pt 5pt;
    border-radius: 3pt;
  }}

  pre.code-block {{
    margin: 0;
    padding: 9pt 11pt;
    font-family: "Cascadia Code", "SFMono-Regular", Consolas, Menlo, monospace;
    font-size: 7.9pt;
    line-height: 1.42;
    color: #0F172A;
    white-space: pre-wrap;
    word-break: break-word;
    overflow-wrap: anywhere;
  }}

  pre.code-block code {{
    background: none;
    border: none;
    padding: 0;
    font-size: inherit;
    color: inherit;
  }}

  /* ---------------- Blockquote Callouts ---------------- */
  blockquote.callout {{
    margin: 8pt 0 10pt 0;
    padding: 9pt 12pt;
    background: #F8FAFC;
    border: 0.6pt solid #CBD5E1;
    border-left: 3.5pt solid #2563EB;
    border-radius: 0 6pt 6pt 0;
    color: #1E293B;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  blockquote.callout p:last-child,
  blockquote.callout ul:last-child {{
    margin-bottom: 0;
  }}

  blockquote.callout ul {{
    margin: 4pt 0 2pt 0;
    padding-left: 16pt;
  }}

  /* ---------------- Tables ---------------- */
  .table-wrap {{
    margin: 7pt 0 11pt 0;
  }}

  table.doc-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 8.4pt;
    line-height: 1.4;
    table-layout: auto;
  }}

  table.doc-table.wide-table {{
    font-size: 7.7pt;
    line-height: 1.34;
  }}

  table.doc-table thead {{
    display: table-header-group;
  }}

  table.doc-table tr {{
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  table.doc-table th {{
    background: #F1F5F9;
    color: #0F172A;
    font-weight: 700;
    padding: 5.5pt 6.5pt;
    border-top: 1pt solid #94A3B8;
    border-bottom: 1.5pt solid #2563EB;
    border-left: 0.5pt solid #E2E8F0;
    border-right: 0.5pt solid #E2E8F0;
    vertical-align: bottom;
  }}

  table.doc-table td {{
    padding: 5pt 6.5pt;
    border: 0.5pt solid #E2E8F0;
    vertical-align: top;
    overflow-wrap: break-word;
    word-break: normal;
  }}

  table.doc-table th:first-child,
  table.doc-table td:first-child {{
    min-width: 28pt;
  }}

  table.doc-table.wide-table td {{
    overflow-wrap: anywhere;
  }}

  table.doc-table tbody tr:nth-child(even) {{
    background: #FAFCFF;
  }}

  table.doc-table code {{
    font-size: 7.6pt;
    padding: 0.4pt 2.5pt;
  }}

  table.doc-table.wide-table code {{
    font-size: 7.1pt;
  }}

  /* ---------------- Math & Diagrams ---------------- */
  .math-display {{
    margin: 9pt 0 11pt 0;
    padding: 10pt 14pt;
    background: #F8FAFC;
    border: 0.75pt solid #CBD5E1;
    border-radius: 6pt;
    text-align: center;
    font-family: "Cambria Math", "STIX Two Math", Georgia, "Times New Roman", serif;
    font-size: 11.2pt;
    color: #0F172A;
    break-inside: avoid;
  }}

  .math-inline {{
    font-family: "Cambria Math", "STIX Two Math", Georgia, "Times New Roman", serif;
    font-style: italic;
    font-size: 10pt;
    color: #0F172A;
  }}

  .math-op {{
    font-family: "Segoe UI", Arial, sans-serif;
    font-style: normal;
    font-weight: 600;
    color: #1E3A5F;
    padding: 0 1pt;
  }}

  .math-bf {{
    font-style: normal;
    font-weight: 700;
  }}

  .math-text {{
    font-style: normal;
    font-family: "Segoe UI", Arial, sans-serif;
    font-size: 88%;
  }}

  .math-frac {{
    display: inline-flex;
    flex-direction: column;
    align-items: center;
    vertical-align: middle;
    margin: 0 3pt;
    line-height: 1.15;
  }}

  .math-num {{
    padding: 0 4pt 1.5pt 4pt;
    border-bottom: 0.9pt solid #0F172A;
  }}

  .math-den {{
    padding: 1.5pt 4pt 0 4pt;
  }}

  figure.diagram-card {{
    margin: 9pt 0 12pt 0;
    padding: 4pt;
    background: #FFFFFF;
    break-inside: avoid;
    page-break-inside: avoid;
  }}

  svg.mermaid-svg {{
    display: block;
    width: 100%;
    height: auto;
    max-height: 8.6in;
  }}
</style>
</head>
<body>
  <section class="cover-page">
    <div>
      <div class="cover-hero">
        <div class="cover-eyebrow">Official Standalone User Manual</div>
        <h1 class="cover-title"><code>rollback_control</code></h1>
        <p class="cover-subtitle">{html.escape(meta["description"])}</p>
      </div>

      <div class="cover-meta-grid">
        <div class="cover-meta-card">
          <div class="cover-meta-label">Release / Core Version</div>
          <div class="cover-meta-value">{html.escape(version_badge)}</div>
        </div>
        <div class="cover-meta-card">
          <div class="cover-meta-label">Supported Platforms</div>
          <div class="cover-meta-value">Windows 10/11 (x64) &amp; Apple macOS (Silicon &amp; Intel)</div>
        </div>
        <div class="cover-meta-card">
          <div class="cover-meta-label">Distribution Format</div>
          <div class="cover-meta-value">Self-Contained Standalone Executable (Zero Python Setup)</div>
        </div>
        <div class="cover-meta-card">
          <div class="cover-meta-label">License &amp; Attribution</div>
          <div class="cover-meta-value">MIT License (See bundled LICENSE.txt &amp; NOTICE.txt)</div>
        </div>
      </div>

      <div class="cover-chapters">
        <div class="cover-chapters-title">Manual Overview</div>
        <ul>{chapter_items}</ul>
      </div>
    </div>

    <div class="cover-footer">
      <span>Copyright &copy; 2026 Amit Datta, Nilotpal De, Rishu Ghose</span>
      <span>Offline-Ready &bull; Two-Gate Atomic Control Plane</span>
    </div>
  </section>

  <main class="doc-body">
    {parsed.body_html}
  </main>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Headless Browser Discovery & PDF Rendering
# ---------------------------------------------------------------------------


def discover_chromium_browsers(explicit_browser: str | None = None) -> list[Path]:
    """Return ordered list of installed Chromium-based browsers (Chrome preferred, Edge/Chromium fallback)."""
    if explicit_browser:
        cand = Path(explicit_browser)
        if cand.is_file():
            return [cand.resolve()]
        found = shutil.which(explicit_browser)
        if found:
            return [Path(found).resolve()]
        raise FileNotFoundError(f"Requested PDF browser not found: {explicit_browser}")

    env_browser = os.environ.get("ROLLBACK_CONTROL_PDF_BROWSER", "").strip()
    if env_browser:
        return discover_chromium_browsers(env_browser)

    system = platform.system()
    candidates: list[Path] = []
    path_names: tuple[str, ...]
    if system == "Windows":
        pf_x86 = Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        pf = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        # Prefer Google Chrome over Edge on Windows (avoids Edge UWP SecondaryTileManager stalls
        # under sandboxed/containerized profiles), while keeping Edge as automatic fallback.
        candidates.extend(
            [
                pf / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf_x86 / "Google" / "Chrome" / "Application" / "chrome.exe",
                local_app / "Google" / "Chrome" / "Application" / "chrome.exe",
                pf_x86 / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                local_app / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                pf / "BraveSoftware" / "Brave-Browser" / "Application" / "brave.exe",
            ]
        )
        path_names = ("chrome", "chromium", "msedge")
    elif system == "Darwin":
        candidates.extend(
            [
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
                Path("/Applications/Brave Browser.app/Contents/MacOS/Brave Browser"),
                Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        )
        path_names = ("google-chrome", "chromium", "msedge")
    else:
        path_names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "microsoft-edge")

    discovered: list[Path] = []
    seen: set[Path] = set()
    for cand in candidates:
        if cand.is_file():
            resolved = cand.resolve()
            if resolved not in seen:
                seen.add(resolved)
                discovered.append(resolved)

    for name in path_names:
        found = shutil.which(name)
        if found:
            resolved = Path(found).resolve()
            if resolved not in seen:
                seen.add(resolved)
                discovered.append(resolved)

    if not discovered:
        raise FileNotFoundError(
            "No Chromium-based browser (Google Chrome, Microsoft Edge, or Chromium) was found for PDF rendering. "
            "Install Chrome/Edge or pass --browser / set ROLLBACK_CONTROL_PDF_BROWSER."
        )
    return discovered


def discover_chromium_browser(explicit_browser: str | None = None) -> Path:
    """Locate the highest-priority local Chromium-based browser for PDF printing."""
    return discover_chromium_browsers(explicit_browser)[0]


def _is_rosetta_translated() -> bool:
    """Return True when running as an x86_64 process under Rosetta 2 on Apple Silicon."""
    if platform.system() != "Darwin":
        return False
    try:
        proc = subprocess.run(
            ["sysctl", "-in", "sysctl.proc_translated"],
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0 and proc.stdout.strip() == "1"
    except (OSError, subprocess.SubprocessError):
        return False


def validate_pdf_artifact(pdf_path: Path, min_bytes: int = MIN_VALID_PDF_BYTES) -> int:
    """Fail-closed validation ensuring generated PDF exists, has %PDF- header, and non-trivial size."""
    if not pdf_path.is_file():
        raise RuntimeError(f"Expected PDF artifact was not created: {pdf_path}")
    data = pdf_path.read_bytes()
    if len(data) < min_bytes:
        raise RuntimeError(f"Generated PDF is unexpectedly small ({len(data)} bytes < {min_bytes}): {pdf_path}")
    if not data.startswith(b"%PDF-"):
        raise RuntimeError(f"Generated file does not have a valid %PDF- signature: {pdf_path}")
    if b"%%EOF" not in data[-2048:]:
        raise RuntimeError(f"Generated PDF appears truncated (missing %%EOF trailer): {pdf_path}")
    return len(data)


def render_manual_to_pdf(
    input_md: Path,
    output_pdf: Path,
    *,
    release_label: str = "",
    page_size: str = "Letter",
    browser: str | None = None,
    write_html_path: Path | None = None,
    timeout_sec: int = 120,
) -> dict[str, Any]:
    """Render a Markdown user manual to a validated, print-ready PDF file."""
    if not input_md.is_file():
        raise FileNotFoundError(f"Input Markdown manual not found: {input_md}")

    md_text = input_md.read_text(encoding="utf-8")
    styled_html = build_styled_html(
        md_text,
        release_label=release_label,
        page_size=page_size,
        repo_root=REPO_ROOT,
    )

    if write_html_path is not None:
        write_html_path.parent.mkdir(parents=True, exist_ok=True)
        write_html_path.write_text(styled_html, encoding="utf-8")

    browsers = discover_chromium_browsers(browser)
    output_pdf.parent.mkdir(parents=True, exist_ok=True)
    if output_pdf.exists():
        output_pdf.unlink()

    used_browser = browsers[0]
    # On Windows, Chromium's background Crashpad/helper children can briefly keep inherited
    # browser_*.log or browser_profile_* handles open after the parent exits; ignore_cleanup_errors
    # prevents a transient WinError 32 during temp cleanup from failing an already-validated PDF render.
    with tempfile.TemporaryDirectory(prefix="rc_manual_pdf_", ignore_cleanup_errors=True) as tmp_dir:
        tmp_path = Path(tmp_dir)
        html_file = tmp_path / "user_manual.html"
        html_file.write_text(styled_html, encoding="utf-8")

        last_err = ""
        rendered_ok = False
        # When invoked inside an x86_64 Rosetta 2 shell on Apple Silicon (e.g., macOS Intel CI
        # cross-builds on macos-15), universal2 Chrome/Edge inherit the x86_64 slice and hang in
        # headless PDF printing. Prefixing with `arch -arm64` runs the browser natively on arm64.
        native_prefix = ["arch", "-arm64"] if (_is_rosetta_translated() and shutil.which("arch")) else []

        for b_idx, browser_path in enumerate(browsers):
            used_browser = browser_path

            # Trusted local static HTML only: try --no-sandbox first so containerized/sandboxed
            # build environments (CI runners, AppContainer) do not stall waiting on nested sandboxes.
            for a_idx, extra_flags in enumerate((["--no-sandbox"], [])):
                profile_dir = tmp_path / f"browser_profile_{b_idx}_{a_idx}"
                log_file = tmp_path / f"browser_{b_idx}_{a_idx}.log"
                cmd = [
                    *native_prefix,
                    str(browser_path),
                    *extra_flags,
                    "--headless=new",
                    "--disable-gpu",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-background-mode",
                    "--disable-component-update",
                    "--disable-sync",
                    "--disable-default-apps",
                    "--disable-crash-reporter",
                    f"--user-data-dir={profile_dir}",
                    "--no-pdf-header-footer",
                    f"--print-to-pdf={output_pdf.resolve()}",
                    html_file.resolve().as_uri(),
                ]
                if output_pdf.exists():
                    output_pdf.unlink()
                try:
                    # Redirect stdout/stderr to a unique per-attempt regular file rather than pipes
                    # so Chromium background helper/crashpad children cannot block proc.wait() on
                    # inherited pipe EOF or hold a shared log file open across retry attempts.
                    with log_file.open("w", encoding="utf-8", errors="replace") as log_fh:
                        proc = subprocess.run(
                            cmd,
                            check=False,
                            stdin=subprocess.DEVNULL,
                            stdout=log_fh,
                            stderr=subprocess.STDOUT,
                            timeout=timeout_sec,
                        )
                except subprocess.TimeoutExpired:
                    last_err = f"{browser_path.name} timed out after {timeout_sec}s"
                    continue

                if proc.returncode == 0 and output_pdf.is_file() and output_pdf.stat().st_size >= MIN_VALID_PDF_BYTES:
                    rendered_ok = True
                    break
                try:
                    log_text = (
                        log_file.read_text(encoding="utf-8", errors="replace").strip()
                        if log_file.exists()
                        else ""
                    )
                except OSError:
                    log_text = ""
                last_err = log_text or f"{browser_path.name} exited with code {proc.returncode}"
            if rendered_ok:
                break

        try:
            pdf_bytes = validate_pdf_artifact(output_pdf)
        except RuntimeError as exc:
            raise RuntimeError(f"{exc} (browser={used_browser}, details={last_err[:400]})") from exc

    return {
        "input_md": str(input_md.resolve()),
        "output_pdf": str(output_pdf.resolve()),
        "browser": str(used_browser),
        "pdf_bytes": pdf_bytes,
    }


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Render docs/USER_MANUAL.md into a professional standalone USER_MANUAL.pdf."
    )
    parser.add_argument(
        "--input",
        type=Path,
        default=DEFAULT_INPUT_MD,
        help="Path to source Markdown manual (default: docs/USER_MANUAL.md).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Destination path for the generated USER_MANUAL.pdf.",
    )
    parser.add_argument(
        "--release-label",
        default="",
        help="Optional release label displayed on the cover/header (e.g. v1.0).",
    )
    parser.add_argument(
        "--page-size",
        choices=("Letter", "A4"),
        default="Letter",
        help="PDF page size (default: Letter).",
    )
    parser.add_argument(
        "--browser",
        default=None,
        help="Explicit Chromium/Edge/Chrome executable path (optional; auto-discovered).",
    )
    parser.add_argument(
        "--write-html",
        type=Path,
        default=None,
        help="Optional path to also write the intermediate styled HTML for inspection.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    result = render_manual_to_pdf(
        input_md=args.input,
        output_pdf=args.output,
        release_label=args.release_label,
        page_size=args.page_size,
        browser=args.browser,
        write_html_path=args.write_html,
    )
    size_kb = result["pdf_bytes"] / 1024.0
    print(
        f"[OK] Rendered {result['output_pdf']} ({size_kb:.1f} KB) using {Path(result['browser']).name}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
