/**
 * Canonical model fuzzy matching & unified pricing tier catalog.
 * 1:1 TypeScript port of server/model_catalog.py.
 */

export interface ModelSpec {
  canonical_model: string;
  display_name: string;
  model_group: "gemini" | "claude_gpt_3p" | "other";
  price_tier: string;
  input_per_m: number;
  output_per_m: number;
  cache_read_per_m: number;
  cache_write_per_m: number;
}

export const CANONICAL_CATALOG: Record<string, ModelSpec> = {
  "gemini-4-neon": {
    canonical_model: "gemini-4-neon",
    display_name: "Gemini 4 Neon",
    model_group: "gemini",
    price_tier: "Gemini Pro ($3/$15)",
    input_per_m: 3.0,
    output_per_m: 15.0,
    cache_read_per_m: 0.15,
    cache_write_per_m: 0.0,
  },
  "gemini-4-carbon": {
    canonical_model: "gemini-4-carbon",
    display_name: "Gemini 4 Carbon",
    model_group: "gemini",
    price_tier: "Gemini Flagship ($4/$20)",
    input_per_m: 4.0,
    output_per_m: 20.0,
    cache_read_per_m: 0.2,
    cache_write_per_m: 0.0,
  },
  "gemini-4-argon": {
    canonical_model: "gemini-4-argon",
    display_name: "Gemini 4 Argon",
    model_group: "gemini",
    price_tier: "Gemini Flagship ($4/$20)",
    input_per_m: 4.0,
    output_per_m: 20.0,
    cache_read_per_m: 0.2,
    cache_write_per_m: 0.0,
  },
  "gemini-4-hydrogen": {
    canonical_model: "gemini-4-hydrogen",
    display_name: "Gemini 4 Hydrogen (Worker)",
    model_group: "gemini",
    price_tier: "Gemini Worker/Mid ($1.5/$7.5)",
    input_per_m: 1.5,
    output_per_m: 7.5,
    cache_read_per_m: 0.075,
    cache_write_per_m: 0.0,
  },
  "gemini-3.8-flash": {
    canonical_model: "gemini-3.8-flash",
    display_name: "Gemini 3.8 Flash",
    model_group: "gemini",
    price_tier: "Gemini Flash ($0.75/$3.75)",
    input_per_m: 0.75,
    output_per_m: 3.75,
    cache_read_per_m: 0.075,
    cache_write_per_m: 0.0,
  },
  "gemini-3.7-flash": {
    canonical_model: "gemini-3.7-flash",
    display_name: "Gemini 3.7 Flash",
    model_group: "gemini",
    price_tier: "Gemini Flash ($0.75/$3.75)",
    input_per_m: 0.75,
    output_per_m: 3.75,
    cache_read_per_m: 0.075,
    cache_write_per_m: 0.0,
  },
  "gemini-3.6-flash": {
    canonical_model: "gemini-3.6-flash",
    display_name: "Gemini 3.6 Flash",
    model_group: "gemini",
    price_tier: "Gemini Flash ($0.75/$3.75)",
    input_per_m: 0.75,
    output_per_m: 3.75,
    cache_read_per_m: 0.075,
    cache_write_per_m: 0.0,
  },
  "gemini-3.5-flash": {
    canonical_model: "gemini-3.5-flash",
    display_name: "Gemini 3.5 Flash",
    model_group: "gemini",
    price_tier: "Gemini Worker/Mid ($1.5/$9)",
    input_per_m: 1.5,
    output_per_m: 9.0,
    cache_read_per_m: 0.15,
    cache_write_per_m: 0.0,
  },
  "gemini-3.5-flash-lite": {
    canonical_model: "gemini-3.5-flash-lite",
    display_name: "Gemini 3.5 Flash Lite",
    model_group: "gemini",
    price_tier: "Gemini Flash-Lite ($0.3/$2.5)",
    input_per_m: 0.3,
    output_per_m: 2.5,
    cache_read_per_m: 0.03,
    cache_write_per_m: 0.0,
  },
  "gemini-3.1-pro": {
    canonical_model: "gemini-3.1-pro",
    display_name: "Gemini 3.1 Pro",
    model_group: "gemini",
    price_tier: "Gemini Pro ($2/$12)",
    input_per_m: 2.0,
    output_per_m: 12.0,
    cache_read_per_m: 0.2,
    cache_write_per_m: 0.0,
  },
  "gemini-3.1-flash-lite": {
    canonical_model: "gemini-3.1-flash-lite",
    display_name: "Gemini 3.1 Flash Lite",
    model_group: "gemini",
    price_tier: "Gemini Flash-Lite ($0.25/$1.5)",
    input_per_m: 0.25,
    output_per_m: 1.5,
    cache_read_per_m: 0.025,
    cache_write_per_m: 0.0,
  },
  "gemini-3-pro": {
    canonical_model: "gemini-3-pro",
    display_name: "Gemini 3 Pro",
    model_group: "gemini",
    price_tier: "Gemini Pro ($2/$12)",
    input_per_m: 2.0,
    output_per_m: 12.0,
    cache_read_per_m: 0.2,
    cache_write_per_m: 0.0,
  },
  "gemini-3-flash": {
    canonical_model: "gemini-3-flash",
    display_name: "Gemini 3 Flash",
    model_group: "gemini",
    price_tier: "Gemini Flash ($0.5/$3)",
    input_per_m: 0.5,
    output_per_m: 3.0,
    cache_read_per_m: 0.05,
    cache_write_per_m: 0.0,
  },
  "gemini-2.5-pro": {
    canonical_model: "gemini-2.5-pro",
    display_name: "Gemini 2.5 Pro",
    model_group: "gemini",
    price_tier: "Gemini Mid ($1.25/$10)",
    input_per_m: 1.25,
    output_per_m: 10.0,
    cache_read_per_m: 0.125,
    cache_write_per_m: 0.0,
  },
  "gemini-2.5-flash": {
    canonical_model: "gemini-2.5-flash",
    display_name: "Gemini 2.5 Flash",
    model_group: "gemini",
    price_tier: "Gemini Flash-Lite ($0.3/$2.5)",
    input_per_m: 0.3,
    output_per_m: 2.5,
    cache_read_per_m: 0.03,
    cache_write_per_m: 0.0,
  },
  "gemini-flash-generic": {
    canonical_model: "gemini-flash-generic",
    display_name: "Gemini Flash (Other)",
    model_group: "gemini",
    price_tier: "Gemini Flash ($0.75/$3.75)",
    input_per_m: 0.75,
    output_per_m: 3.75,
    cache_read_per_m: 0.075,
    cache_write_per_m: 0.0,
  },
  "claude-opus-5-5": {
    canonical_model: "claude-opus-5-5",
    display_name: "Claude Opus 5.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Opus ($4/$20)",
    input_per_m: 4.0,
    output_per_m: 20.0,
    cache_read_per_m: 0.2,
    cache_write_per_m: 5.0,
  },
  "claude-sonnet-5-5": {
    canonical_model: "claude-sonnet-5-5",
    display_name: "Claude Sonnet 5.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Sonnet ($2/$10)",
    input_per_m: 2.0,
    output_per_m: 10.0,
    cache_read_per_m: 0.1,
    cache_write_per_m: 2.5,
  },
  "claude-haiku-5-5": {
    canonical_model: "claude-haiku-5-5",
    display_name: "Claude Haiku 5.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Light ($0.1/$0.5)",
    input_per_m: 0.1,
    output_per_m: 0.5,
    cache_read_per_m: 0.01,
    cache_write_per_m: 0.125,
  },
  "claude-opus-5": {
    canonical_model: "claude-opus-5",
    display_name: "Claude Opus 5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Opus ($5/$25)",
    input_per_m: 5.0,
    output_per_m: 25.0,
    cache_read_per_m: 0.5,
    cache_write_per_m: 6.25,
  },
  "claude-sonnet-5": {
    canonical_model: "claude-sonnet-5",
    display_name: "Claude Sonnet 5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Sonnet ($2/$10)",
    input_per_m: 2.0,
    output_per_m: 10.0,
    cache_read_per_m: 0.2,
    cache_write_per_m: 2.5,
  },
  "claude-opus-4-6": {
    canonical_model: "claude-opus-4-6",
    display_name: "Claude Opus 4.6",
    model_group: "claude_gpt_3p",
    price_tier: "3P Opus ($5/$25)",
    input_per_m: 5.0,
    output_per_m: 25.0,
    cache_read_per_m: 0.5,
    cache_write_per_m: 6.25,
  },
  "claude-opus-4-5": {
    canonical_model: "claude-opus-4-5",
    display_name: "Claude Opus 4.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Opus ($5/$25)",
    input_per_m: 5.0,
    output_per_m: 25.0,
    cache_read_per_m: 0.5,
    cache_write_per_m: 6.25,
  },
  "claude-sonnet-4-6": {
    canonical_model: "claude-sonnet-4-6",
    display_name: "Claude Sonnet 4.6",
    model_group: "claude_gpt_3p",
    price_tier: "3P Sonnet ($3/$15)",
    input_per_m: 3.0,
    output_per_m: 15.0,
    cache_read_per_m: 0.3,
    cache_write_per_m: 3.75,
  },
  "claude-sonnet-4-5": {
    canonical_model: "claude-sonnet-4-5",
    display_name: "Claude Sonnet 4.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Sonnet ($3/$15)",
    input_per_m: 3.0,
    output_per_m: 15.0,
    cache_read_per_m: 0.3,
    cache_write_per_m: 3.75,
  },
  "claude-haiku-4-5": {
    canonical_model: "claude-haiku-4-5",
    display_name: "Claude Haiku 4.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Light ($1/$5)",
    input_per_m: 1.0,
    output_per_m: 5.0,
    cache_read_per_m: 0.1,
    cache_write_per_m: 1.25,
  },
  "gpt-oss-120b": {
    canonical_model: "gpt-oss-120b",
    display_name: "GPT-OSS 120B",
    model_group: "claude_gpt_3p",
    price_tier: "3P Light ($0.15/$0.6)",
    input_per_m: 0.15,
    output_per_m: 0.6,
    cache_read_per_m: 0.015,
    cache_write_per_m: 0.0,
  },
  "gpt-5.4": {
    canonical_model: "gpt-5.4",
    display_name: "GPT-5.4",
    model_group: "claude_gpt_3p",
    price_tier: "3P GPT ($2.5/$15)",
    input_per_m: 2.5,
    output_per_m: 15.0,
    cache_read_per_m: 0.25,
    cache_write_per_m: 0.0,
  },
  "gpt-5.5": {
    canonical_model: "gpt-5.5",
    display_name: "GPT-5.5",
    model_group: "claude_gpt_3p",
    price_tier: "3P Opus ($5/$30)",
    input_per_m: 5.0,
    output_per_m: 30.0,
    cache_read_per_m: 0.5,
    cache_write_per_m: 0.0,
  },
  "gpt-5.6": {
    canonical_model: "gpt-5.6",
    display_name: "GPT-5.6 Sol",
    model_group: "claude_gpt_3p",
    price_tier: "3P Opus ($4/$20)",
    input_per_m: 4.0,
    output_per_m: 20.0,
    cache_read_per_m: 0.4,
    cache_write_per_m: 0.0,
  },
};

const EFFORT_RE = /(?:-(?:xhigh|high|medium|low|minimal|tiered|thinking|orchestrator|preview|latest|n))+$/;
const DATE_RE = /-\d{8}$/;
const CLAUDE_VER_RE = /^claude-(opus|sonnet|haiku)-(\d+)[.-](\d+)/;
const GEMINI_FLASH_RE = /^gemini-(\d+(?:\.\d+)?)-flash(-lite)?/;
const GEMINI_PRO_RE = /^gemini-(\d+(?:\.\d+)?)-pro/;

function cleanSlug(raw: string): string {
  let s = (raw || "").trim();
  const slash = s.lastIndexOf("/");
  if (slash >= 0) s = s.slice(slash + 1);
  const colon = s.indexOf(":");
  if (colon >= 0) s = s.slice(0, colon);
  return s
    .toLowerCase()
    .replace(/ \(/g, "-")
    .replace(/\(/g, "-")
    .replace(/\)/g, "")
    .replace(/_/g, "-")
    .replace(/\s+/g, "-")
    .replace(/-+/g, "-")
    .replace(/^-|-$/g, "");
}

export function resolveModelSpec(rawModel: string, requestModel?: string | null): ModelSpec {
  let slug = cleanSlug(rawModel);
  const reqSlug = cleanSlug(requestModel || "");
  const combined = `${slug} ${reqSlug}`.trim();

  if (!slug || slug === "unknown") {
    if (reqSlug && reqSlug !== "unknown") {
      slug = reqSlug;
    } else {
      return {
        canonical_model: "unknown",
        display_name: "Unknown",
        model_group: "other",
        price_tier: "未匹配",
        input_per_m: 0,
        output_per_m: 0,
        cache_read_per_m: 0,
        cache_write_per_m: 0,
      };
    }
  }

  if (slug.includes("neon") || (slug.includes("orchestrator") && combined.includes("neon"))) {
    return CANONICAL_CATALOG["gemini-4-neon"];
  }
  if (
    slug.includes("carbon") ||
    slug === "gemini-pro-orchestrator" ||
    (slug.includes("orchestrator") && combined.includes("carbon"))
  ) {
    return CANONICAL_CATALOG["gemini-4-carbon"];
  }
  if (
    slug.includes("argon") ||
    slug.includes("g1-pro") ||
    (slug.includes("orchestrator") && combined.includes("argon"))
  ) {
    return CANONICAL_CATALOG["gemini-4-argon"];
  }
  if (slug.includes("hydrogen") || slug.includes("worker")) {
    return CANONICAL_CATALOG["gemini-4-hydrogen"];
  }
  if (slug.includes("orchestrator") || slug.includes("orchest")) {
    return CANONICAL_CATALOG["gemini-4-carbon"];
  }

  const mFlash = slug.match(GEMINI_FLASH_RE);
  if (mFlash) {
    const [, ver, lite = ""] = mFlash;
    const key = `gemini-${ver}-flash${lite}`;
    if (CANONICAL_CATALOG[key]) return CANONICAL_CATALOG[key];
    return lite
      ? {
          canonical_model: key,
          display_name: `Gemini ${ver} Flash Lite`,
          model_group: "gemini",
          price_tier: "Gemini Flash-Lite ($0.3/$2.5)",
          input_per_m: 0.3,
          output_per_m: 2.5,
          cache_read_per_m: 0.03,
          cache_write_per_m: 0,
        }
      : {
          canonical_model: key,
          display_name: `Gemini ${ver} Flash`,
          model_group: "gemini",
          price_tier: "Gemini Flash ($0.75/$3.75)",
          input_per_m: 0.75,
          output_per_m: 3.75,
          cache_read_per_m: 0.075,
          cache_write_per_m: 0,
        };
  }

  if (slug.startsWith("gemini-flash")) return CANONICAL_CATALOG["gemini-flash-generic"];

  const mPro = slug.match(GEMINI_PRO_RE);
  if (mPro) {
    const ver = mPro[1];
    const key = `gemini-${ver}-pro`;
    if (CANONICAL_CATALOG[key]) return CANONICAL_CATALOG[key];
    return {
      canonical_model: key,
      display_name: `Gemini ${ver} Pro`,
      model_group: "gemini",
      price_tier: "Gemini Pro ($2/$12)",
      input_per_m: 2.0,
      output_per_m: 12.0,
      cache_read_per_m: 0.2,
      cache_write_per_m: 0,
    };
  }

  if (slug.startsWith("claude-")) {
    const stripped = slug.replace(EFFORT_RE, "").replace(DATE_RE, "");
    const mCl = stripped.match(CLAUDE_VER_RE);
    if (mCl) {
      const [, fam, maj, minor] = mCl;
      const key = `claude-${fam}-${maj}-${minor}`;
      if (CANONICAL_CATALOG[key]) return CANONICAL_CATALOG[key];
      if (fam === "opus") {
        return {
          canonical_model: key,
          display_name: `Claude Opus ${maj}.${minor}`,
          model_group: "claude_gpt_3p",
          price_tier: "3P Opus ($5/$25)",
          input_per_m: 5.0,
          output_per_m: 25.0,
          cache_read_per_m: 0.5,
          cache_write_per_m: 6.25,
        };
      }
      if (fam === "sonnet") {
        return {
          canonical_model: key,
          display_name: `Claude Sonnet ${maj}.${minor}`,
          model_group: "claude_gpt_3p",
          price_tier: "3P Sonnet ($3/$15)",
          input_per_m: 3.0,
          output_per_m: 15.0,
          cache_read_per_m: 0.3,
          cache_write_per_m: 3.75,
        };
      }
      return {
        canonical_model: key,
        display_name: `Claude Haiku ${maj}.${minor}`,
        model_group: "claude_gpt_3p",
        price_tier: "3P Light ($1/$5)",
        input_per_m: 1.0,
        output_per_m: 5.0,
        cache_read_per_m: 0.1,
        cache_write_per_m: 1.25,
      };
    }
    const dotKey = stripped.replace(/\./g, "-");
    if (CANONICAL_CATALOG[dotKey]) return CANONICAL_CATALOG[dotKey];
    return {
      canonical_model: dotKey,
      display_name: dotKey,
      model_group: "claude_gpt_3p",
      price_tier: "3P Claude",
      input_per_m: 3.0,
      output_per_m: 15.0,
      cache_read_per_m: 0.3,
      cache_write_per_m: 3.75,
    };
  }

  if (/^(gpt-|o1|o3|o4|codex|chatgpt)/.test(slug)) {
    const stripped = slug.replace(EFFORT_RE, "").replace(DATE_RE, "");
    if (stripped.startsWith("gpt-oss-120b")) return CANONICAL_CATALOG["gpt-oss-120b"];
    for (const [k, spec] of Object.entries(CANONICAL_CATALOG)) {
      if (k.startsWith("gpt-") && (stripped === k || stripped.startsWith(`${k}-`))) {
        return spec;
      }
    }
    return {
      canonical_model: stripped,
      display_name: stripped.toUpperCase(),
      model_group: "claude_gpt_3p",
      price_tier: "3P GPT ($2/$10)",
      input_per_m: 2.0,
      output_per_m: 10.0,
      cache_read_per_m: 0.2,
      cache_write_per_m: 0,
    };
  }

  if (slug.startsWith("gemini") || slug.startsWith("gemma")) {
    const stripped = slug.replace(EFFORT_RE, "");
    return {
      canonical_model: stripped,
      display_name: stripped,
      model_group: "gemini",
      price_tier: "Gemini Other ($1/$5)",
      input_per_m: 1.0,
      output_per_m: 5.0,
      cache_read_per_m: 0.1,
      cache_write_per_m: 0,
    };
  }

  return {
    canonical_model: slug,
    display_name: rawModel || slug,
    model_group: "other",
    price_tier: "未匹配",
    input_per_m: 0,
    output_per_m: 0,
    cache_read_per_m: 0,
    cache_write_per_m: 0,
  };
}

export function estimateCostUsd(
  spec: ModelSpec,
  inputTokens: number,
  outputTokens: number,
  cacheReadTokens: number,
  cacheCreationTokens: number
): number {
  const cost =
    (Math.max(0, inputTokens) * spec.input_per_m +
      Math.max(0, outputTokens) * spec.output_per_m +
      Math.max(0, cacheReadTokens) * spec.cache_read_per_m +
      Math.max(0, cacheCreationTokens) * spec.cache_write_per_m) /
    1_000_000;
  return Math.round(cost * 1e8) / 1e8;
}
