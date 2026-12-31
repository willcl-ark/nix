"""Shared Ralph page colors, controls and persisted theme preference."""

import html
from pathlib import Path

_ROOT = Path(__file__).parent
STYLE = (_ROOT / "theme.css").read_text(encoding="utf-8")
SCRIPT = (_ROOT / "theme.js").read_text(encoding="utf-8")
BUTTON = '<button type="button" data-theme-toggle hidden>Switch theme</button>'


def save_assets(report_dir):
    from .report import _write_public_file

    report_dir = Path(report_dir)
    report_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    _write_public_file(report_dir / "theme.css", STYLE, skip_unchanged=True)
    _write_public_file(report_dir / "theme.js", SCRIPT, skip_unchanged=True)


def run_nav(current, *, review=None, verification=None, execution=None, history=None):
    """Only offer destinations that exist for this exact run."""
    links = ['<a data-back-reviews href="/stats/reviews/">← Reviews</a>']
    for label, url in (
        ("Review", review),
        ("Verification", verification),
        ("Execution", execution),
        ("History", history),
    ):
        if label == current:
            links.append(f'<span aria-current="page">{label}</span>')
        elif url:
            links.append(f'<a href="{html.escape(url)}">{label}</a>')
    return '<nav class="run-nav" aria-label="Review run">' + " ".join(links) + "</nav>"
