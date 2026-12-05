#!/usr/bin/env python3
"""
Syncs local and third-party Markdown skills (/skills/**/*.md) into PostgreSQL agent_skills.
Normalizes external SKILL.md frontmatter (SpreadJam, Gooseworks, GitHub repos) and enforces
the 100% open-source tooling constraint.
"""

import os
import re
from pathlib import Path
import psycopg2

ROOT_DIR = Path(__file__).resolve().parent.parent
SKILLS_DIR = ROOT_DIR / "skills"

PAID_TOOL_PATTERN = re.compile(
    r"\b(ahrefs|semrush|moz\b|majestic|dataforseo|spyfu|surfer\s*seo|clearscope|frase)\b",
    re.IGNORECASE,
)

OPEN_SOURCE_OVERRIDE_NOTE = """

---
## Platform Runtime Override (100% Open-Source Stack)
- Paid SEO tools (Ahrefs, Semrush, DataForSEO, Moz, etc.) are NOT available in this environment.
- Replace any external paid-tool lookups mentioned above with first-party `site_brain_items`, Google Search Console (GSC), Google Analytics 4 (GA4), PageSpeed Insights v5, self-hosted `SearXNG`, Google Autocomplete/PAA, and `FreeCrawl` outputs.
- Never fabricate search volume, keyword difficulty, or backlink counts.
""".strip()


def slugify_skill_id(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", raw.strip().lower()).strip("_")
    if not cleaned.startswith("skill_"):
        cleaned = f"skill_{cleaned}"
    return cleaned


def infer_agent_step(text: str, filename: str) -> str:
    combined = f"{filename} {text[:600]}".lower()
    if any(k in combined for k in ("cluster", "keyword", "reverse-engineer", "reverse_engineer", "competitor", "serp", "research", "calendar")):
        return "research"
    if any(k in combined for k in ("audit", "cwv", "technical", "orphan", "crawl", "health")):
        return "audit"
    return "content"


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = re.match(r"^---\s*\n(.*?)\n---\s*\n(.*)$", text, re.DOTALL)
    if not match:
        return {}, text.strip()
    raw_meta, body = match.group(1), match.group(2).strip()
    meta: dict[str, str] = {}
    for line in raw_meta.splitlines():
        if ":" in line and not line.lstrip().startswith("#"):
            k, v = line.split(":", 1)
            meta[k.strip().lower()] = v.strip().strip('"').strip("'")
    return meta, body


def normalize_skill(path: Path) -> dict[str, object]:
    raw_text = path.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw_text)

    # Support native skill_id or third-party SKILL.md 'name' / 'title'
    raw_id = meta.get("skill_id") or meta.get("name") or meta.get("title")
    if not raw_id:
        raw_id = path.parent.name if path.name.lower() == "skill.md" else path.stem
    skill_id = slugify_skill_id(raw_id)

    agent_step = meta.get("agent_step") or infer_agent_step(body, path.name)
    language = meta.get("language", "all").lower()
    if language not in ("all", "en", "ar"):
        language = "all"

    asset_type = meta.get("asset_type", "all").lower()
    version = meta.get("version", "1.0.0")
    flag = meta.get("is_active", "true").lower()
    if flag not in ("true", "false", "yes", "no"):
        raise SystemExit(f"{path}: is_active must be true or false, got '{flag}'")
    is_active = flag in ("true", "yes")
    if agent_step not in ("research", "audit", "content"):
        raise SystemExit(f"{path}: unknown agent_step '{agent_step}'")

    # Lint for paid SEO tool references in imported third-party skills
    paid_hits = sorted({m.group(0) for m in PAID_TOOL_PATTERN.finditer(body)})
    if paid_hits:
        print(f"  [WARN] {path.relative_to(ROOT_DIR)} mentions paid tools ({', '.join(paid_hits)}) -> appending open-source override.")
        body = f"{body}\n\n{OPEN_SOURCE_OVERRIDE_NOTE}"

    return {
        "skill_id": skill_id,
        "agent_step": agent_step,
        "language": language,
        "asset_type": asset_type,
        "version": version,
        "instructions_md": body,
        "is_active": is_active,
    }


def main() -> None:
    if not SKILLS_DIR.exists():
        raise SystemExit(f"Skills directory not found: {SKILLS_DIR}")

    skill_files = sorted(
        p for p in SKILLS_DIR.rglob("*.md")
        if p.name.lower() != "readme.md"
    )
    if not skill_files:
        print("No Markdown skill files found in skills/.")
        return

    # Validate every file before touching the database
    skills: dict[str, tuple[Path, dict[str, object]]] = {}
    for path in skill_files:
        skill = normalize_skill(path)
        if skill["skill_id"] in skills:
            raise SystemExit(f"Duplicate skill_id {skill['skill_id']}: {skills[skill['skill_id']][0]} and {path}")
        skills[skill["skill_id"]] = (path, skill)

    conn = psycopg2.connect(
        host=os.getenv("POSTGRES_HOST", "localhost"),
        port=int(os.getenv("POSTGRES_PORT", "5432")),
        dbname=os.getenv("POSTGRES_DB", "seo_brain"),
        user=os.getenv("POSTGRES_USER", "seo_admin"),
        password=os.environ["POSTGRES_PASSWORD"],
    )

    with conn, conn.cursor() as cur:
        for _, skill in skills.values():
            cur.execute(
                """
                INSERT INTO agent_skills (
                    skill_id, agent_step, language, asset_type,
                    version, instructions_md, is_active, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, NOW())
                ON CONFLICT (skill_id) DO UPDATE SET
                    agent_step = EXCLUDED.agent_step,
                    language = EXCLUDED.language,
                    asset_type = EXCLUDED.asset_type,
                    version = EXCLUDED.version,
                    instructions_md = EXCLUDED.instructions_md,
                    is_active = EXCLUDED.is_active,
                    updated_at = NOW();
                """,
                (
                    skill["skill_id"],
                    skill["agent_step"],
                    skill["language"],
                    skill["asset_type"],
                    skill["version"],
                    skill["instructions_md"],
                    skill["is_active"],
                ),
            )
            print(
                f"Synced: {skill['skill_id']} "
                f"(v{skill['version']}, step={skill['agent_step']}, lang={skill['language']}, asset={skill['asset_type']})"
            )

        cur.execute(
            "UPDATE agent_skills SET is_active = FALSE, updated_at = NOW() "
            "WHERE is_active AND NOT (skill_id = ANY(%s));",
            (list(skills),),
        )
        print(f"Deactivated {cur.rowcount} skill(s) with no source file.")

    conn.close()


if __name__ == "__main__":
    main()