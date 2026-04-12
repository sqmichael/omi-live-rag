#!/usr/bin/env python3
"""
Export Temporal CRM contacts → FAISS personal index.

Reads TCRM profiles, analysis JSONL, enrichment data, and the identity
crosswalk to build a personal FAISS index for Omi's context layer.

Uses Qwen3-Embedding-0.6B (1024-dim), same as SQ FAISS indices.

Output:
  - ~/omi-live-rag/data/faiss_personal.index
  - ~/omi-live-rag/data/personal_metadata.json
  - ~/omi-live-rag/data/personal_vector_map.json

Usage:
    python export_personal.py                  # full build
    python export_personal.py --skip-llm       # skip LLM question generation
    python export_personal.py --dry-run        # load data only, don't build index
"""

import argparse
import json
import logging
import os
import re
import time
import urllib.request
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

# --- Paths ---
TCRM_DIR = Path.home() / ".openclaw/workspace-personal/temporal-crm"
PROFILES_DIR = TCRM_DIR / "data" / "profiles"
ANALYSIS_DIR = TCRM_DIR / "data" / "analysis"
ENRICHMENT_DIR = TCRM_DIR / "data" / "enrichment"
DEFAULT_OUTPUT_DIR = os.path.expanduser("~/omi-live-rag/data/personal")
DEFAULT_MODEL_PATH = os.environ.get("OMI_MODEL_PATH", "Qwen/Qwen3-Embedding-0.6B")
OLLAMA_URL = os.environ.get("OMI_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OMI_OLLAMA_MODEL", "gemma4:e2b")

# Slug validation — only allow safe characters for filesystem path construction
SLUG_PATTERN = re.compile(r"^[a-zA-Z0-9_\-]{1,100}$")

# Contacts to skip — not real people
SKIP_SLUGS = {"unknown", "b", "j", "uz", "asme_member_relations"}

# Crosswalk DB — reads personal.identity_crosswalk for boardy_person_id mapping
PERSONAL_DB_URL = os.environ.get("PERSONAL_DATABASE_URL")


def load_crosswalk() -> dict[str, str]:
    """Load crosswalk mapping: TCRM contact_id → boardy_person_id UUID string."""
    if not PERSONAL_DB_URL:
        log.warning("PERSONAL_DATABASE_URL not set — personal index will lack boardy IDs")
        return {}
    try:
        import psycopg2
        import psycopg2.extras

        conn = psycopg2.connect(PERSONAL_DB_URL)
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            cur.execute(
                "SELECT temporal_crm_contact_id, boardy_person_id FROM personal.identity_crosswalk"
            )
            rows = cur.fetchall()
        conn.close()
        mapping = {r["temporal_crm_contact_id"]: str(r["boardy_person_id"]) for r in rows}
        log.info("Loaded %d crosswalk entries", len(mapping))
        return mapping
    except Exception as e:
        log.warning("Could not load crosswalk (personal index will lack boardy IDs): %s", e)
        return {}


def extract_name_from_profile(profile_path: Path) -> str | None:
    """Extract name from the first '# name' line of a TCRM profile .md file."""
    try:
        with open(profile_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("# "):
                    return line[2:].strip()
    except OSError:
        pass
    return None


def extract_role_from_profile(profile_path: Path) -> str:
    """Extract role from **Role:** line in profile .md."""
    try:
        with open(profile_path) as f:
            for line in f:
                if line.startswith("**Role:**"):
                    role = line.replace("**Role:**", "").strip()
                    return role if role else ""
    except OSError:
        pass
    return ""


def extract_summary_from_profile(profile_path: Path) -> str:
    """Extract the Summary section content."""
    try:
        with open(profile_path) as f:
            content = f.read()
        m = re.search(r"## Summary\s*\n(.*?)(?=\n## |\Z)", content, re.DOTALL)
        if m:
            return m.group(1).strip()
    except OSError:
        pass
    return ""


def load_analysis_profile(slug: str) -> dict:
    """Load the profile analysis JSONL for a contact."""
    # Try both linkedin: prefixed and plain slug
    for prefix in [f"linkedin:{slug}", slug]:
        path = ANALYSIS_DIR / f"{prefix}_profile.jsonl"
        if path.is_file():
            try:
                with open(path) as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            return json.loads(line)
            except (json.JSONDecodeError, OSError):
                pass
    return {}


def load_analysis_relationship(slug: str) -> dict:
    """Load the relationship analysis JSONL."""
    for prefix in [f"linkedin:{slug}", slug]:
        path = ANALYSIS_DIR / f"{prefix}_relationship.jsonl"
        if path.is_file():
            try:
                with open(path) as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            return json.loads(line)
            except (json.JSONDecodeError, OSError):
                pass
    return {}


def load_enrichment(slug: str) -> dict:
    """Load LinkedIn enrichment JSON."""
    path = ENRICHMENT_DIR / f"{slug}.json"
    if path.is_file():
        try:
            with open(path) as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def load_tcrm_contacts() -> list[dict]:
    """Load all TCRM contacts with their full data."""
    contacts = []
    if not PROFILES_DIR.is_dir():
        log.error("TCRM profiles directory not found: %s", PROFILES_DIR)
        return contacts

    for md_file in sorted(PROFILES_DIR.glob("*.md")):
        slug = md_file.stem
        if slug in SKIP_SLUGS:
            continue
        if re.match(r"^\d+", slug):
            continue
        if not SLUG_PATTERN.match(slug):
            log.warning("Skipping unsafe slug: %r", slug)
            continue

        name = extract_name_from_profile(md_file)
        if not name or len(name) < 2:
            continue

        role = extract_role_from_profile(md_file)
        summary = extract_summary_from_profile(md_file)
        analysis_profile = load_analysis_profile(slug)
        relationship = load_analysis_relationship(slug)
        enrichment = load_enrichment(slug)

        contacts.append({
            "contact_id": slug,
            "name": name,
            "role": role,
            "summary": summary,
            "discussion_topics": analysis_profile.get("discussion_topics", []),
            "collaboration_areas": analysis_profile.get("collaboration_areas", []),
            "relationship_type": analysis_profile.get("relationship_type", ""),
            "warmth_level": analysis_profile.get("warmth_level", ""),
            "observations": [
                obs.get("fact", "") for obs in relationship.get("observations", [])
            ],
            "enrichment_headline": enrichment.get("headline", ""),
            "enrichment_company": (
                enrichment.get("experiences", [{}])[0].get("company", "")
                if enrichment.get("experiences")
                else ""
            ),
            "enrichment_skills": [
                s.get("name", s) if isinstance(s, dict) else s
                for s in enrichment.get("skills", [])
            ][:10],
        })

    log.info("Loaded %d TCRM contacts from %s", len(contacts), PROFILES_DIR)
    return contacts


def profile_to_text(contact: dict) -> str:
    """Create searchable profile text from TCRM contact data."""
    parts = [contact["name"]]

    if contact["role"]:
        parts.append(f"— {contact['role']}")
    elif contact["enrichment_headline"]:
        parts.append(f"— {contact['enrichment_headline']}")

    if contact["enrichment_company"]:
        parts.append(f"at {contact['enrichment_company']}")

    if contact["relationship_type"]:
        parts.append(f". Relationship: {contact['relationship_type']}")

    if contact["discussion_topics"]:
        parts.append(f". Discussed: {', '.join(contact['discussion_topics'][:6])}")

    if contact["collaboration_areas"]:
        parts.append(f". Collaborating on: {', '.join(contact['collaboration_areas'][:3])}")

    if contact["enrichment_skills"]:
        parts.append(f". Skills: {', '.join(contact['enrichment_skills'][:6])}")

    return " ".join(parts)


def generate_triplets(contact: dict) -> list[str]:
    """Create short fact strings for multi-vector embedding."""
    triplets = []
    name = contact["name"]

    if contact["role"]:
        triplets.append(f"{name} is {contact['role']}")
    if contact["enrichment_company"]:
        triplets.append(f"{name} works at {contact['enrichment_company']}")
    if contact["relationship_type"]:
        triplets.append(f"{name} is a {contact['relationship_type']}")
    for topic in contact["discussion_topics"][:4]:
        triplets.append(f"Discussed {topic} with {name}")
    for area in contact["collaboration_areas"][:3]:
        triplets.append(f"{name} collaborates on {area}")
    for skill in contact["enrichment_skills"][:4]:
        triplets.append(f"{name} has expertise in {skill}")
    for obs in contact["observations"][:3]:
        if obs:
            triplets.append(obs)

    return triplets


def llm_generate(prompt: str) -> str:
    """Call local LLM via OpenAI-compatible endpoint."""
    data = json.dumps({
        "model": OLLAMA_MODEL,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": False,
        "options": {"temperature": 0},
    }).encode()
    req = urllib.request.Request(
        f"{OLLAMA_URL}/api/chat",
        data=data,
        headers={"Content-Type": "application/json"},
    )
    try:
        resp = urllib.request.urlopen(req, timeout=30)
        data = json.loads(resp.read())
        if "choices" in data:
            return data["choices"][0]["message"]["content"].strip()
        return data["message"]["content"].strip()
    except Exception as e:
        log.warning("LLM call failed: %s", e)
        return ""


def generate_search_questions(profile_text: str) -> list[str]:
    """Generate conversational search queries for a personal contact."""
    result = llm_generate(
        "Someone is about to meet this person in real life. "
        "What 3 things might they mention or ask about? "
        "Return ONLY the phrases, one per line, no numbering.\n\n"
        f"Contact: {profile_text[:500]}"
    )
    questions = [q.strip().lstrip("0123456789.-) ") for q in result.split("\n") if q.strip()]
    return [q for q in questions if len(q) > 10][:5]


def build_personal_index(
    contacts: list[dict],
    crosswalk: dict[str, str],
    model_path: str,
    output_dir: str,
    skip_llm: bool = False,
):
    """Build FAISS personal index from TCRM contacts."""
    import faiss
    import numpy as np

    t0 = time.time()

    log.info("Loading Qwen3 model from %s", model_path)
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_path)
    log.info("Model loaded on %s", model.device)

    all_search_entries = []
    people_store = []

    log.info("Generating search entries for %d contacts...", len(contacts))

    for i, contact in enumerate(contacts):
        person_meta = {
            "id": len(people_store),
            "temporal_crm_contact_id": contact["contact_id"],
            "boardy_person_id": crosswalk.get(contact["contact_id"]),
            "name": contact["name"],
            "role": contact["role"] or contact["enrichment_headline"],
            "relationship_type": contact["relationship_type"],
            "discussion_topics": contact["discussion_topics"][:6],
            "collaboration_areas": contact["collaboration_areas"][:3],
        }
        people_store.append(person_meta)
        person_idx = person_meta["id"]

        # Strategy 1: Full profile text
        profile_text = profile_to_text(contact)
        all_search_entries.append({
            "text": profile_text,
            "person_idx": person_idx,
            "strategy": "profile",
        })

        # Strategy 2: LLM-generated search questions
        if not skip_llm:
            questions = generate_search_questions(profile_text)
            for q in questions:
                all_search_entries.append({
                    "text": q,
                    "person_idx": person_idx,
                    "strategy": "question",
                })

        # Strategy 3: Structured triplets
        triplets = generate_triplets(contact)
        for t in triplets:
            all_search_entries.append({
                "text": t,
                "person_idx": person_idx,
                "strategy": "triplet",
            })

        # Strategy 4: Summary text (if available)
        if contact["summary"]:
            all_search_entries.append({
                "text": f"{contact['name']}: {contact['summary'][:300]}",
                "person_idx": person_idx,
                "strategy": "summary",
            })

        if (i + 1) % 10 == 0:
            log.info(
                "Processed %d/%d contacts (%d search entries)",
                i + 1, len(contacts), len(all_search_entries),
            )

    log.info(
        "Generated %d search entries from %d contacts (avg %.1f per contact)",
        len(all_search_entries),
        len(contacts),
        len(all_search_entries) / max(len(contacts), 1),
    )

    # Embed all search texts
    search_texts = [e["text"] for e in all_search_entries]
    log.info("Embedding %d search texts...", len(search_texts))
    embeddings = model.encode(
        search_texts,
        batch_size=64,
        show_progress_bar=True,
        normalize_embeddings=True,
        prompt_name="document",
    )
    embeddings = np.array(embeddings, dtype=np.float32)

    # Build FAISS index
    dim = model.get_embedding_dimension()
    index = faiss.IndexFlatIP(dim)
    index.add(embeddings)
    log.info("FAISS personal index built: %d vectors, %d dim", index.ntotal, dim)

    # Build vector-to-person mapping
    vector_to_person = [
        {"person_idx": e["person_idx"], "strategy": e["strategy"]}
        for e in all_search_entries
    ]

    # Save to separate personal directory with restricted permissions
    os.makedirs(output_dir, exist_ok=True)
    os.chmod(output_dir, 0o700)
    index_path = os.path.join(output_dir, "faiss_personal.index")
    metadata_path = os.path.join(output_dir, "personal_metadata.json")
    mapping_path = os.path.join(output_dir, "personal_vector_map.json")

    faiss.write_index(index, index_path)
    os.chmod(index_path, 0o600)
    with open(metadata_path, "w") as f:
        json.dump(people_store, f, indent=2)
    os.chmod(metadata_path, 0o600)
    with open(mapping_path, "w") as f:
        json.dump(vector_to_person, f)
    os.chmod(mapping_path, 0o600)

    elapsed = time.time() - t0
    log.info(
        "Personal index saved: %d vectors → %d contacts in %.1fs",
        index.ntotal, len(people_store), elapsed,
    )

    from collections import Counter

    strats = Counter(e["strategy"] for e in all_search_entries)
    log.info("Strategy breakdown: %s", dict(strats))

    # Log crosswalk stats
    with_boardy = sum(1 for m in people_store if m["boardy_person_id"])
    log.info(
        "Crosswalk: %d/%d contacts linked to Boardy persons",
        with_boardy, len(people_store),
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Build FAISS personal index from Temporal CRM"
    )
    parser.add_argument("--model-path", default=DEFAULT_MODEL_PATH)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    parser.add_argument(
        "--skip-llm", action="store_true",
        help="Skip LLM question generation (faster, fewer vectors)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Load data only, print stats, don't build index",
    )
    args = parser.parse_args()

    contacts = load_tcrm_contacts()
    crosswalk = load_crosswalk()

    if args.dry_run:
        log.info("DRY RUN — %d contacts loaded, %d crosswalk entries", len(contacts), len(crosswalk))
        with_crosswalk = sum(1 for c in contacts if c["contact_id"] in crosswalk)
        log.info("Contacts with Boardy link: %d/%d", with_crosswalk, len(contacts))
        for c in contacts[:5]:
            text = profile_to_text(c)
            log.info("  Sample: %s", text[:120])
    else:
        build_personal_index(
            contacts, crosswalk, args.model_path, args.output_dir, args.skip_llm
        )
