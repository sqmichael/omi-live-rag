"""
Export people from Boardy Neo4j → JSON, then build FAISS people index.

Step 1 (dev-server): Export from Neo4j → people_export.json
Step 2 (media-server): Generate questions + embed → faiss_people.index

Usage:
    # Step 1: on dev-server (has Neo4j credentials)
    python export_people.py --export

    # Step 2: on media-server (has GPU)
    python export_people.py --index [--export-file PATH]
"""

import argparse
import asyncio
import json
import logging
import os
import time
import urllib.request
from pathlib import Path

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger(__name__)

DEFAULT_EXPORT_PATH = os.path.expanduser("~/omi-live-rag/data/people_export.json")
DEFAULT_OUTPUT_DIR = os.path.expanduser("~/omi-live-rag/data")
DEFAULT_MODEL_PATH = os.environ.get(
    "OMI_MODEL_PATH",
    "Qwen/Qwen3-Embedding-0.6B",
)
OLLAMA_URL = os.environ.get("OMI_OLLAMA_URL", "http://127.0.0.1:11434")
OLLAMA_MODEL = os.environ.get("OMI_OLLAMA_MODEL", "gemma4:e2b")


# --- Step 1: Export from Neo4j ---


async def export_from_neo4j(export_path: str):
    """Export rich profiles from Neo4j to JSON."""
    from dotenv import load_dotenv

    # Load credentials from boardy .env
    boardy_env = os.path.expanduser("~/boardy/.env")
    if os.path.exists(boardy_env):
        load_dotenv(boardy_env)
    else:
        log.error("No boardy .env found at %s", boardy_env)
        return

    uri = os.environ.get("NEO4J_URI")
    user = os.environ.get("NEO4J_USER")
    pwd = os.environ.get("NEO4J_PASSWORD")

    if not all([uri, user, pwd]):
        log.error("Missing NEO4J_URI, NEO4J_USER, or NEO4J_PASSWORD")
        return

    from neo4j import AsyncGraphDatabase

    driver = AsyncGraphDatabase.driver(uri, auth=(user, pwd))
    log.info("Connected to Neo4j at %s", uri)

    async with driver.session() as session:
        result = await session.run("""
            MATCH (p:Person)
            WHERE p.full_name IS NOT NULL AND p.full_name <> ''
            OPTIONAL MATCH (p)-[:HAS_SKILL]->(s:Skill)
            OPTIONAL MATCH (p)-[:IN_SECTOR]->(sec:Sector)
            OPTIONAL MATCH (p)-[:HAS_NEED]->(n:Need)
            OPTIONAL MATCH (p)-[:HAS_OFFER]->(o:Offer)
            WITH p,
                 collect(DISTINCT s.name) as skills,
                 collect(DISTINCT sec.name) as sectors,
                 collect(DISTINCT n.canonical) as needs,
                 collect(DISTINCT o.canonical) as offers
            WHERE size(skills) > 0 OR size(needs) > 0 OR size(offers) > 0
            RETURN
                p.person_id as person_id,
                p.full_name as name,
                p.current_title as title,
                p.current_company as company,
                skills, sectors, needs, offers
        """)
        records = await result.data()

    await driver.close()

    log.info("Exported %d rich profiles from Neo4j", len(records))

    # Clean up None values
    people = []
    for r in records:
        people.append(
            {
                "person_id": r["person_id"],
                "name": r["name"] or "",
                "title": r["title"] or "",
                "company": r["company"] or "",
                "skills": [s for s in (r["skills"] or []) if s],
                "sectors": [s for s in (r["sectors"] or []) if s],
                "needs": [n for n in (r["needs"] or []) if n],
                "offers": [o for o in (r["offers"] or []) if o],
            }
        )

    # Filter out profiles with unusable names
    people = [p for p in people if len(p["name"].strip()) > 2 and not p["name"].startswith("-")]

    os.makedirs(os.path.dirname(export_path), exist_ok=True)
    with open(export_path, "w") as f:
        json.dump(people, f, indent=2)

    log.info("Saved %d profiles to %s", len(people), export_path)
    log.info(
        "Sample: %s — %s, skills: %s",
        people[0]["name"],
        people[0]["title"],
        people[0]["skills"][:3],
    )


# --- Step 2: Build FAISS index ---


def llm_generate(prompt: str) -> str:
    """Call Ollama chat API."""
    data = json.dumps(
        {
            "model": OLLAMA_MODEL,
            "messages": [{"role": "user", "content": prompt}],
            "stream": False,
            "think": False,
            "options": {"temperature": 0},
        }
    ).encode()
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


def profile_to_text(person: dict) -> str:
    """Create searchable profile text."""
    parts = [person["name"]]
    if person["title"]:
        parts.append(f"— {person['title']}")
    if person["company"]:
        parts.append(f"at {person['company']}")
    if person["skills"]:
        parts.append(f". Skills: {', '.join(person['skills'][:8])}")
    if person["sectors"]:
        parts.append(f". Sectors: {', '.join(person['sectors'][:3])}")
    if person["needs"]:
        parts.append(f". Looking for: {', '.join(person['needs'][:3])}")
    if person["offers"]:
        parts.append(f". Can help with: {', '.join(person['offers'][:5])}")
    return " ".join(parts)


def generate_profile_questions(profile_text: str) -> list[str]:
    """Generate retrieval questions for a person profile."""
    result = llm_generate(
        "Someone might mention this person's expertise in casual conversation. "
        "What 3 things might someone say when looking for this kind of person? "
        "Return ONLY the phrases, one per line, no numbering. "
        "Example: 'looking for someone who can build AI chatbots'\n\n"
        f"Profile: {profile_text[:500]}"
    )
    questions = [q.strip().lstrip("0123456789.-) ") for q in result.split("\n") if q.strip()]
    return [q for q in questions if len(q) > 10][:5]


def generate_profile_triplets(person: dict) -> list[str]:
    """Create short fact strings from structured profile data."""
    triplets = []
    name = person["name"]
    if person["title"]:
        triplets.append(f"{name} is {person['title']}")
    if person["company"]:
        triplets.append(f"{name} works at {person['company']}")
    for s in person["skills"][:5]:
        triplets.append(f"{name} has expertise in {s}")
    for n in person["needs"][:3]:
        triplets.append(f"{name} is looking for {n}")
    for o in person["offers"][:5]:
        triplets.append(f"{name} can help with {o}")
    for sec in person["sectors"][:2]:
        triplets.append(f"{name} works in {sec}")
    return triplets


def build_people_index(export_path: str, model_path: str, output_dir: str):
    """Build FAISS people index from exported profiles."""
    import faiss
    import numpy as np

    t0 = time.time()

    with open(export_path) as f:
        people = json.load(f)
    log.info("Loaded %d profiles from %s", len(people), export_path)

    log.info("Loading Qwen3 model from %s", model_path)
    from sentence_transformers import SentenceTransformer

    model = SentenceTransformer(model_path)
    log.info("Model loaded on %s", model.device)

    # Build search entries for each person
    all_search_entries = []
    people_store = []  # metadata per person

    log.info("Generating search entries for %d profiles...", len(people))

    for i, person in enumerate(people):
        # Store person metadata (no PII beyond name/title/skills)
        person_meta = {
            "id": len(people_store),
            "person_id": person["person_id"],
            "name": person["name"],
            "title": person["title"],
            "company": person["company"],
            "skills": person["skills"][:8],
            "needs": person["needs"][:3],
            "offers": person["offers"][:5],
            "sectors": person["sectors"][:3],
        }
        people_store.append(person_meta)
        person_idx = person_meta["id"]

        # Strategy 1: Profile text (original)
        profile_text = profile_to_text(person)
        all_search_entries.append(
            {
                "text": profile_text,
                "person_idx": person_idx,
                "strategy": "profile",
            }
        )

        if os.environ.get("OMI_SKIP_LLM_QUESTIONS") != "1":
            questions = generate_profile_questions(profile_text)
            for q in questions:
                all_search_entries.append(
                    {
                        "text": q,
                        "person_idx": person_idx,
                        "strategy": "question",
                    }
                )

        # Strategy 3: Structured triplets (no LLM needed)
        triplets = generate_profile_triplets(person)
        for t in triplets:
            all_search_entries.append(
                {
                    "text": t,
                    "person_idx": person_idx,
                    "strategy": "triplet",
                }
            )

        if (i + 1) % 50 == 0:
            log.info(
                "Processed %d/%d profiles (%d search entries)",
                i + 1,
                len(people),
                len(all_search_entries),
            )

    log.info(
        "Generated %d search entries from %d profiles (avg %.1f per profile)",
        len(all_search_entries),
        len(people),
        len(all_search_entries) / max(len(people), 1),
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
    index = faiss.IndexFlatIP(model.get_sentence_embedding_dimension())
    index.add(embeddings)
    log.info("FAISS people index built: %d vectors", index.ntotal)

    # Build vector-to-person mapping
    vector_to_person = [
        {"person_idx": e["person_idx"], "strategy": e["strategy"]} for e in all_search_entries
    ]

    # Save
    os.makedirs(output_dir, exist_ok=True)
    index_path = os.path.join(output_dir, "faiss_people.index")
    metadata_path = os.path.join(output_dir, "people_metadata.json")
    mapping_path = os.path.join(output_dir, "people_vector_map.json")

    faiss.write_index(index, index_path)
    with open(metadata_path, "w") as f:
        json.dump(people_store, f, indent=2)
    with open(mapping_path, "w") as f:
        json.dump(vector_to_person, f)

    elapsed = time.time() - t0
    log.info(
        "People index saved: %d vectors → %d people in %.1fs",
        index.ntotal,
        len(people_store),
        elapsed,
    )

    from collections import Counter

    strats = Counter(e["strategy"] for e in all_search_entries)
    log.info("Strategy breakdown: %s", dict(strats))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Export Boardy people and build FAISS index")
    parser.add_argument(
        "--export", action="store_true", help="Export from Neo4j (run on dev-server)"
    )
    parser.add_argument(
        "--index", action="store_true", help="Build FAISS index (run on media-server)"
    )
    parser.add_argument("--export-file", default=DEFAULT_EXPORT_PATH)
    parser.add_argument("--model-path", default=DEFAULT_MODEL_PATH)
    parser.add_argument("--output-dir", default=DEFAULT_OUTPUT_DIR)
    args = parser.parse_args()

    if args.export:
        asyncio.run(export_from_neo4j(args.export_file))
    elif args.index:
        build_people_index(args.export_file, args.model_path, args.output_dir)
    else:
        # Both steps
        asyncio.run(export_from_neo4j(args.export_file))
        build_people_index(args.export_file, args.model_path, args.output_dir)
