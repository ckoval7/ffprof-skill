---
name: firefox-profiler-diff
description: Use when the user provides one or more Firefox performance profiles (`.json`, `.json.gz`, files from `profiler.firefox.com`, or files matching `Firefox * profile.json*`) and asks to summarize, analyze, compare, or diff them. Symptoms include phrases like "compare these profiles", "what got slower", "diff these traces", "look at this perf capture".
---

# Firefox Profiler Diff

## Overview

`ffprof.py` (in this skill's directory) is a stdlib-only Python tool that parses Firefox performance profiles (the `.json.gz` files saved from `profiler.firefox.com` or `about:profiling`) and renders LLM-friendly text — resolved strings, normalized C++ template names, deltas first when comparing.

**Use this tool instead of reading the raw profile JSON.** Raw profiles are 5–50 MB of indirection-heavy structures (string tables, stack tables, frame tables); ffprof resolves all of that and emits a few hundred lines of plain text.

## When to Use

- The user gives you one Firefox profile and wants a summary
- The user gives you two profiles and wants a diff (almost always: "what changed")
- The user pastes a path to a `.json.gz` from `~/Downloads/` or similar
- You want to look at memory/CPU/marker trends without loading the JSON yourself

**Do not** try to `Read` or `cat` the profile file — it's gzipped JSON with string-table indices everywhere; you'll burn context for nothing.

## Quick Reference

The tool lives next to this `SKILL.md`. The skill brief gives you the base directory; invoke as `python3 <skill_dir>/ffprof.py`. Concrete example for the most common install location:

```bash
# Single profile summary
python3 ~/.claude/skills/firefox-profiler-diff/ffprof.py PROFILE.json.gz

# Diff (baseline first, candidate second)
python3 ~/.claude/skills/firefox-profiler-diff/ffprof.py BASELINE.json.gz CANDIDATE.json.gz

# Common flags
--top N             # Top-N rows in tables (default 20). Use 5–8 to keep output tight.
--thread NAME       # Substring filter on thread name OR process name.
                    # e.g. --thread Parent, --thread Compositor, --thread "Web Content"
```

If the skill is installed elsewhere (plugin cache, project-local skills dir), substitute the actual base directory from the skill brief. Output goes to stdout. Pipe through `head` / `tail` if you only want one section.

## What the output gives you

**Single profile:**
- Meta: product, version, platform, CPU, sampling interval, total duration, process/thread/page counts
- **`## tabs` table** — each browser tab grouped by `tabID`, with main URL, hosting `pids`, and iframe URLs. **Use this to find which pid hosts the tab you care about.**
- Memory counters (delta_sum / abs_delta_sum per process)
- Per-thread table with `cpu_busy%` (CPU time / wall time)
- Per-thread: list of tabs the thread serviced (resolved via `usedInnerWindowIDs` ↔ `pages.innerWindowID`), category self-time, top self-time funcs (template params collapsed to `<>`), top marker types, **grouped long-task markers** (interval markers ≥50 ms, deduplicated by name with count/mean/max)

**Diff (B − A):**
- Meta deltas (duration, processes)
- **`## tabs diff`** — common tabs matched by main URL (tabIDs are unstable across captures), with a `pid_change?` column flagging tabs that migrated to a different process. Plus tabs only in A or only in B.
- Thread pairing table — pairs by `(process_name, thread_name, is_main)` so it survives pid changes across runs. Per-thread blocks include the tabs each side hosted so you can spot when a thread took on new work.
- Per thread: category δ, top self-time func δ (sorted by |Δ|), top marker count δ, **new long-task markers in B**

## Finding "the tab I care about"

Workflow when the user asks about a specific page (e.g. "is the gitlab tab slow?"):

1. Run ffprof on the profile and look at the `## tabs` section.
2. Find the row whose URL matches — note its `pids` column.
3. Scroll to the `## thread:` blocks and look at threads with that pid (especially the `GeckoMain` MAIN thread of an `Isolated Web Content` / content process).
4. If `pids` is `(none)`, the tab existed in the page list but no sampled thread reported its `innerWindowID`. That usually means the tab was inactive or backgrounded during the capture window. The Firefox profiler may also have only sampled the active content process, so background tabs lose their attribution.

## Interpreting results

- **High `cpu_busy%` on a main thread** → that thread did real work. Low `cpu_busy%` with high `ZwUserMsgWaitForMultipleObjectsEx` / `ZwWaitForAlertByThreadId` means the thread was idle.
- **Big positive marker deltas** on `WindowProc`, `EventQueueInternal::PutEvent`, `Perform microtasks` → busier UI, more events processed.
- **Long-task markers ≥ 100 ms** → user-visible jank candidates. Look at the name; `ExtensionParent`, `GCMajor`, `CSS transition`, `Load <id>: <url>` are the common ones.
- **Template-collapsed names**: `StyleArc<>` means the original was `StyleArc<...>`; this is intentional so similar-but-templated functions aggregate.
- **`cpu_total` is in nanoseconds** (Windows; check `cpu_unit` in the header). The tool also computes `cpu_busy%` for you.

## Modifying ffprof.py

**You are authorized to edit the `ffprof.py` next to this `SKILL.md` if additional functionality is needed for the analysis at hand.** Treat it like a personal utility, not a frozen artifact.

Reasonable edits without asking:
- Add a new column / table / aggregation that helps answer the current question
- Add a `--flag` for behavior the user just asked for
- Fix a parsing bug exposed by a profile that uses a structure ffprof didn't anticipate (e.g. older non-shared-tables format, missing `sampleUnits`)
- Tighten or loosen normalization (e.g. add address-stripping for `0x7ffc...` frames)

Before editing, **run the existing tool first** to confirm the gap is real. After editing, **re-run on the user's profile(s)** and show the new output — don't claim success without verification.

Things to ask first:
- Removing or renaming existing flags / sections (might break the user's muscle memory)
- Changing default `--top` or adding required arguments
- Adding non-stdlib dependencies (the tool is intentionally stdlib-only)

## Common mistakes

| Mistake | Fix |
|---------|-----|
| Reading the `.json.gz` with `Read` or `gunzip \| cat` | Run ffprof.py instead — raw JSON is hostile to LLM context |
| Using `--thread Parent` and getting nothing | The filter matches both thread name and process name; `Parent` works because it matches "Parent Process". If you get 0 hits, try a substring of the thread name (`GeckoMain`) |
| Quoting the long-task URL marker name verbatim in your reply | Truncate to host + path; the tracking-token query string is noise |
| Treating `cpu_total` as ms | It's `ns` on Windows. Use `cpu_busy%` for an interpretable number |
| Diffing with candidate first | Argument order is `BASELINE CANDIDATE`. Δ is `B − A`, so positive Δ = candidate is bigger/slower |
