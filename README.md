# ffprof-skill

A [Claude Code skill](https://docs.claude.com/en/docs/claude-code/skills) for parsing and comparing
[Firefox performance profiles](https://profiler.firefox.com/) — the `.json.gz` files saved from
`profiler.firefox.com` or `about:profiling`.

The skill ships with `ffprof.py`, a stdlib-only Python tool that resolves the profile's string-table
indirection, normalizes C++ template-heavy function names, groups pages into tabs (with hosting pid
attribution), and emits LLM-friendly plain text — short enough to fit in context, structured enough
to reason about.

It does two things:

- **Summarize** one profile: meta, tabs (with pids), per-thread CPU busy %, top self-time functions,
  top markers, grouped long-task markers (≥50 ms).
- **Diff** two profiles: tab-level diff matched by URL (with `pid_change?` flag), thread pairing
  that survives pid changes across runs, per-thread function/marker/long-task deltas.

## Quick start (without the skill)

```bash
git clone <this-repo>
python3 ffprof-skill/skills/firefox-profiler-diff/ffprof.py PROFILE.json.gz
python3 ffprof-skill/skills/firefox-profiler-diff/ffprof.py BASELINE.json.gz CANDIDATE.json.gz
```

Common flags: `--top N` (default 20), `--thread NAME` (substring match on thread or process name).

Requires Python 3.10+. No third-party dependencies.

## Installing as a Claude Code skill

Copy or symlink the skill directory into your skills folder:

```bash
# Personal install (Claude Code)
ln -s "$PWD/skills/firefox-profiler-diff" ~/.claude/skills/firefox-profiler-diff

# Or copy
cp -r skills/firefox-profiler-diff ~/.claude/skills/
```

After Claude Code's next session start, the skill auto-registers and Claude will invoke it whenever
the user provides a `.json.gz` Firefox profile and asks to summarize or compare it.

The skill explicitly authorizes Claude to edit `ffprof.py` if a new analysis question requires a new
column or aggregation — see the "Modifying ffprof.py" section in `SKILL.md` for the boundaries
(stdlib-only, run before edit, verify after edit, ask before removing existing flags).

## What's "useful for Claude" mean here?

Raw Firefox profiles are 5–50 MB of gzipped JSON full of indirection: `samples.stack[i]` is an index
into `stackTable.frame[]`, which indexes `frameTable.func[]`, which indexes `funcTable.name[]`,
which finally indexes `stringArray[]` to get the actual function name. Asking an LLM to read that is
asking it to play join-the-dots across megabytes of integers.

`ffprof.py` does the joins, then renders prose: function names resolved, template parameters
collapsed (`StyleArc<X<Y>>` → `StyleArc<>`) so similar-but-templated functions aggregate, marker
types counted, long-task markers grouped, deltas sorted by absolute magnitude.

## Repo layout

```
skills/
  firefox-profiler-diff/
    SKILL.md       # skill manifest + usage docs (loaded by Claude Code)
    ffprof.py      # the tool
```

## License

MIT. See `LICENSE`.
