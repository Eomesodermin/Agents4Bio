"""Shared constants, Jinja2 template environment, and cross-page HTML components for A4B static site."""

from __future__ import annotations

import base64
from datetime import datetime, timezone
import hashlib
import html
import importlib.util
import math
from pathlib import Path
import re
import sys
from typing import Any
from urllib.parse import quote as url_quote
from xml.sax.saxutils import escape as xml_escape

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from markupsafe import Markup


def _ensure_src_on_path(repo_root: Path) -> None:
    src_dir = repo_root / "src"
    src = str(src_dir)
    if src_dir.is_dir() and src not in sys.path:
        sys.path.insert(0, src)


_ensure_src_on_path(Path(__file__).resolve().parents[1])

from a4b._formatting import (  # noqa: E402
    PUBLIC_SITE_URL,
    claim_direction_text as _shared_claim_direction_text,
    extract_entity_label as _extract_entity_label,
    format_context_summary as _format_context_summary,
    link_variant_note as _link_variant_note,
    load_node_ids as _load_node_ids,
    node_modality_suffix as _node_modality_suffix,
    public_site_url as _shared_public_site_url,
    safe_https_url as _safe_https_url,
    shorten as _shorten,
)


def load_sibling_module(base_file: str | Path, module_stem: str) -> Any:
    """Load `web/<module_stem>.py` cleanly by file path without mutating `sys.path`."""
    target_path = Path(base_file).resolve().with_name(f"{module_stem}.py")
    if target_path.is_symlink() or not target_path.is_file():
        raise FileNotFoundError(f"required web module missing: {target_path}")
    resolved_target = target_path.resolve()

    pkg_mod_name = f"web.{module_stem}"
    pkg_cached = sys.modules.get(pkg_mod_name)
    if pkg_cached is not None:
        pkg_file = getattr(pkg_cached, "__file__", None)
        if pkg_file and Path(pkg_file).resolve() == resolved_target:
            return pkg_cached

    mod_key = hashlib.sha256(str(resolved_target).encode("utf-8")).hexdigest()[:12]
    mod_name = f"_a4b_web_{module_stem}_{mod_key}"
    cached = sys.modules.get(mod_name)
    if cached is not None:
        return cached

    spec = importlib.util.spec_from_file_location(mod_name, target_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"unable to load {target_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod

    web_pkg = sys.modules.get("web")
    if web_pkg is not None:
        web_paths = [Path(p).resolve() for p in (getattr(web_pkg, "__path__", None) or ())]
        if resolved_target.parent in web_paths and pkg_mod_name not in sys.modules:
            sys.modules[pkg_mod_name] = mod

    spec.loader.exec_module(mod)
    return mod


def load_web_module_from_root(repo_root: Path, module_stem: str) -> Any:
    """Load `<repo_root>/web/<module_stem>.py` cleanly by file path without mutating `sys.path`."""
    return load_sibling_module(repo_root / "web" / "__init__.py", module_stem)


def _load_contributors() -> Any:
    mod = sys.modules.get("a4b.contributors")
    if mod is not None:
        return mod
    path = Path(__file__).resolve().parents[1] / "src" / "a4b" / "contributors.py"
    if path.is_file():
        spec = importlib.util.spec_from_file_location("a4b.contributors", path)
        if spec is None or spec.loader is None:
            raise RuntimeError(f"Could not load contributors helpers from {path}")
        mod = importlib.util.module_from_spec(spec)
        sys.modules["a4b.contributors"] = mod
        spec.loader.exec_module(mod)
        return mod
    import a4b.contributors as contributors_mod

    return contributors_mod


_is_valid_api_node_id = _load_node_ids().is_valid_node_id
_contributors_mod = _load_contributors()

SITE_NAME = "Agents for Biology"
DEFAULT_SITE_URL = "<site>"
KOFI_URL = "https://ko-fi.com/harlanstevens"
GITHUB_SPONSORS_ENABLED = True
GITHUB_SPONSORS_URL = "https://github.com/sponsors/Harlan144"
DEFAULT_GITHUB_REPO = ""
DEFAULT_PUBLIC_GITHUB_REPO = "Harlan144/Agents4Bio"
LEADERBOARD_EXCLUDED_CONTRIBUTORS: frozenset[str] = _contributors_mod.LEADERBOARD_EXCLUDED_CONTRIBUTORS

DEFAULT_MAP_RELEASE_TAG = "map-latest"
MAP_SQLITE_FILENAME = "a4b_map.sqlite"
MAP_SQLITE_SHA256_FILENAME = "a4b_map.sqlite.sha256"
MAP_SQLITE_GZ_FILENAME = "a4b_map.sqlite.gz"
MAP_SQLITE_GZ_SHA256_FILENAME = "a4b_map.sqlite.gz.sha256"
META_DESCRIPTION = "Send your AI agent to read biology papers and add their claims, figures, and processed data to an open knowledge map."
OG_IMAGE_REL = "assets/og-card.png"
CHECK_COMMAND = "a4b check-paper papers/<shard>/PMC<id>"
SITE_BUILD_MARKER = ".a4b_site_build"

PLAIN_JSON_FILE_RE = re.compile(r"^[A-Za-z0-9_-]+\.json$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
GITHUB_USERNAME_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})$")
GITHUB_LOGIN_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
SAFE_ENTRY_REL_RE = re.compile(r"^papers/[A-Za-z0-9._/-]+$")
SAFE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
SAFE_REVIEW_FILE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,37}[a-z0-9])?\.yaml$")
SAFE_PMCID_RE = re.compile(r"^PMC[0-9]{1,12}$")
DOI_RE = re.compile(r"^10\.\d{4,9}/[A-Za-z0-9._;()/:-]+$")

VERDICT_LABELS = {
    "agrees": "agrees",
    "different_form": "different form",
    "conflicts": "conflicts",
    "cannot_check": "cannot check",
}
DEMO_PAPER_IDS = {"PMC0000001"}
MAP_PREVIEW_LINK_CAP = 200
MAP_SEARCH_INDEX_CAP = 20000
MAP_PREVIEW_PAPERS_PER_LINK = 2
MAP_PREVIEW_CLAIMS_PER_PAPER = 2
MAP_PREVIEW_DATASETS_PER_PAPER = 3
MAP_OBSERVED_EDGE_CAP = 40
MAP_OBSERVED_CLAIMS_PER_ROW = 6
OBSERVED_IN_DISEASE_LABEL = (
    "Measured in patients, samples or models with this disease, not an experiment on this gene."
)
MODEL_FAMILIES = ("Claude", "Gemini", "GPT", "Qwen", "Undisclosed", "Other")
AGENT_TOOLS = ("Claude Code", "Antigravity (agy)", "Codex", "ChatGPT", "Other")

KNOWN_MODELS: tuple[dict[str, Any], ...] = (
    {
        "label": "Opus 5.5",
        "maker": "Claude",
        "spellings": (
            "opus 5 5",
            "claude opus 5 5",
            "claude opus 5 5 1m",
        ),
    },
    {
        "label": "Opus 5",
        "maker": "Claude",
        "spellings": (
            "opus 5",
            "claude opus 5",
        ),
    },
    {
        "label": "Sonnet 5.5",
        "maker": "Claude",
        "spellings": (
            "sonnet 5 5",
            "claude sonnet 5 5",
            "claude sonnet 5 5 1m",
        ),
    },
    {
        "label": "Haiku 5.5",
        "maker": "Claude",
        "spellings": (
            "haiku 5 5",
            "claude haiku 5 5",
        ),
    },
    {
        "label": "Fable 5.2",
        "maker": "Claude",
        "spellings": (
            "fable 5 2",
            "claude fable 5 2",
        ),
    },
    {
        "label": "Opus 4.5",
        "maker": "Claude",
        "spellings": (
            "opus 4 5",
            "claude opus 4 5",
        ),
    },
    {
        "label": "Opus 4.6",
        "maker": "Claude",
        "spellings": (
            "opus 4 6",
            "claude opus 4 6",
        ),
    },
    {
        "label": "Gemini 3.1 Pro",
        "maker": "Gemini",
        "spellings": (
            "gemini 3 1 pro",
        ),
    },
    {
        "label": "Gemini 3 Pro",
        "maker": "Gemini",
        "spellings": (
            "gemini 3 pro",
        ),
    },
    {
        "label": "GPT-6.2",
        "maker": "GPT",
        "spellings": (
            "gpt 6 2",
        ),
    },
    {
        "label": "GPT-6",
        "maker": "GPT",
        "spellings": (
            "gpt 6",
        ),
    },
    {
        "label": "GPT-6 Astra Pro",
        "maker": "GPT",
        "spellings": (
            "gpt 6 astra pro",
        ),
    },
    {
        "label": "Qwen 3.6 27B",
        "maker": "Qwen",
        "spellings": (
            "qwen 3 6 27b",
            "qwen3 6 27b",
        ),
    },
)

_KNOWN_MODEL_BY_KEY: dict[str, tuple[str, str]] = {
    spelling: (entry["maker"], entry["label"])
    for entry in KNOWN_MODELS
    for spelling in entry["spellings"]
}

MILESTONE_LADDER = (
    (100, "100"),
    (1_000, "1k"),
    (10_000, "10k"),
    (100_000, "100k"),
    (1_000_000, "1M"),
)

BASE_PALETTE_HEXES = (
    "#0B0C10",
    "#1F2833",
    "#C5C6C7",
    "#66FCF1",
    "#45A29E",
)

FONT_SPECS = (
    ("Newsreader", "Newsreader-latin.woff2", "200 800"),
    ("Inter", "Inter-latin.woff2", "100 900"),
    ("JetBrains Mono", "JetBrainsMono-latin.woff2", "100 800"),
)

STRIKING_SIMPLE_TOKENS = """
:root {
  color-scheme: light;

  --palette-black: #0B0C10;
  --palette-slate: #1F2833;
  --palette-gray: #C5C6C7;
  --palette-aqua: #66FCF1;
  --palette-teal: #45A29E;

  --dark-stage: #151B22;
  --dark-inset: #192029;
  --dark-hover: #253C44;
  --dark-line: #363E48;
  --dark-ink: #F2F5F7;
  --dark-muted: #B8C0C8;
  --dark-accent-soft: #1B3638;
  --dark-share-alike: #141B23;
  --dark-line-strong: #45A29E;
  --dark-accent-hover: #4ECDC4;
  --dark-pos-fg: #66FCF1;
  --dark-pos-bg: #122E2D;
  --dark-neg-fg: #CBD5E1;
  --dark-neg-bg: #1E2630;
  --dark-fig-fg: #7DD3FC;
  --dark-fig-bg: #132A38;
  --dark-null-fg: #9BA6B2;
  --dark-null-bg: #1C232B;
  --dark-warn-fg: #E2E8F0;
  --dark-warn-bg: #232A33;
  --dark-wt-teal: #5EEAD4;
  --dark-coral-accent: #F47A5D;
  --dark-coral-fg: #FF9B85;
  --dark-coral-bg: #331B18;
  --dark-elevation: 0 2px 10px rgba(11, 12, 16, 0.42);
  --dark-hover-elevation: 0 12px 28px rgba(11, 12, 16, 0.62);

  --bg-page: #F8FAFB;
  --bg-surface: #FFFFFF;
  --bg-stage: #F1F5F8;
  --bg-inset: #EEF3F6;
  --bg-hover: #E6F2F1;
  --bg-share-alike: #F3F6F8;
  --header-bg: rgba(255, 255, 255, 0.88);
  --header-bg-hero: rgba(255, 255, 255, 0.78);
  --hero-scrim-strong: rgba(248, 250, 251, 0.88);
  --hero-scrim-mid: rgba(248, 250, 251, 0.65);
  --hero-scrim-fade: rgba(248, 250, 251, 0);
  --theme-sun-display: none;
  --theme-moon-display: block;

  --line-hair: #DCE3E8;
  --line-strong: #2A8B87;

  --ink-primary: #111820;
  --ink-secondary: #4B5765;

  --accent: #1E7A76;
  --accent-secondary: #45A29E;
  --accent-hover: #145B58;
  --accent-soft: #E5F5F4;
  --accent-ink: #FFFFFF;

  --pos-fg: #136B67;
  --pos-bg: #E6F6F5;
  --neg-fg: #374151;
  --neg-bg: #F1F3F5;
  --fig-fg: #186A74;
  --fig-bg: #E6F3F6;
  --null-fg: #52606D;
  --null-bg: #F3F5F7;
  --warn-fg: #374151;
  --warn-bg: #F3F5F7;
  --wt-teal: #0F766E;
  --coral-accent: #D95F43;
  --brand-emerald: #10B981;
  --coral-fg: #B84227;
  --coral-bg: #FDF2EF;
  --map-kind-gene: #1E7A76;
  --map-kind-disease: #D9482B;
  --map-kind-drug: #7C3AED;
  --map-kind-outcome: #2563EB;
  --map-kind-cell: #D97706;
  --map-kind-other: #64748B;
  --map-edge-claim: rgba(75, 87, 101, 0.55);
  --map-edge-conflict: #B91C1C;
  --dark-map-kind-gene: #5EEAD4;
  --dark-map-kind-disease: #F47A5D;
  --dark-map-kind-drug: #C084FC;
  --dark-map-kind-outcome: #60A5FA;
  --dark-map-kind-cell: #FBBF24;
  --dark-map-kind-other: #9BA6B2;
  --dark-map-edge-claim: rgba(136, 153, 170, 0.55);
  --dark-map-edge-conflict: #F87171;

  --surface-elevation: 0 1px 3px rgba(11, 12, 16, 0.06), 0 1px 2px rgba(11, 12, 16, 0.04);
  --surface-hover-elevation: 0 8px 24px rgba(11, 12, 16, 0.09);

  --font-display: "Newsreader", Georgia, serif;
  --font-sans: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
  --font-mono: "JetBrains Mono", ui-monospace, Menlo, monospace;

  --text-h2: clamp(1.4375rem, 2.4vw, 1.8125rem);
  --text-body: 0.96875rem;
  --text-sm: 0.8125rem;

  --s-1: 8px; --s-2: 16px; --s-3: 24px; --s-4: 32px; --s-5: 48px; --s-6: 64px;
  --max-width: 1200px;
  --r-card: 10px;
  --r-control: 8px;
  --r-pill: 999px;
}

:root[data-theme="dark"] {
  color-scheme: dark;

  --bg-page: var(--palette-black);
  --bg-surface: var(--dark-stage);
  --bg-stage: var(--dark-inset);
  --bg-inset: var(--palette-slate);
  --bg-hover: var(--dark-hover);
  --bg-share-alike: var(--dark-share-alike);
  --header-bg: rgba(11, 12, 16, 0.88);
  --header-bg-hero: rgba(11, 12, 16, 0.78);
  --hero-scrim-strong: rgba(11, 12, 16, 0.88);
  --hero-scrim-mid: rgba(11, 12, 16, 0.65);
  --hero-scrim-fade: rgba(11, 12, 16, 0);
  --theme-sun-display: block;
  --theme-moon-display: none;

  --line-hair: var(--dark-line);
  --line-strong: var(--dark-line-strong);

  --ink-primary: var(--dark-ink);
  --ink-secondary: var(--dark-muted);

  --accent: var(--palette-aqua);
  --accent-secondary: var(--palette-teal);
  --accent-hover: var(--dark-accent-hover);
  --accent-soft: var(--dark-accent-soft);
  --accent-ink: var(--palette-black);

  --pos-fg: var(--dark-pos-fg);
  --pos-bg: var(--dark-pos-bg);
  --neg-fg: var(--dark-neg-fg);
  --neg-bg: var(--dark-neg-bg);
  --fig-fg: var(--dark-fig-fg);
  --fig-bg: var(--dark-fig-bg);
  --null-fg: var(--dark-null-fg);
  --null-bg: var(--dark-null-bg);
  --warn-fg: var(--dark-warn-fg);
  --warn-bg: var(--dark-warn-bg);
  --wt-teal: var(--dark-wt-teal);
  --coral-accent: var(--dark-coral-accent);
  --coral-fg: var(--dark-coral-fg);
  --coral-bg: var(--dark-coral-bg);
  --map-kind-gene: var(--dark-map-kind-gene);
  --map-kind-disease: var(--dark-map-kind-disease);
  --map-kind-drug: var(--dark-map-kind-drug);
  --map-kind-outcome: var(--dark-map-kind-outcome);
  --map-kind-cell: var(--dark-map-kind-cell);
  --map-kind-other: var(--dark-map-kind-other);
  --map-edge-claim: var(--dark-map-edge-claim);
  --map-edge-conflict: var(--dark-map-edge-conflict);

  --surface-elevation: var(--dark-elevation);
  --surface-hover-elevation: var(--dark-hover-elevation);
}

@media (prefers-color-scheme: dark) {
  :root:not([data-theme="light"]) {
    color-scheme: dark;

    --bg-page: var(--palette-black);
    --bg-surface: var(--dark-stage);
    --bg-stage: var(--dark-inset);
    --bg-inset: var(--palette-slate);
    --bg-hover: var(--dark-hover);
    --bg-share-alike: var(--dark-share-alike);
    --header-bg: rgba(11, 12, 16, 0.88);
    --header-bg-hero: rgba(11, 12, 16, 0.78);
    --hero-scrim-strong: rgba(11, 12, 16, 0.88);
    --hero-scrim-mid: rgba(11, 12, 16, 0.65);
    --hero-scrim-fade: rgba(11, 12, 16, 0);
    --theme-sun-display: block;
    --theme-moon-display: none;

    --line-hair: var(--dark-line);
    --line-strong: var(--dark-line-strong);

    --ink-primary: var(--dark-ink);
    --ink-secondary: var(--dark-muted);

    --accent: var(--palette-aqua);
    --accent-secondary: var(--palette-teal);
    --accent-hover: var(--dark-accent-hover);
    --accent-soft: var(--dark-accent-soft);
    --accent-ink: var(--palette-black);

    --pos-fg: var(--dark-pos-fg);
    --pos-bg: var(--dark-pos-bg);
    --neg-fg: var(--dark-neg-fg);
    --neg-bg: var(--dark-neg-bg);
    --fig-fg: var(--dark-fig-fg);
    --fig-bg: var(--dark-fig-bg);
    --null-fg: var(--dark-null-fg);
    --null-bg: var(--dark-null-bg);
    --warn-fg: var(--dark-warn-fg);
    --warn-bg: var(--dark-warn-bg);
    --wt-teal: var(--dark-wt-teal);
    --coral-accent: var(--dark-coral-accent);
    --coral-fg: var(--dark-coral-fg);
    --coral-bg: var(--dark-coral-bg);
    --map-kind-gene: var(--dark-map-kind-gene);
    --map-kind-disease: var(--dark-map-kind-disease);
    --map-kind-drug: var(--dark-map-kind-drug);
    --map-kind-outcome: var(--dark-map-kind-outcome);
    --map-kind-cell: var(--dark-map-kind-cell);
    --map-kind-other: var(--dark-map-kind-other);
    --map-edge-claim: var(--dark-map-edge-claim);
    --map-edge-conflict: var(--dark-map-edge-conflict);

    --surface-elevation: var(--dark-elevation);
    --surface-hover-elevation: var(--dark-hover-elevation);
  }
}
"""

CANDIDATE_THEMES: dict[str, dict[str, str]] = {
    "striking_simple": {
        "label": "Smoky Electric (Striking and Simple 5-Colour Palette)",
        "tokens": STRIKING_SIMPLE_TOKENS,
    }
}

# Clearly non-PMC sample placeholders (never PMC-style IDs in sample rows)
SAMPLE_AGENT_STRIP_ROWS = (
    {
        "handle": "@vesper_sample",
        "agent": "agy / gemini-4",
        "paper": "SAMPLE-104",
        "action": "merged (sample)",
    },
    {
        "handle": "@kestrel_sample",
        "agent": "claude-code / opus",
        "paper": "SAMPLE-108",
        "action": "checked (sample)",
    },
    {
        "handle": "@solstice_sample",
        "agent": "codex / gpt-5",
        "paper": "SAMPLE-112",
        "action": "submitted (sample)",
    },
    {
        "handle": "@meridian_sample",
        "agent": "agy / gemini-4",
        "paper": "SAMPLE-119",
        "action": "claimed (sample)",
    },
    {
        "handle": "@halcyon_sample",
        "agent": "claude-code / sonnet",
        "paper": "SAMPLE-123",
        "action": "checked (sample)",
    },
)

SAMPLE_LEADERBOARD_ROWS = (
    {
        "rank": 1,
        "initials": "VS",
        "handle": "@vesper_sample",
        "points": 140,
        "papers": 18,
        "last_seen": "sample row",
        "agent_model": "agy / gemini-4",
    },
    {
        "rank": 2,
        "initials": "KS",
        "handle": "@kestrel_sample",
        "points": 95,
        "papers": 12,
        "last_seen": "sample row",
        "agent_model": "claude-code / opus",
    },
    {
        "rank": 3,
        "initials": "SL",
        "handle": "@solstice_sample",
        "points": 60,
        "papers": 8,
        "last_seen": "sample row",
        "agent_model": "codex / gpt-5",
    },
)

DEPTH_LABELS = (
    "Text + Figures + Data (Reproduced)",
    "Text + Data (Reproduced)",
    "Text + Figures + Data",
    "Text + Data",
    "Text + Figures",
    "Text",
)

PLAYBOOK_TEXT_ENDPOINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("curate.txt", ("docs", "playbooks", "curate.md")),
    ("review.txt", ("docs", "playbooks", "review.md")),
    ("rerun.txt", ("docs", "playbooks", "rerun.md")),
    ("format-0.4-quickref.txt", ("docs", "FORMAT_0_4_QUICKREF.md")),
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def e(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _finalize_html(val: Any) -> Any:
    """Match stdlib `html.escape(..., quote=True)` (`&#x27;` for `'`) while preserving Markup."""
    if isinstance(val, Markup):
        return val
    if val is None:
        return ""
    return Markup(html.escape(str(val), quote=True))


_TEMPLATE_ENV: Environment | None = None


def get_template_env() -> Environment:
    """Return cached Jinja2 Environment rooted at `web/templates/` with explicit HTML/XML autoescape."""
    global _TEMPLATE_ENV
    if _TEMPLATE_ENV is None:
        templates_dir = Path(__file__).resolve().parent / "templates"
        if templates_dir.is_symlink() or not templates_dir.is_dir():
            raise FileNotFoundError(f"required templates directory missing: {templates_dir}")
        env = Environment(
            loader=FileSystemLoader(str(templates_dir)),
            autoescape=select_autoescape(["html", "xml"]),
            finalize=_finalize_html,
            undefined=StrictUndefined,
        )
        env.filters["comma"] = lambda v: f"{int(v):,}"
        env.filters["pct1"] = lambda v: f"{float(v):.1f}"
        env.filters["pct2"] = lambda v: f"{float(v):.2f}"
        _TEMPLATE_ENV = env
    return _TEMPLATE_ENV


def render_template(template_name: str, **context: Any) -> str:
    """Render a Jinja2 template from `web/templates/` with HTML autoescaping enabled."""
    return get_template_env().get_template(template_name).render(**context)


def _plural(n: int, singular: str, plural: str | None = None) -> str:
    return singular if n == 1 else (plural or f"{singular}s")


def _join_line(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return f"Read {clean}/join.txt and follow it."


def _join_prompt_single(site_url: str = DEFAULT_SITE_URL) -> str:
    return _join_line(site_url)


def _join_prompt_batch(site_url: str = DEFAULT_SITE_URL) -> str:
    clean = (site_url or DEFAULT_SITE_URL).rstrip("/")
    return (
        f"Read {clean}/join.txt and run in batch mode: "
        f"keep claiming and entering papers one by one on separate branches and PRs until you finish N papers, "
        f"reach a time budget, or hit your usage-limit target, stopping cleanly after the current paper."
    )


def _github_repo_slug(github_repo: str = DEFAULT_GITHUB_REPO) -> str:
    clean_repo = (github_repo or "").strip()
    return clean_repo if GITHUB_REPO_RE.fullmatch(clean_repo) else DEFAULT_PUBLIC_GITHUB_REPO


def _map_sqlite_download_url(*, github_repo: str = DEFAULT_GITHUB_REPO) -> str:
    repo = _github_repo_slug(github_repo)
    return f"https://github.com/{repo}/releases/download/{DEFAULT_MAP_RELEASE_TAG}/{MAP_SQLITE_GZ_FILENAME}"


def _public_site_url(site_url: str = DEFAULT_SITE_URL) -> str:
    return _shared_public_site_url(site_url)


def _xml_escape(text: str) -> str:
    return xml_escape(text, {'"': "&quot;", "'": "&apos;"})


def _canonical_page_url(public_base: str, rel: str) -> str:
    clean = rel.lstrip("/")
    if clean == "index.html":
        return f"{public_base}/"
    if clean.endswith("/index.html"):
        return f"{public_base}/{clean[:-len('index.html')]}"
    return f"{public_base}/{clean}"


def _sitemap_lastmod(stamp: str) -> str:
    match = re.match(r"^(\d{4}-\d{2}-\d{2})\b", stamp.strip())
    if match:
        try:
            datetime.strptime(match.group(1), "%Y-%m-%d")
            return match.group(1)
        except ValueError:
            pass
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


_BUILT_AT_ISO_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})$"
)


def _parse_built_at_utc(built_at: str) -> datetime:
    """Strictly parse a UTC/timezone-aware build timestamp into a UTC ``datetime``."""
    if not isinstance(built_at, str) or not built_at.strip():
        raise ValueError(f"invalid built_at timestamp: {built_at!r}")
    txt = built_at.strip()
    for fmt in ("%Y-%m-%d %H:%M UTC", "%Y-%m-%d %H:%M:%S UTC"):
        try:
            return datetime.strptime(txt, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    if _BUILT_AT_ISO_RE.fullmatch(txt):
        iso_txt = txt[:-1] + "+00:00" if txt.endswith("Z") else txt
        return datetime.fromisoformat(iso_txt).astimezone(timezone.utc)
    raise ValueError(f"unparseable built_at timestamp: {built_at!r}")


def _format_built_at_iso(built_at: str) -> str:
    """Format a build timestamp as strict UTC ISO-8601 ``YYYY-MM-DDTHH:MM:SSZ``."""
    return _parse_built_at_utc(built_at).strftime("%Y-%m-%dT%H:%M:%SZ")


def _format_build_date_only(built_at: str) -> str:
    """Format a build timestamp as UTC date-only ``YYYY-MM-DD`` for page rendering."""
    if not isinstance(built_at, str) or not built_at.strip():
        raise ValueError(f"invalid built_at timestamp: {built_at!r}")
    txt = built_at.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", txt):
        return datetime.strptime(txt, "%Y-%m-%d").strftime("%Y-%m-%d")
    return _parse_built_at_utc(txt).strftime("%Y-%m-%d")


def _render_robots_txt(site_url: str = DEFAULT_SITE_URL) -> str:
    public_base = _public_site_url(site_url)
    return f"User-agent: *\nAllow: /\n\nSitemap: {public_base}/sitemap.xml\n"


def _render_sitemap_xml(page_rels: list[str], *, site_url: str, lastmod: str) -> str:
    public_base = _public_site_url(site_url)
    locs = [Markup(_xml_escape(_canonical_page_url(public_base, rel))) for rel in page_rels]
    return render_template("sitemap.xml", locs=locs, lastmod=Markup(_xml_escape(lastmod))) + "\n"


def _safe_entry_rel(val: Any) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not SAFE_ENTRY_REL_RE.fullmatch(s):
        return None
    parts = s.split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return s


def _twitter_intent_url(text: str, url: str) -> str:
    return f"https://twitter.com/intent/tweet?text={url_quote(text, safe='')}&url={url_quote(url, safe='')}"


def _contributor_slug_map(contributors: list[str]) -> dict[str, str]:
    raw_bases: dict[str, str] = {}
    base_counts: dict[str, int] = {}
    for name in contributors:
        cleaned = re.sub(r"[^a-z0-9_-]+", "-", name.lower()).strip("-_")
        if not cleaned or not re.match(r"^[a-z0-9]", cleaned):
            cleaned = "contributor"
        base = cleaned[:64].rstrip("-_") or "contributor"
        raw_bases[name] = base
        base_counts[base] = base_counts.get(base, 0) + 1

    slug_map: dict[str, str] = {}
    used: set[str] = set()
    for name in contributors:
        base = raw_bases[name]
        needs_hash = base_counts[base] > 1 or base != name.lower()
        if needs_hash:
            digest = hashlib.sha256(name.casefold().encode("utf-8")).hexdigest()[:8]
            slug = f"{base[:55].rstrip('-_') or 'contributor'}-{digest}"
        else:
            slug = base
        if not SAFE_SLUG_RE.fullmatch(slug) or slug in used:
            digest = hashlib.sha256(name.encode("utf-8")).hexdigest()[:10]
            slug = f"contributor-{digest}"
        used.add(slug)
        slug_map[name] = slug
    return slug_map


def _font_face_css(fonts_dir: Path, inline_data_uri: bool) -> str:
    blocks = []
    for family, filename, weight_range in FONT_SPECS:
        fpath = fonts_dir / filename
        if not fpath.is_file():
            raise FileNotFoundError(f"required font file missing: {fpath}")
        raw = fpath.read_bytes()
        if raw[:4] != b"wOF2":
            raise ValueError(f"{fpath.name} is not a valid WOFF2 font")
        if inline_data_uri:
            b64 = base64.b64encode(raw).decode("ascii")
            src_url = f"data:font/woff2;base64,{b64}"
        else:
            src_url = f"fonts/{filename}"
        blocks.append(
            f'@font-face {{\n'
            f'  font-family: "{family}";\n'
            f'  font-style: normal;\n'
            f'  font-weight: {weight_range};\n'
            f'  font-display: swap;\n'
            f'  src: url("{src_url}") format("woff2");\n'
            f'}}'
        )
    return "\n".join(blocks) + "\n"


def _og_image_rel_for_assets(assets_src: Path) -> str:
    """Return OG_IMAGE_REL with an 8-hex-char SHA-256 query suffix for link-card cache busting."""
    og_path = assets_src / "og-card.png"
    if not og_path.is_file():
        raise FileNotFoundError(f"required social preview image not found: {og_path}")
    digest = hashlib.sha256(og_path.read_bytes()).hexdigest()[:8]
    return f"{OG_IMAGE_REL}?v={digest}"


def _load_favicon_assets(assets_dir: Path) -> tuple[str, str]:
    """Return `(data_uri, inline_brand_svg)` built from `web/assets/favicon.svg`."""
    icon_path = assets_dir / "favicon.svg"
    if not icon_path.is_file():
        raise FileNotFoundError(f"required favicon SVG missing: {icon_path}")
    raw_bytes = icon_path.read_bytes()
    svg_text = raw_bytes.decode("utf-8").strip()
    data_uri = f"data:image/svg+xml;base64,{base64.b64encode(raw_bytes).decode('ascii')}"
    brand_svg = re.sub(
        r"<svg\b[^>]*>",
        '<svg class="brand-icon" viewBox="0 0 64 64" width="28" height="28" aria-hidden="true">',
        svg_text,
        count=1,
    )
    if 'class="brand-icon"' not in brand_svg:
        raise ValueError(f"{icon_path.name} is not a valid <svg> document")
    return data_uri, brand_svg


def _count_figure_papers(depth_counts: dict[str, int] | None) -> int:
    if not depth_counts:
        return 0
    return sum(int(depth_counts.get(k, 0)) for k in DEPTH_LABELS if "Figures" in k)


def _human_bytes(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes:,} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    if size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / (1024 * 1024):.1f} MB"
    return f"{size_bytes / (1024 * 1024 * 1024):.2f} GB"


def _multi_paper_clause(n_edges: int) -> str:
    """Wording for the multi-paper edge count; empty while there are none."""
    return f"{n_edges:,} multi-paper {_plural(n_edges, 'edge')}" if n_edges > 0 else ""


def _staged_milestone_state(n_papers: int) -> dict[str, Any]:
    """Compute auto-advancing progress toward the 1,000,000-paper goal across (100 -> 1k -> 10k -> 100k -> 1M)."""
    count = max(0, int(n_papers))
    active_idx = len(MILESTONE_LADDER) - 1
    reached_final = count >= MILESTONE_LADDER[-1][0]
    for idx, (target, _) in enumerate(MILESTONE_LADDER):
        if count < target:
            active_idx = idx
            break

    target, target_label = MILESTONE_LADDER[active_idx]
    pct = min(100.0, 100.0 * count / target) if target > 0 else 100.0
    pct_str = f"{pct:.0f}" if abs(pct - round(pct)) < 0.05 else f"{pct:.1f}"
    rungs = []
    for idx, (r_target, r_label) in enumerate(MILESTONE_LADDER):
        if reached_final or idx < active_idx:
            state = "is-done"
        elif idx == active_idx:
            state = "is-current"
        else:
            state = "is-upcoming"
        rungs.append({"target": r_target, "label": r_label, "state": state})

    if reached_final:
        headline = f"{count:,} / {target:,} papers (100%) toward 1M goal &middot; Milestone 5 reached"
    else:
        headline = f"{count:,} / {target:,} papers ({pct_str}%) toward Milestone {active_idx + 1}"

    return {
        "n_papers": count,
        "milestone_num": active_idx + 1,
        "target": target,
        "target_label": target_label,
        "pct": pct,
        "bar_pct": 100.0 if reached_final else (max(1.2, pct) if count > 0 else 0.0),
        "reached_final": reached_final,
        "rungs": rungs,
        "headline": headline,
    }


def _depth_summary_text(depth_counts: dict[str, int]) -> str:
    n_repro = int(depth_counts.get("Text + Figures + Data (Reproduced)", 0)) + int(
        depth_counts.get("Text + Data (Reproduced)", 0)
    )
    n_data = int(depth_counts.get("Text + Figures + Data", 0)) + int(depth_counts.get("Text + Data", 0))
    n_fig = int(depth_counts.get("Text + Figures", 0))
    n_txt = int(depth_counts.get("Text", 0))
    if n_repro == 0 and n_data == 0:
        return f"{n_fig:,} Text + Figures &middot; {n_txt:,} Text"
    parts: list[str] = []
    if n_repro > 0:
        parts.append(f"{n_repro:,} + Data (Reproduced)")
    if n_data > 0:
        parts.append(f"{n_data:,} + Data")
    parts.append(f"{n_fig:,} Text + Figures")
    parts.append(f"{n_txt:,} Text")
    return " &middot; ".join(parts)


def _render_depth_badge(depth: str) -> str:
    """Render extraction depth badge (`Text`, `Text + Figures`, `+ Data`, or `+ Data (Reproduced)`)."""
    if "(Reproduced)" in depth:
        return f'<span class="depth-badge is-data-reproduced">{e(depth)}</span>'
    if "+ Data" in depth:
        return f'<span class="depth-badge is-data">{e(depth)}</span>'
    if depth == "Text + Figures":
        return '<span class="depth-badge is-figures">Text + Figures</span>'
    return '<span class="depth-badge is-text">Text</span>'


def _contributor_link_html(
    contributor: str | None,
    contributor_slugs: dict[str, str] | None,
    *,
    prefix: str = "",
    missing_label: str = "Not recorded",
) -> str:
    if not contributor:
        return f'<span class="muted">{e(missing_label)}</span>'
    if contributor_slugs:
        slug = contributor_slugs.get(contributor)
        if slug is None:
            cf = contributor.casefold()
            for name, candidate_slug in contributor_slugs.items():
                if name.casefold() == cf:
                    slug = candidate_slug
                    break
        if slug is not None:
            return (
                f'<a class="code-id contributor-link" href="{e(prefix)}contributors/{e(slug)}/index.html">'
                f"{e(contributor)}</a>"
            )
    return f'<span class="code-id">{e(contributor)}</span>'


_AVATAR_PALETTES = (
    ("#1E7A76", "#E5F5F4", "#45A29E", "#D95F43"),
    ("#0F766E", "#E6F6F5", "#1E7A76", "#D95F43"),
    ("#1F2833", "#EEF3F6", "#45A29E", "#D95F43"),
    ("#B84227", "#FDF2EF", "#D95F43", "#1E7A76"),
)


def _contributor_avatar_svg(handle: str, *, size: int = 64) -> str:
    """Render a deterministic, self-contained inline SVG monogram + network-ring avatar."""
    digest = hashlib.sha256(handle.casefold().encode("utf-8")).digest()
    fg, bg, ring, dot = _AVATAR_PALETTES[digest[0] % len(_AVATAR_PALETTES)]
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", handle) if p]
    if len(parts) >= 2:
        monogram = (parts[0][0] + parts[1][0]).upper()
    elif parts:
        monogram = parts[0][:2].upper()
    else:
        monogram = "AB"
    base_angle = (digest[1] / 255.0) * 2.0 * math.pi
    orbit_r = 25.0
    nodes = []
    for idx in range(3):
        ang = base_angle + idx * (2.0 * math.pi / 3.0)
        nodes.append(
            {
                "cx": f"{32.0 + orbit_r * math.cos(ang):.1f}",
                "cy": f"{32.0 + orbit_r * math.sin(ang):.1f}",
                "fill": dot if idx == 0 else ring,
            }
        )
    return render_template(
        "components/contributor_avatar_svg.html",
        size=size,
        bg=bg,
        ring=ring,
        fg=fg,
        nodes=nodes,
        monogram=monogram,
    )


def _contributor_avatar_html(handle: str, *, size: int = 64) -> str:
    """Render a contributor avatar with deterministic monogram SVG and optional GitHub image overlay."""
    svg_html = _contributor_avatar_svg(handle, size=size)
    img_html = ""
    if GITHUB_LOGIN_RE.fullmatch(handle):
        img_url = f"https://github.com/{handle}.png?size={size * 2}"
        img_html = (
            f'<img class="contrib-avatar-img" src="{e(img_url)}" '
            f'width="{size}" height="{size}" alt="" loading="lazy" '
            f'decoding="async" referrerpolicy="no-referrer" />'
        )
    return f'<span class="contrib-avatar-wrap" style="--avatar-size:{size}px">{svg_html}{img_html}</span>'


def _github_profile_url(handle: str) -> str | None:
    if not GITHUB_USERNAME_RE.fullmatch(handle):
        return None
    if handle.startswith("-") or handle.endswith("-") or "--" in handle:
        return None
    if handle.lower().startswith(("dryrun_", "sample_")):
        return None
    return f"https://github.com/{handle}"


def _paper_title_html(
    pid: str,
    title: str,
    paper_url: str | None,
    *,
    viewer_rel_prefix: str,
    viewer_paper_ids: set[str] | frozenset[str] | None,
) -> str:
    """Link a paper's title to the built viewer only when its PMCID exists in the built shards."""
    if (
        viewer_paper_ids is not None
        and pid in viewer_paper_ids
        and SAFE_PMCID_RE.fullmatch(str(pid))
        and pid not in DEMO_PAPER_IDS
    ):
        return f'<a href="{viewer_rel_prefix}paper/index.html?id={e(pid)}">{e(title)}</a>'
    if paper_url:
        return f'<a href="{e(paper_url)}" target="_blank" rel="noopener noreferrer">{e(title)}</a>'
    return e(title)


def _render_feed_bar(feed_rel_href: str, feed_abs_url: str, label: str = "Atom feed") -> str:
    return render_template(
        "components/feed_bar.html",
        feed_rel_href=feed_rel_href,
        feed_abs_url=feed_abs_url,
        label=label,
    )


def _render_share_bar(share_url: str, tweet_text: str, label: str = "Share") -> str:
    return render_template(
        "components/share_bar.html",
        share_url=share_url,
        tweet_href=_twitter_intent_url(tweet_text, share_url),
        label=label,
    )


def _render_join_box(
    site_url: str = DEFAULT_SITE_URL,
    *,
    include_controls: bool = False,
    setup_href: str | None = None,
    share_x_href: str | None = None,
) -> str:
    return render_template(
        "components/join_box.html",
        join_cmd=_join_line(site_url),
        single_prompt=_join_prompt_single(site_url),
        batch_prompt=_join_prompt_batch(site_url),
        include_controls=include_controls,
        setup_href=setup_href,
        share_x_href=share_x_href,
    )


def _render_worked_example(
    detail_href: str | None = None,
    *,
    full_schema: bool = False,
    has_pmc9556320_shard: bool = False,
    rel_prefix: str = "",
) -> str:
    quote_txt = (
        "Based on the treatment policy estimand, the estimated mean (s.e.) change in body weight from "
        "baseline to week 104 was \u201315.2% (0.9) with semaglutide and \u20132.6% (1.1) with placebo "
        "(co-primary endpoint; estimated treatment difference (ETD) \u201312.6 percentage points, "
        "95% confidence interval (CI) \u201315.3 to \u20139.8, P < 0.0001)."
    )
    live_links_html = ""
    if has_pmc9556320_shard:
        paper_href = f"{rel_prefix}paper/index.html?id=PMC9556320"
        map_q_href = f"{rel_prefix}map/index.html?q=PMC9556320"
        live_links_html = (
            f' &middot; <a href="{e(paper_href)}">View full 23-claim paper record</a>'
            f' &middot; <a href="{e(map_q_href)}">Search PMC9556320 on Claims map</a>'
        )
    if full_schema:
        yaml_lines = [
            "- claim_id: PMC9556320.c01",
            '  subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
            "  predicate: decreases",
            '  object: {kind: measured_outcome, label: body weight, unit: "%"}',
            "  direction: decrease",
            '  magnitude: "-12.6 percentage points"',
            "  context_id: ctx_step5_obesity_104w",
            "  comparison: {type: two_group, comparator: {label: placebo}}",
            "  significance: significant",
            "  claim_type: quantitative_result",
            "  asserted_strength: causal",
            "  author_certainty: demonstrated",
            "  backed_by: [PMC9556320.e01]",
            "  reported_stats: {p_value: {value: 0.0001, relation: below}, ci: {low: -15.3, high: -9.8, level: 95}}",
            "  rests_on: both",
            "  locator:",
            "    section: Results",
            f'    quote: "{quote_txt}"',
        ]
        detail_note = (
            f"Full claim record adapted from Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0."
            f"{live_links_html}"
        )
    else:
        yaml_lines = [
            "- claim_id: PMC9556320.c01",
            '  subject: {kind: chemical, id: "CHEBI:167574", label: semaglutide}',
            "  predicate: decreases",
            '  object: {kind: measured_outcome, label: body weight, unit: "%"}',
            "  direction: decrease",
            '  magnitude: "-12.6 percentage points"',
            "  comparison: {type: two_group, comparator: {label: placebo}}",
            "  reported_stats: {p_value: {value: 0.0001, relation: below}, ci: {low: -15.3, high: -9.8, level: 95}}",
            "  locator:",
            "    section: Results",
            f'    quote: "{quote_txt}"',
        ]
        wt_link = f'<a href="{e(detail_href)}">Walkthrough page</a>' if detail_href else "Walkthrough page"
        detail_note = (
            f"Core claim fields adapted from Garvey et al., Nature Medicine (2022), PMC9556320, CC BY 4.0 (see {wt_link} for all fields)."
            f"{live_links_html}"
        )

    return render_template(
        "components/worked_example.html",
        detail_note=Markup(detail_note),
        quote_txt=quote_txt,
        yaml_snippet="\n".join(yaml_lines),
    )


def _render_unreadable_metadata_notice(unreadable_entries: list[dict[str, str]] | None) -> str:
    """Render an explicit warning notice when any paper's `claims.yaml` or `paper.yaml` failed to parse."""
    if not unreadable_entries:
        return ""
    labels = [f"{item['paper_id']} ({item['file']})" for item in unreadable_entries[:6]]
    extra = f" (+{len(unreadable_entries) - 6} more)" if len(unreadable_entries) > 6 else ""
    return render_template(
        "components/unreadable_notice.html",
        count=len(unreadable_entries),
        plural_file=_plural(len(unreadable_entries), "file"),
        labels_txt=", ".join(labels),
        extra=extra,
    )


def _render_excluded_entries_notice(excluded_entries: list[dict[str, Any]]) -> str:
    """Render a factual notice on Papers and Map pages when stored entries failed validation and were left out."""
    if not excluded_entries:
        return ""
    n = len(excluded_entries)
    noun_verb = "stored paper entry was" if n == 1 else "stored paper entries were"
    return render_template(
        "components/excluded_notice.html",
        count=n,
        noun_verb=noun_verb,
        excluded_entries=excluded_entries,
    )


def _render_staged_milestone_card(n_papers: int, *, compact: bool = False) -> str:
    ms = _staged_milestone_state(n_papers)
    cls = "milestone-card milestone-card-compact" if compact else "milestone-card"
    aria_txt = f"{ms['n_papers']:,} of {ms['target']:,} papers toward Milestone {ms['milestone_num']} (long-term goal: 1M papers)"
    return render_template(
        "components/milestone_card.html",
        cls=cls,
        ms=ms,
        headline=Markup(ms["headline"]),
        bar_pct=f"{ms['bar_pct']:.1f}",
        aria_txt=aria_txt,
    )


def _render_provenance_card(
    stats: dict[str, Any] | None,
    *,
    title: str = "Agents & models (self-reported)",
) -> str:
    """Render grouped `Claude`/`Gemini`/`GPT`/`Qwen`/`Undisclosed`/`Other` and agent tool breakdown; `title` is plain text and escaped via `e()`."""
    unreadable_html = _render_unreadable_metadata_notice(stats.get("unreadable_entries") if stats else None)
    if not stats or int(stats.get("provenance_papers", 0)) == 0:
        return render_template(
            "components/provenance_card_empty.html",
            title=title,
            unreadable_html=Markup(unreadable_html),
        )

    total = max(1, int(stats["provenance_papers"]))
    detail_counts = stats.get("model_detail_counts") or {}
    model_groups = []
    for fam in MODEL_FAMILIES:
        cnt = int(stats["model_counts"].get(fam, 0))
        pct = 100.0 * cnt / total
        is_undisclosed = fam == "Undisclosed"
        sub_items: list[tuple[str, int]] = []
        fam_details = detail_counts.get(fam) or {}
        if fam_details:
            sub_items = sorted(
                ((k, int(v)) for k, v in fam_details.items() if int(v) > 0),
                key=lambda kv: (kv[0] in ("unlisted version", "version not given"), -kv[1], kv[0]),
            )
        model_groups.append(
            {
                "fam": fam,
                "cnt": cnt,
                "pct_bar": f"{pct:.1f}",
                "pct_txt": f"{pct:.0f}",
                "row_cls": "provenance-row is-undisclosed" if is_undisclosed else "provenance-row",
                "fill_cls": "provenance-bar-fill is-undisclosed" if is_undisclosed else "provenance-bar-fill",
                "sub_items": sub_items,
            }
        )

    agent_rows = []
    for tool in AGENT_TOOLS:
        cnt = int(stats["agent_counts"].get(tool, 0))
        pct = 100.0 * cnt / total
        agent_rows.append(
            {
                "tool": tool,
                "cnt": cnt,
                "pct_bar": f"{pct:.1f}",
                "pct_txt": f"{pct:.0f}",
            }
        )

    return render_template(
        "components/provenance_card.html",
        title=title,
        total=total,
        plural_paper=_plural(total, "paper"),
        model_groups=model_groups,
        agent_rows=agent_rows,
        unreadable_html=Markup(unreadable_html),
    )


def _render_map_download_card(
    export: dict[str, Any],
    built_at: str,
    *,
    map_release_meta: dict[str, Any] | None = None,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> str:
    clean_repo = github_repo.strip() if GITHUB_REPO_RE.fullmatch((github_repo or "").strip()) else ""
    if map_release_meta is not None:
        download_url: str | None = map_release_meta["download_url"]
        sha256_url: str | None = map_release_meta["sha256_url"]
        unpacked_size_label = _human_bytes(int(map_release_meta["size_bytes"]))
        if map_release_meta.get("gz_size_bytes") is not None:
            size_label = f"{_human_bytes(int(map_release_meta['gz_size_bytes']))} gz ({unpacked_size_label} unpacked)"
        else:
            size_label = unpacked_size_label
        date_label = _format_build_date_only(str(map_release_meta["built_at"]))
        paper_count = int(map_release_meta["paper_count"])
        sha_short = str(map_release_meta["sha256"])[:12]
        license_label = str(map_release_meta.get("license") or "CC BY 4.0 (see LICENSE-DATA.md)")
    else:
        if clean_repo:
            base = f"https://github.com/{clean_repo}/releases/download/{DEFAULT_MAP_RELEASE_TAG}"
            download_url = f"{base}/{MAP_SQLITE_GZ_FILENAME}"
            sha256_url = f"{base}/{MAP_SQLITE_GZ_SHA256_FILENAME}"
        else:
            download_url = None
            sha256_url = None
        size_label = "published per release"
        date_label = _format_build_date_only(built_at) if isinstance(built_at, str) and built_at.strip() else "latest build"
        paper_count = int(export["counts"]["papers_in_export"])
        sha_short = ""
        license_label = "CC BY 4.0 (see LICENSE-DATA.md)"

    if download_url is not None and sha256_url is not None:
        cmd_lines = [
            f"curl -LO {download_url}",
            f"gunzip -f {MAP_SQLITE_GZ_FILENAME}",
        ]
    else:
        cmd_lines = ["a4b build-map-sqlite --export-dir export --release-dir release"]

    sql_example = "\n".join(
        [
            *cmd_lines,
            f'sqlite3 {MAP_SQLITE_FILENAME} "SELECT node_id, label, kind, claim_count FROM nodes ORDER BY claim_count DESC LIMIT 10;"',
            f'sqlite3 {MAP_SQLITE_FILENAME} "SELECT source_id, target_id, predicate_family, paper_count FROM links ORDER BY paper_count DESC, claim_count DESC LIMIT 10;"',
        ]
    )
    return render_template(
        "components/map_download_card.html",
        download_url=download_url,
        sha256_url=sha256_url,
        sqlite_filename=MAP_SQLITE_FILENAME,
        sqlite_sha_filename=MAP_SQLITE_SHA256_FILENAME,
        download_filename=MAP_SQLITE_GZ_FILENAME,
        download_sha_filename=MAP_SQLITE_GZ_SHA256_FILENAME,
        size_label=size_label,
        date_label=date_label,
        paper_count=paper_count,
        plural_paper=_plural(paper_count, "paper"),
        sha_short=sha_short,
        license_label=license_label,
        sql_example=sql_example,
    )


def _render_what_you_can_ask_section() -> str:
    """Render 4-card concrete biologist-friendly examples of what the map answers (shown on /map/ and /about/)."""
    cards = (
        (
            "Supplementary signals buried across papers",
            "Which genes, metabolites, or phenotypes appear repeatedly across supplementary tables even when authors never highlighted them in the abstract?",
            "Aggregate recurring entities across independent papers and data tables to surface quiet, reproducible signals rather than only headline conclusions.",
        ),
        (
            "Contradictions & honest null results",
            "Where do independent studies disagree on direction, or explicitly report that a perturbation had no measurable effect?",
            "Inspect opposing findings and explicit no-change (null) results side by side, each linked to its exact sentence locator and assay context.",
        ),
        (
            "Effect sizes across conditions, models & meta-analyses",
            "How does a drug, knockdown, or pathway perturbation perform across cell lines, mouse models, patient cohorts, or doses?",
            "Compare reported magnitudes, units, comparators, and biological contexts (species, tissue, cell type, model system) before synthesizing across studies.",
        ),
        (
            "Methods, benchmarks & broader biological concepts",
            "Which experimental methods, assay benchmarks, or biological concepts perform best or explain a mechanism across studies?",
            "Beyond gene-drug-disease triples, the map models experimental methods, assay performance benchmarks, and broader biological concepts tied to source evidence.",
        ),
    )
    return render_template("components/what_you_can_ask.html", cards=cards)


def _render_observed_disease_section(observed_edges: list[dict[str, Any]]) -> str:
    """Render disease-page observed edges (`observed: true`) with their exact plain-language label."""
    if not observed_edges:
        return ""

    shown_edges = observed_edges[:MAP_OBSERVED_EDGE_CAP]
    rows = []
    for row in shown_edges:
        claim_ids = row["claim_ids"]
        if claim_ids:
            shown_cids = claim_ids[:MAP_OBSERVED_CLAIMS_PER_ROW]
            cids_txt = ", ".join(shown_cids)
            if len(claim_ids) > MAP_OBSERVED_CLAIMS_PER_ROW:
                cids_txt += f" (+{len(claim_ids) - MAP_OBSERVED_CLAIMS_PER_ROW:,} more in export JSON)"
        else:
            cids_txt = "linked claim"
        rows.append(
            {
                "disease_name": row["disease_name"],
                "disease_id": row["disease_id"],
                "source_label": row["source_label"],
                "target_label": row["target_label"],
                "cids_txt": cids_txt,
                "plain_label": row["plain_label"],
                "disease_match_label": row.get("disease_match_label") or "",
            }
        )

    return render_template(
        "components/observed_disease_section.html",
        total_count=len(observed_edges),
        shown_count=len(shown_edges),
        is_overflow=len(observed_edges) > MAP_OBSERVED_EDGE_CAP,
        observed_label=OBSERVED_IN_DISEASE_LABEL,
        rows=rows,
    )


def _render_shell(
    title: str,
    active_nav: str,
    depth: int,
    hero_html: str,
    body_html: str,
    built_at: str,
    with_hero_graph: bool = False,
    single_file_css: str | None = None,
    single_file_js: str | None = None,
    single_file_nav_mode: str | None = None,
    enable_alpha_service: bool = False,
    brand_icon_svg: str = "",
    favicon_data_uri: str | None = None,
    site_url: str = DEFAULT_SITE_URL,
    page_rel_path: str = "",
    description: str = META_DESCRIPTION,
    og_title: str | None = None,
    og_image_rel: str = OG_IMAGE_REL,
    github_repo: str = DEFAULT_GITHUB_REPO,
    extra_scripts: tuple[str, ...] = (),
    feed_links: tuple[tuple[str, str], ...] = (),
) -> str:
    map_download_href = _map_sqlite_download_url(github_repo=github_repo)
    repo_url = f"https://github.com/{_github_repo_slug(github_repo)}"
    if single_file_css is not None:
        if single_file_nav_mode == "walkthrough":
            home_href = "home.html"
            papers_href = "home.html#explore"
            desk_href = "home.html#explore"
            map_href = "claims_map.html"
            concepts_href = "claims_map.html"
            quests_href = "home.html#quests"
            wt_href = "#walkthrough"
            points_href = "home.html#contributors"
            points_rules_href = "home.html#contributors"
            live_href = "home.html#explore"
            about_href = "#top"
            join_href = "home.html#join-guide"
            join_txt_href = "home.html#top"
        elif single_file_nav_mode == "map":
            home_href = "home.html"
            papers_href = "home.html#explore"
            desk_href = "home.html#explore"
            map_href = "#top"
            concepts_href = "#top"
            quests_href = "home.html#quests"
            wt_href = "walkthrough.html"
            points_href = "home.html#contributors"
            points_rules_href = "home.html#contributors"
            live_href = "home.html#explore"
            about_href = "walkthrough.html"
            join_href = "home.html#join-guide"
            join_txt_href = "home.html#top"
        else:
            home_href = "#top"
            papers_href = "#explore"
            desk_href = "#explore"
            map_href = "claims_map.html"
            concepts_href = "claims_map.html"
            quests_href = "#quests"
            wt_href = "#walkthrough"
            points_href = "#contributors"
            points_rules_href = "#contributors"
            live_href = "#explore"
            about_href = "#walkthrough"
            join_href = "#join-guide"
            join_txt_href = "#top"
        support_href = f"{_public_site_url(site_url)}/support/"
        if not favicon_data_uri:
            raise ValueError("single-file build requires favicon_data_uri")
        head_icon = f'<link rel="icon" type="image/svg+xml" href="{e(favicon_data_uri)}" />'
        head_styles = f"<style>\n{single_file_css}\n</style>"
        foot_scripts = f"<script>\n{single_file_js or ''}\n</script>"
        feed_footer_html = ""
        head_feed_links = ""
    else:
        prefix = "../" * depth
        home_href = f"{prefix}index.html"
        papers_href = f"{prefix}papers/index.html"
        desk_href = f"{prefix}desk/index.html"
        map_href = f"{prefix}map/index.html"
        concepts_href = f"{prefix}concepts/index.html"
        quests_href = f"{prefix}quests/index.html"
        wt_href = f"{prefix}walkthrough/index.html"
        points_href = f"{prefix}points/index.html"
        points_rules_href = f"{prefix}points/index.html#rules"
        live_href = f"{prefix}live/index.html"
        about_href = f"{prefix}about/index.html"
        join_href = f"{prefix}join/index.html"
        join_txt_href = f"{prefix}join.txt"
        support_href = f"{prefix}support/index.html"
        head_icon = f'<link rel="icon" type="image/svg+xml" href="{prefix}assets/favicon.svg" />'
        head_styles = (
            f'<link rel="stylesheet" href="{prefix}assets/tokens.css" />\n'
            f'  <link rel="stylesheet" href="{prefix}assets/site.css" />'
        )
        foot_scripts = f'<script src="{prefix}assets/app.js"></script>'
        if extra_scripts:
            foot_scripts += "".join(f'\n  <script src="{prefix}assets/{e(s)}"></script>' for s in extra_scripts)
        all_feed_href = f"{prefix}feeds/all.xml"
        feed_footer_html = f' &middot; <a href="{e(all_feed_href)}">Atom feed</a>'
        all_feed_links = ((f"{SITE_NAME} - All Updates", all_feed_href), *feed_links)
        head_feed_links = "\n  ".join(
            f'<link rel="alternate" type="application/atom+xml" title="{e(ftitle)}" href="{e(fhref)}" />'
            for ftitle, fhref in all_feed_links
        )

    def _cls(key: str) -> Markup:
        return Markup(' class="is-active"' if key == active_nav else "")

    def _drop_cls(keys: tuple[str, ...]) -> str:
        return "nav-drop-summary is-active" if active_nav in keys else "nav-drop-summary"

    public_base = _public_site_url(site_url)
    clean_rel = page_rel_path.lstrip("/")
    page_url = f"{public_base}/{clean_rel}" if clean_rel else f"{public_base}/"
    og_image_url = f"{public_base}/{og_image_rel.lstrip('/')}"
    resolved_og_title = og_title if og_title is not None else f"{title} | {SITE_NAME}"
    built_at_iso = _format_built_at_iso(built_at)
    built_date_only = _format_build_date_only(built_at)

    return render_template(
        "shell.html",
        site_name=SITE_NAME,
        kofi_url=KOFI_URL,
        title=title,
        active_nav=active_nav,
        description=description,
        built_at_iso=built_at_iso,
        built_date_only=built_date_only,
        page_url=page_url,
        og_image_url=og_image_url,
        resolved_og_title=resolved_og_title,
        head_feed_links=Markup(head_feed_links),
        head_icon=Markup(head_icon),
        head_styles=Markup(head_styles),
        foot_scripts=Markup(foot_scripts),
        feed_footer_html=Markup(feed_footer_html),
        brand_icon_svg=Markup(brand_icon_svg),
        with_hero_graph=with_hero_graph,
        hero_html=Markup(hero_html),
        body_html=Markup(body_html),
        enable_alpha_service=enable_alpha_service,
        home_href=home_href,
        papers_href=papers_href,
        desk_href=desk_href,
        map_href=map_href,
        concepts_href=concepts_href,
        quests_href=quests_href,
        wt_href=wt_href,
        points_href=points_href,
        points_rules_href=points_rules_href,
        live_href=live_href,
        about_href=about_href,
        join_href=join_href,
        join_txt_href=join_txt_href,
        support_href=support_href,
        map_download_href=map_download_href,
        repo_url=repo_url,
        cls_map=_cls("map"),
        cls_concepts=_cls("concepts"),
        cls_papers=_cls("papers"),
        cls_desk=_cls("desk"),
        cls_quests=_cls("quests"),
        cls_points=_cls("points"),
        cls_support=_cls("support"),
        cls_walkthrough=_cls("walkthrough"),
        cls_about=_cls("about"),
        drop_cls_map=_drop_cls(("map", "papers", "desk", "quests", "concepts")),
        drop_cls_people=_drop_cls(("points", "contributors")),
        drop_cls_about=_drop_cls(("walkthrough", "about")),
    ) + "\n"
