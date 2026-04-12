#!/usr/bin/env bash
# nightly_faiss_rebuild.sh — Rebuild all FAISS indexes from fresh Neo4j export.
#
# Sequence:
#   1. Export people from Neo4j → people_export.json
#   2. Build FAISS people index (faiss_people.index + metadata)
#   3. Build FAISS doc index   (faiss.index + metadata)
#   4. Build FAISS personal index (faiss_personal.index + metadata)
#   5. Sanity-check people_metadata.json has >50 entries
#
# Schedule: 11pm SGT (15:00 UTC) via cron + flock.
# See crontab-entry.txt for the crontab line.

set -euo pipefail

# --- Env ---
export PERSONAL_DATABASE_URL="postgresql://personal_app:personal_app_local@localhost:5432/boardy"
export BOARDY_PG_DSN="postgresql://boardy_app:boardy_app_local@localhost:5432/boardy"

# --- Paths ---
REPO_DIR="$HOME/omi-live-rag"
SIDECAR_DIR="$REPO_DIR/sidecar"
UV="$HOME/.local/bin/uv"
DATA_DIR="$REPO_DIR/data"

PEOPLE_EXPORT="$DATA_DIR/people_export.json"
PEOPLE_INDEX="$DATA_DIR/faiss_people.index"
PEOPLE_META="$DATA_DIR/people_metadata.json"
PEOPLE_VECMAP="$DATA_DIR/people_vector_map.json"
DOC_INDEX="$DATA_DIR/faiss.index"
DOC_META="$DATA_DIR/metadata.json"
DOC_VECMAP="$DATA_DIR/vector_to_chunk.json"
PERSONAL_DIR="$DATA_DIR/personal"
PERSONAL_INDEX="$PERSONAL_DIR/faiss_personal.index"
PERSONAL_META="$PERSONAL_DIR/personal_metadata.json"
PERSONAL_VECMAP="$PERSONAL_DIR/personal_vector_map.json"

MIN_PEOPLE=50

# --- Logging helper ---
ts() { date '+%Y-%m-%d %H:%M:%S %Z'; }

log() { echo "[$(ts)] $*"; }

# --- Backup helper ---
# Copies file to file.prev if it exists.
backup_if_exists() {
    local f="$1"
    if [[ -f "$f" ]]; then
        cp -p "$f" "${f}.prev"
        log "Backed up $f → ${f}.prev"
    fi
}

# --- Restore helper ---
# Restores all .prev backups for a given set of files.
restore_all_backups() {
    log "Restoring all index files from .prev backups..."
    local files=("$PEOPLE_EXPORT" "$PEOPLE_INDEX" "$PEOPLE_META" "$PEOPLE_VECMAP"
                 "$DOC_INDEX" "$DOC_META" "$DOC_VECMAP"
                 "$PERSONAL_INDEX" "$PERSONAL_META" "$PERSONAL_VECMAP")
    for f in "${files[@]}"; do
        if [[ -f "${f}.prev" ]]; then
            cp -p "${f}.prev" "$f"
            log "Restored $f"
        fi
    done
}

# --- Main ---
log "=== FAISS nightly rebuild START ==="

# Back up all index/metadata files before overwriting
log "Backing up existing index files..."
backup_if_exists "$PEOPLE_EXPORT"
backup_if_exists "$PEOPLE_INDEX"
backup_if_exists "$PEOPLE_META"
backup_if_exists "$PEOPLE_VECMAP"
backup_if_exists "$DOC_INDEX"
backup_if_exists "$DOC_META"
backup_if_exists "$DOC_VECMAP"
backup_if_exists "$PERSONAL_INDEX"
backup_if_exists "$PERSONAL_META"
backup_if_exists "$PERSONAL_VECMAP"

# Step 1: Export people from Neo4j
log "Step 1/3: Exporting people from Neo4j..."
if ! (cd "$SIDECAR_DIR" && "$UV" run python export_people.py --export); then
    log "FAIL: Neo4j export failed. Restoring backups."
    restore_all_backups
    exit 1
fi
log "Step 1/3 done."

# Step 2: Build FAISS people index
log "Step 2/3: Building FAISS people index..."
if ! (cd "$SIDECAR_DIR" && "$UV" run python export_people.py --index); then
    log "FAIL: People index build failed. Restoring backups."
    restore_all_backups
    exit 1
fi
log "Step 2/3 done."

# Sanity check people BEFORE building doc index — fail fast
log "Running people sanity check..."
if [[ ! -f "$PEOPLE_META" ]]; then
    log "FAIL: $PEOPLE_META does not exist after rebuild. Restoring backups."
    restore_all_backups
    exit 1
fi

PEOPLE_COUNT=$(python3 -c "
import json, sys
data = json.load(open('$PEOPLE_META'))
# Handle both list and dict shapes
print(len(data) if isinstance(data, list) else len(data.keys()))
")
if (( PEOPLE_COUNT <= MIN_PEOPLE )); then
    log "FAIL: people_metadata.json has only $PEOPLE_COUNT entries (need >$MIN_PEOPLE). Restoring backups."
    restore_all_backups
    exit 1
fi
log "People sanity check passed: $PEOPLE_COUNT people."

# Step 3: Build FAISS doc index (only after people passes)
log "Step 3/4: Building FAISS doc index..."
if ! (cd "$SIDECAR_DIR" && "$UV" run python indexer_v2.py); then
    log "FAIL: Doc index build failed. Restoring backups."
    restore_all_backups
    exit 1
fi
log "Step 3/4 done."

# Step 4: Build FAISS personal index (Temporal CRM → personal context for Omi)
log "Step 4/4: Building FAISS personal index..."
if ! (cd "$SIDECAR_DIR" && "$UV" run python export_personal.py --skip-llm); then
    log "WARN: Personal index build failed (non-fatal). SQ indices are OK."
    # Personal index failure is non-fatal — SQ indices already rebuilt successfully.
    # Don't restore backups (would undo the good SQ indices).
fi
log "Step 4/4 done."

log "=== FAISS nightly rebuild DONE ==="
exit 0
