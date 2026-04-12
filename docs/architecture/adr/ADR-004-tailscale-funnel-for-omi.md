# ADR-004: Tailscale Funnel for Omi Webhook Ingress

**Date:** 2026-04-06
**Status:** Proposed

## Context

Omi's real-time transcript webhook is sent from Omi Cloud servers, not from the Omi device directly. This means the webhook URL must be publicly reachable on the internet. OpenClaw currently uses Tailscale Serve, which only exposes services within the tailnet.

## Decision

We will use Tailscale Funnel to expose the OpenClaw webhook endpoint publicly, or configure a dedicated route for the Omi webhook path only.

## Options Considered

### A: Tailscale Funnel (proposed)
- **Pros:** No new infrastructure; Tailscale handles TLS; can restrict to specific paths; already have Tailscale set up
- **Cons:** Exposes a public endpoint on the home server; must ensure only the Omi webhook path is funneled; Funnel has bandwidth limits

### B: Cloudflare Tunnel
- **Pros:** More mature public tunneling; DDoS protection
- **Cons:** New dependency; another service to configure and maintain

### C: Public VPS as reverse proxy
- **Pros:** Full control; can add rate limiting
- **Cons:** Monthly cost; another server to maintain; added latency hop

### D: Omi on same Tailscale tailnet
- **Pros:** No public exposure needed
- **Cons:** Omi Cloud sends the webhook, not the device — Omi Cloud is not on our tailnet. Not feasible.

## Consequences

- **Positive:** Minimal new infrastructure. Tailscale Funnel is a single CLI command.
- **Negative:** Public endpoint on home server (mitigated by path restriction + auth token validation).
- **Open question:** Verify Tailscale Funnel supports path-level restrictions, and confirm Omi webhook latency through Funnel.
