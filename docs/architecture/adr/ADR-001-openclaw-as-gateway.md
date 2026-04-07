# ADR-001: Use OpenClaw as Webhook Gateway

**Date:** 2026-04-06
**Status:** Accepted

## Context

We need an HTTP server to receive Omi transcript webhooks and send Telegram messages. We could build a standalone FastAPI service, use OpenClaw (already running), or use a lightweight proxy.

OpenClaw is already deployed on the home server with Tailscale serve, has a Telegram bot (@PF_claw_bot), and supports plugins/hooks for extending functionality.

## Decision

We will route the Omi webhook through OpenClaw and use its Telegram integration for message delivery. RAG compute is handled by a separate Python sidecar (see ADR-002).

## Options Considered

### A: Standalone FastAPI (full pipeline)
- **Pros:** Single process, simpler deployment, Python-native for RAG
- **Cons:** Duplicates Tailscale/Telegram infra already in OpenClaw; new service to expose publicly

### B: OpenClaw as gateway + Python sidecar (chosen)
- **Pros:** Reuses existing Tailscale/Telegram/auth infra; sidecar is focused on compute only; OpenClaw plugin ecosystem handles webhook routing
- **Cons:** Two processes; inter-process HTTP call adds ~1ms; plugin must be Node.js/TypeScript

### C: OpenClaw only (shell out to Python)
- **Pros:** Single process
- **Cons:** Shelling out per request adds latency and overhead; no persistent GPU model loading

## Consequences

- **Positive:** No new public-facing service to deploy. Telegram sending is already solved. Plugin failure is isolated from sidecar.
- **Negative:** OpenClaw plugin must be written in TypeScript. Two services to manage. Coupling to OpenClaw's plugin API.
- **Neutral:** Sidecar communicates over localhost HTTP — well-understood, debuggable.
