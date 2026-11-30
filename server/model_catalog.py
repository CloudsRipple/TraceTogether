"""Canonical model fuzzy matching & unified pricing tier engine for TraceTogether.

Solves messy Antigravity / CC Switch model naming:
- Orchestrator modes (`Orchestrator (Carbon)`, `orchestrator-argon`, `gemini-pro-orchestrator-neon`,
  `Gemini 4 Hydrogen (Orchestrator)`, etc.) -> normalized to their underlying canonical model.
- Worker aliases (`gemini-flash-worker-agy`, `*worker*`) -> default to `gemini-4-hydrogen`.
- Effort / tiered / date / thinking suffixes (`-high`, `-xhigh`, `-medium`, `-low`, `-tiered`,
  `-thinking`, `-n`, `5.5` vs `5-5`) -> merged cleanly into one canonical model.
- Unified pricing tiers (fixes CC Switch missing prices like `orchestrator-argon`/`gemini-3.8-flash-n`
  and fixes the 10x cache-read bug on `gemini-4-hydrogen-orchestrator`).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, Optional, Tuple


@dataclass(frozen=True)
class ModelSpec:
    canonical_model: str
    display_name: str
    model_group: str  # 'gemini' | 'claude_gpt_3p' | 'other'
    price_tier: str   # e.g. 'Gemini Pro-Top', 'Gemini Pro', 'Gemini Worker/Mid', 'Gemini Flash', '3P Opus', '3P Sonnet', '3P Other'
    input_per_m: float
    output_per_m: float
    cache_read_per_m: float
    cache_write_per_m: float = 0.0


# Unified pricing table ($ per 1M tokens) calibrated against CC Switch model_pricing
# with bug fixes (e.g. gemini-4-hydrogen cache_read = 0.075, NOT 0.75).
CANONICAL_CATALOG: Dict[str, ModelSpec] = {
    # --- Gemini 4 Family (Standard non-introductory API rates) ---
    "gemini-4-carbon": ModelSpec(
        "gemini-4-carbon", "Gemini 4 Carbon", "gemini", "Gemini Flagship ($4/$20)",
        4.00, 20.00, 0.20, 0.0,
    ),
    "gemini-4-argon": ModelSpec(
        "gemini-4-argon", "Gemini 4 Argon", "gemini", "Gemini Flagship ($4/$20)",
        4.00, 20.00, 0.20, 0.0,
    ),
    "gemini-4-neon": ModelSpec(
        "gemini-4-neon", "Gemini 4 Neon", "gemini", "Gemini Pro ($3/$15)",
        3.00, 15.00, 0.15, 0.0,
    ),
    "gemini-4-hydrogen": ModelSpec(
        "gemini-4-hydrogen", "Gemini 4 Hydrogen (Worker)", "gemini", "Gemini Worker/Mid ($1.5/$7.5)",
        1.50, 7.50, 0.075, 0.0,
    ),
    # --- Gemini 3.x / 2.x Flash & Pro ---
    "gemini-3.8-flash": ModelSpec(
        "gemini-3.8-flash", "Gemini 3.8 Flash", "gemini", "Gemini Flash ($0.75/$3.75)",
        0.75, 3.75, 0.075, 0.0,
    ),
    "gemini-3.7-flash": ModelSpec(
        "gemini-3.7-flash", "Gemini 3.7 Flash", "gemini", "Gemini Flash ($0.75/$3.75)",
        0.75, 3.75, 0.075, 0.0,
    ),
    "gemini-3.6-flash": ModelSpec(
        "gemini-3.6-flash", "Gemini 3.6 Flash", "gemini", "Gemini Flash ($0.75/$3.75)",
        0.75, 3.75, 0.075, 0.0,
    ),
    "gemini-3.5-flash": ModelSpec(
        "gemini-3.5-flash", "Gemini 3.5 Flash", "gemini", "Gemini Worker/Mid ($1.5/$9)",
        1.50, 9.00, 0.15, 0.0,
    ),
    "gemini-3.5-flash-lite": ModelSpec(
        "gemini-3.5-flash-lite", "Gemini 3.5 Flash Lite", "gemini", "Gemini Flash-Lite ($0.3/$2.5)",
        0.30, 2.50, 0.03, 0.0,
    ),
    "gemini-3.1-pro": ModelSpec(
        "gemini-3.1-pro", "Gemini 3.1 Pro", "gemini", "Gemini Pro ($2/$12)",
        2.00, 12.00, 0.20, 0.0,
    ),
    "gemini-3.1-flash-lite": ModelSpec(
        "gemini-3.1-flash-lite", "Gemini 3.1 Flash Lite", "gemini", "Gemini Flash-Lite ($0.25/$1.5)",
        0.25, 1.50, 0.025, 0.0,
    ),
    "gemini-3-pro": ModelSpec(
        "gemini-3-pro", "Gemini 3 Pro", "gemini", "Gemini Pro ($2/$12)",
        2.00, 12.00, 0.20, 0.0,
    ),
    "gemini-3-flash": ModelSpec(
        "gemini-3-flash", "Gemini 3 Flash", "gemini", "Gemini Flash ($0.5/$3)",
        0.50, 3.00, 0.05, 0.0,
    ),
    "gemini-2.5-pro": ModelSpec(
        "gemini-2.5-pro", "Gemini 2.5 Pro", "gemini", "Gemini Mid ($1.25/$10)",
        1.25, 10.00, 0.125, 0.0,
    ),
    "gemini-2.5-flash": ModelSpec(
        "gemini-2.5-flash", "Gemini 2.5 Flash", "gemini", "Gemini Flash-Lite ($0.3/$2.5)",
        0.30, 2.50, 0.03, 0.0,
    ),
    "gemini-flash-generic": ModelSpec(
        "gemini-flash-generic", "Gemini Flash (Other)", "gemini", "Gemini Flash ($0.75/$3.75)",
        0.75, 3.75, 0.075, 0.0,
    ),
    # --- Claude (3P) ---
    "claude-opus-5-5": ModelSpec(
        "claude-opus-5-5", "Claude Opus 5.5", "claude_gpt_3p", "3P Opus ($4/$20)",
        4.00, 20.00, 0.20, 5.00,
    ),
    "claude-sonnet-5-5": ModelSpec(
        "claude-sonnet-5-5", "Claude Sonnet 5.5", "claude_gpt_3p", "3P Sonnet ($2/$10)",
        2.00, 10.00, 0.10, 2.50,
    ),
    "claude-haiku-5-5": ModelSpec(
        "claude-haiku-5-5", "Claude Haiku 5.5", "claude_gpt_3p", "3P Light ($0.1/$0.5)",
        0.10, 0.50, 0.01, 0.125,
    ),
    "claude-opus-5": ModelSpec(
        "claude-opus-5", "Claude Opus 5", "claude_gpt_3p", "3P Opus ($5/$25)",
        5.00, 25.00, 0.50, 6.25,
    ),
    "claude-sonnet-5": ModelSpec(
        "claude-sonnet-5", "Claude Sonnet 5", "claude_gpt_3p", "3P Sonnet ($2/$10)",
        2.00, 10.00, 0.20, 2.50,
    ),
    "claude-opus-4-6": ModelSpec(
        "claude-opus-4-6", "Claude Opus 4.6", "claude_gpt_3p", "3P Opus ($5/$25)",
        5.00, 25.00, 0.50, 6.25,
    ),
    "claude-opus-4-5": ModelSpec(
        "claude-opus-4-5", "Claude Opus 4.5", "claude_gpt_3p", "3P Opus ($5/$25)",
        5.00, 25.00, 0.50, 6.25,
    ),
    "claude-sonnet-4-6": ModelSpec(
        "claude-sonnet-4-6", "Claude Sonnet 4.6", "claude_gpt_3p", "3P Sonnet ($3/$15)",
        3.00, 15.00, 0.30, 3.75,
    ),
    "claude-sonnet-4-5": ModelSpec(
        "claude-sonnet-4-5", "Claude Sonnet 4.5", "claude_gpt_3p", "3P Sonnet ($3/$15)",
        3.00, 15.00, 0.30, 3.75,
    ),
    "claude-haiku-4-5": ModelSpec(
        "claude-haiku-4-5", "Claude Haiku 4.5", "claude_gpt_3p", "3P Light ($1/$5)",
        1.00, 5.00, 0.10, 1.25,
    ),
    # --- GPT / OpenAI (3P) ---
    "gpt-oss-120b": ModelSpec(
        "gpt-oss-120b", "GPT-OSS 120B", "claude_gpt_3p", "3P Light ($0.15/$0.6)",
        0.15, 0.60, 0.015, 0.0,
    ),
    "gpt-5.4": ModelSpec(
        "gpt-5.4", "GPT-5.4", "claude_gpt_3p", "3P GPT ($2.5/$15)",
        2.50, 15.00, 0.25, 0.0,
    ),
    "gpt-5.5": ModelSpec(
        "gpt-5.5", "GPT-5.5", "claude_gpt_3p", "3P Opus ($5/$30)",
        5.00, 30.00, 0.50, 0.0,
    ),
    "gpt-5.6": ModelSpec(
        "gpt-5.6", "GPT-5.6 Sol", "claude_gpt_3p", "3P Opus ($4/$20)",
        4.00, 20.00, 0.40, 0.0,
    ),
}

_EFFORT_SUFFIX_RE = re.compile(
    r"(?:-(?:xhigh|high|medium|low|minimal|tiered|thinking|orchestrator|preview|latest|n))+$"
)
_DATE_SUFFIX_RE = re.compile(r"-\d{8}$")
_CLAUDE_VER_RE = re.compile(r"^claude-(opus|sonnet|haiku)-(\d+)[.-](\d+)")
_GEMINI_FLASH_VER_RE = re.compile(r"^gemini-(\d+(?:\.\d+)?)-flash(-lite)?")
_GEMINI_PRO_VER_RE = re.compile(r"^gemini-(\d+(?:\.\d+)?)-pro")


def _clean_slug(raw: str) -> str:
    s = (raw or "").strip()
    if "/" in s:
        s = s.rsplit("/", 1)[-1]
    if ":" in s:
        s = s.split(":", 1)[0]
    s = s.lower().replace(" (", "-").replace("(", "-").replace(")", "").replace("_", "-")
    s = re.sub(r"\s+", "-", s)
    s = re.sub(r"-+", "-", s).strip("-")
    return s


def resolve_model_spec(
    raw_model: str,
    request_model: Optional[str] = None,
    worker_default: str = "gemini-4-hydrogen",
) -> ModelSpec:
    """Fuzzy-match messy Antigravity / CC Switch model names into a clean canonical ModelSpec."""
    slug = _clean_slug(raw_model)
    req_slug = _clean_slug(request_model or "")
    combined = f"{slug} {req_slug}".strip()

    if not slug or slug == "unknown":
        if req_slug and req_slug != "unknown":
            slug = req_slug
        else:
            return ModelSpec("unknown", "Unknown", "other", "未匹配", 0.0, 0.0, 0.0, 0.0)

    # 1. Exact keyword fuzzy matching for Gemini 4 codenames & Orchestrator / Worker modes
    # Check specific codenames first (handles `Orchestrator (Carbon)`, `orchestrator-argon`,
    # `gemini-pro-orchestrator-neon`, `Gemini 4 Hydrogen (Orchestrator)`, `gemini-4-hydrogen-tiered-high`, etc.)
    if "neon" in slug or ("orchestrator" in slug and "neon" in combined):
        return CANONICAL_CATALOG["gemini-4-neon"]
    if "carbon" in slug or slug == "gemini-pro-orchestrator" or ("orchestrator" in slug and "carbon" in combined):
        return CANONICAL_CATALOG["gemini-4-carbon"]
    if "argon" in slug or "g1-pro" in slug or ("orchestrator" in slug and "argon" in combined):
        return CANONICAL_CATALOG["gemini-4-argon"]
    if "hydrogen" in slug or "worker" in slug:
        return CANONICAL_CATALOG.get(worker_default, CANONICAL_CATALOG["gemini-4-hydrogen"])

    # Bare "orchestrator" without codename defaults to Carbon (Gemini Pro Orchestrator)
    if "orchestrator" in slug or "orchest" in slug:
        return CANONICAL_CATALOG["gemini-4-carbon"]

    # 2. Gemini Flash / Pro versions (handles `gemini-3.8-flash-tiered`, `gemini-3.8-flash-n`, `gemini-3.8-flash-high`, etc.)
    m_flash = _GEMINI_FLASH_VER_RE.match(slug)
    if m_flash:
        ver, lite = m_flash.group(1), m_flash.group(2) or ""
        key = f"gemini-{ver}-flash{lite}"
        if key in CANONICAL_CATALOG:
            return CANONICAL_CATALOG[key]
        # Fallback for any newer/older Flash model
        if lite:
            return ModelSpec(
                key, f"Gemini {ver} Flash Lite", "gemini", "Gemini Flash-Lite ($0.3/$2.5)",
                0.30, 2.50, 0.03, 0.0,
            )
        return ModelSpec(
            key, f"Gemini {ver} Flash", "gemini", "Gemini Flash ($0.75/$3.75)",
            0.75, 3.75, 0.075, 0.0,
        )

    if slug.startswith("gemini-flash"):
        return CANONICAL_CATALOG["gemini-flash-generic"]

    m_pro = _GEMINI_PRO_VER_RE.match(slug)
    if m_pro:
        ver = m_pro.group(1)
        key = f"gemini-{ver}-pro"
        if key in CANONICAL_CATALOG:
            return CANONICAL_CATALOG[key]
        return ModelSpec(
            key, f"Gemini {ver} Pro", "gemini", "Gemini Pro ($2/$12)",
            2.00, 12.00, 0.20, 0.0,
        )

    # 3. Claude models (merges `5.5` and `5-5`, strips `-high/-medium/-low/-thinking/-YYYYMMDD`)
    if slug.startswith("claude-"):
        stripped = _DATE_SUFFIX_RE.sub("", _EFFORT_SUFFIX_RE.sub("", slug))
        m_cl = _CLAUDE_VER_RE.match(stripped)
        if m_cl:
            fam, maj, minor = m_cl.group(1), m_cl.group(2), m_cl.group(3)
            key = f"claude-{fam}-{maj}-{minor}"
            if key in CANONICAL_CATALOG:
                return CANONICAL_CATALOG[key]
            # Reasonable tier fallback by Claude family
            if fam == "opus":
                return ModelSpec(key, f"Claude Opus {maj}.{minor}", "claude_gpt_3p", "3P Opus ($5/$25)", 5.0, 25.0, 0.50, 6.25)
            if fam == "sonnet":
                return ModelSpec(key, f"Claude Sonnet {maj}.{minor}", "claude_gpt_3p", "3P Sonnet ($3/$15)", 3.0, 15.0, 0.30, 3.75)
            return ModelSpec(key, f"Claude Haiku {maj}.{minor}", "claude_gpt_3p", "3P Light ($1/$5)", 1.0, 5.0, 0.10, 1.25)
        stripped_dot = stripped.replace(".", "-")
        if stripped_dot in CANONICAL_CATALOG:
            return CANONICAL_CATALOG[stripped_dot]
        return ModelSpec(stripped_dot, stripped_dot, "claude_gpt_3p", "3P Claude", 3.0, 15.0, 0.30, 3.75)

    # 4. GPT / OpenAI / Codex models
    if slug.startswith(("gpt-", "o1", "o3", "o4", "codex", "chatgpt")):
        stripped = _DATE_SUFFIX_RE.sub("", _EFFORT_SUFFIX_RE.sub("", slug))
        if stripped.startswith("gpt-oss-120b"):
            return CANONICAL_CATALOG["gpt-oss-120b"]
        for key, spec in CANONICAL_CATALOG.items():
            if key.startswith("gpt-") and (stripped == key or stripped.startswith(key + "-")):
                return spec
        return ModelSpec(stripped, stripped.upper(), "claude_gpt_3p", "3P GPT ($2/$10)", 2.0, 10.0, 0.20, 0.0)

    # 5. Generic Gemini fallback
    if slug.startswith(("gemini", "gemma")):
        stripped = _EFFORT_SUFFIX_RE.sub("", slug)
        return ModelSpec(stripped, stripped, "gemini", "Gemini Other ($1/$5)", 1.0, 5.0, 0.10, 0.0)

    return ModelSpec(slug, raw_model or slug, "other", "未匹配", 0.0, 0.0, 0.0, 0.0)


def estimate_cost_usd(
    spec: ModelSpec,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int,
    cache_creation_tokens: int,
) -> float:
    """Compute unified USD cost from fresh input + output + cache tokens."""
    cost = (
        (max(0, input_tokens) * spec.input_per_m)
        + (max(0, output_tokens) * spec.output_per_m)
        + (max(0, cache_read_tokens) * spec.cache_read_per_m)
        + (max(0, cache_creation_tokens) * spec.cache_write_per_m)
    ) / 1_000_000.0
    return round(cost, 8)


def list_catalog_tiers() -> list:
    return [
        {
            "canonical_model": s.canonical_model,
            "display_name": s.display_name,
            "model_group": s.model_group,
            "price_tier": s.price_tier,
            "input_per_m": s.input_per_m,
            "output_per_m": s.output_per_m,
            "cache_read_per_m": s.cache_read_per_m,
        }
        for s in CANONICAL_CATALOG.values()
    ]
