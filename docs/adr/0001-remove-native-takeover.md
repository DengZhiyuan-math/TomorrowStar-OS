# 0001 — Remove native takeover

Date: 2026-12-14. Status: accepted.

## Context

Native takeover let the App hand the current job's original application page to
Codex through the bundled cua-driver when the fill script could not continue
(MC-05–MC-10, MC-22). Since 2026-11-08 forms are filled by general Computer Use
on a normal browser instead: Ashby flagged a submit made from the isolated CDP
Chrome as spam. Once Computer Use is configured, the Pipeline hands every job to
it, so native takeover was no longer reached. The last takeover request in the
live queue is from 2026-11-08, and the Worker holds only five stopped takeover
records.

## Decision

Remove native takeover:

- the App no longer configures it (`--codex-assist`, `--automatic-takeover`,
  `--takeover-executor`, the "自动接管…" menu and the `automatic_takeover`
  setting);
- the Pipeline no longer requests it, waits on it, or recovers its backend;
- the Worker-side takeover code, `application_codex_assist.py`,
  `application_takeover_record.py` and the native-action parts of
  `cua_driver.py` go with it.

Kept: the Worker-browser fill fallback, the Worker's suspend/recover when the App
closes mid-fill, cua-driver page reading for job sources and readiness, its
permissions, and the dedicated App Codex HOME used by model calls. Old takeover
records in saved state are left in place; nothing reads them, and the next save
drops them.

## Consequences

Form filling has one automatic path, general Computer Use, plus the Worker-browser
fallback. Future architecture reviews should not propose deepening native
takeover; bringing it back means reopening this decision. Historical tickets,
fixtures and acceptance records keep their original meaning.
