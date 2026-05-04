#!/usr/bin/env python3
"""
ffprof — parse and compare Firefox performance profiles for Claude consumption.

Output is plain text designed for an LLM to read: resolved strings, normalized
function names, deltas first when comparing, no JSON noise.

Usage:
    ffprof.py <profile.json[.gz]>                  # summarize one profile
    ffprof.py <baseline> <candidate>               # compare candidate against baseline
    ffprof.py --top N ...                          # top-N rows in tables (default 20)
    ffprof.py --thread NAME ...                    # restrict to one thread name
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


# ---------- loading ----------

def load_profile(path: str) -> dict[str, Any]:
    p = Path(path)
    opener = gzip.open if p.suffix == ".gz" or str(p).endswith(".json.gz") else open
    with opener(p, "rb") as f:
        return json.load(f)


# ---------- normalization ----------

_TEMPLATE_RE = re.compile(r"<[^<>]*>")


def normalize_func_name(name: str) -> str:
    """Collapse C++ template parameters so StyleArc<X<Y>> -> StyleArc<>.

    Iterates because templates nest: each pass strips innermost <...> blocks.
    Leaves JS, raw addresses, and short names alone.
    """
    if "<" not in name:
        return name
    prev = None
    cur = name
    # bounded loop — typical depth < 10
    for _ in range(16):
        prev, cur = cur, _TEMPLATE_RE.sub("<>", cur)
        if cur == prev:
            break
    return cur


# ---------- summary model ----------

@dataclass
class ThreadSummary:
    name: str
    pid: str
    tid: int
    is_main: bool
    process_name: str
    process_type: str
    sample_count: int
    marker_count: int
    duration_ms: float
    cpu_ms: float | None  # sum of threadCPUDelta if present (units: meta.sampleUnits.threadCPUDelta)
    self_time: Counter  # normalized func name -> sample count
    category_self_time: Counter  # category name -> sample count
    marker_types: Counter  # marker name -> count
    long_tasks: list[tuple[str, float]]  # (name, duration_ms) for markers >= 50ms
    used_inner_window_ids: list[int] = field(default_factory=list)


@dataclass
class Tab:
    tab_id: int
    main_url: str | None
    main_inner_window_id: int | None
    iframe_urls: list[str]  # unique, ordered
    inner_window_ids: list[int]  # all iwids belonging to this tab
    pids: list[str]  # process ids that touched any iwid in this tab


@dataclass
class ProfileSummary:
    path: str
    product: str
    version: str
    platform: str
    cpu_name: str
    logical_cpus: int
    interval_ms: float
    profiling_start: float
    profiling_end: float
    duration_ms: float
    process_count: int
    thread_count: int
    page_count: int
    pages_top: list[str]
    threads: list[ThreadSummary]
    tabs: list[Tab] = field(default_factory=list)
    counters: list[dict[str, Any]] = field(default_factory=list)
    cpu_delta_unit: str = "ns"  # from meta.sampleUnits.threadCPUDelta


def _category_names(profile: dict) -> list[str]:
    return [c["name"] for c in profile["meta"].get("categories", [])]


def _string_array(profile: dict, thread: dict) -> list[str]:
    # Newer format: shared.stringArray. Older: thread.stringArray / thread.stringTable.
    sh = profile.get("shared")
    if sh and "stringArray" in sh:
        return sh["stringArray"]
    if "stringArray" in thread:
        return thread["stringArray"]
    st = thread.get("stringTable")
    if isinstance(st, dict) and "_array" in st:
        return st["_array"]
    return []


def _shared_table(profile: dict, thread: dict, key: str) -> dict:
    sh = profile.get("shared")
    if sh and key in sh:
        return sh[key]
    return thread.get(key, {})


def summarize_thread(profile: dict, thread: dict) -> ThreadSummary:
    cats = _category_names(profile)
    strings = _string_array(profile, thread)
    stack_table = _shared_table(profile, thread, "stackTable")
    frame_table = _shared_table(profile, thread, "frameTable")
    func_table = _shared_table(profile, thread, "funcTable")

    samples = thread.get("samples", {})
    sample_stacks = samples.get("stack", []) or []
    sample_times = samples.get("time", []) or []
    cpu_deltas = samples.get("threadCPUDelta") or []

    self_time: Counter = Counter()
    cat_self: Counter = Counter()

    frame_func = frame_table.get("func", [])
    frame_cat = frame_table.get("category", [])
    func_name = func_table.get("name", [])
    stack_frame = stack_table.get("frame", [])

    for s in sample_stacks:
        if s is None:
            continue
        try:
            f = stack_frame[s]
            fu = frame_func[f]
            n_idx = func_name[fu]
            raw = strings[n_idx] if n_idx is not None else "?"
            self_time[normalize_func_name(raw)] += 1
            c = frame_cat[f]
            if c is not None and 0 <= c < len(cats):
                cat_self[cats[c]] += 1
        except (IndexError, TypeError):
            continue

    # Markers: name index → stringArray
    markers = thread.get("markers", {})
    marker_names_idx = markers.get("name", [])
    marker_start = markers.get("startTime", [])
    marker_end = markers.get("endTime", [])
    marker_phase = markers.get("phase", [])
    marker_types: Counter = Counter()
    long_tasks: list[tuple[str, float]] = []
    for i in range(markers.get("length", 0) or 0):
        try:
            name = strings[marker_names_idx[i]]
        except (IndexError, TypeError):
            name = "?"
        marker_types[name] += 1
        # phase 0=Instant, 1=Interval, 2=IntervalStart, 3=IntervalEnd
        try:
            if marker_phase[i] == 1:
                dur = (marker_end[i] or 0) - (marker_start[i] or 0)
                if dur >= 50.0:
                    long_tasks.append((name, dur))
        except (IndexError, TypeError):
            pass

    duration_ms = 0.0
    if sample_times:
        duration_ms = float(sample_times[-1] - sample_times[0])

    cpu_ms: float | None = None
    if cpu_deltas:
        # threadCPUDelta is reported in meta.sampleUnits.threadCPUDelta — typically
        # ns on Windows. We surface the raw sum and let the renderer scale.
        cpu_ms = float(sum(d for d in cpu_deltas if d))

    return ThreadSummary(
        name=thread.get("name", "?"),
        pid=str(thread.get("pid")),
        tid=int(thread.get("tid", 0) or 0),
        is_main=bool(thread.get("isMainThread")),
        process_name=thread.get("processName", "?"),
        process_type=thread.get("processType", "?"),
        sample_count=samples.get("length", 0) or 0,
        marker_count=markers.get("length", 0) or 0,
        duration_ms=duration_ms,
        cpu_ms=cpu_ms,
        self_time=self_time,
        category_self_time=cat_self,
        marker_types=marker_types,
        long_tasks=sorted(long_tasks, key=lambda x: -x[1])[:50],
        used_inner_window_ids=list(thread.get("usedInnerWindowIDs") or []),
    )


def summarize_profile(profile: dict, path: str) -> ProfileSummary:
    meta = profile["meta"]
    threads = [summarize_thread(profile, t) for t in profile.get("threads", [])]
    pids = {t.pid for t in threads}
    pages = profile.get("pages") or []
    seen = set()
    pages_top: list[str] = []
    for pg in pages:
        u = pg.get("url", "")
        if u and u not in seen:
            seen.add(u)
            pages_top.append(u)

    # Build tabs by grouping pages by tabID. The "main" page is the one with
    # embedderInnerWindowID == 0 (top-level browsing context); the rest are iframes.
    iwid_to_pid: dict[int, list[str]] = defaultdict(list)
    for t in threads:
        for iwid in t.used_inner_window_ids:
            if t.pid not in iwid_to_pid[iwid]:
                iwid_to_pid[iwid].append(t.pid)

    tabs_by_id: dict[int, list[dict]] = defaultdict(list)
    for pg in pages:
        tab_id = pg.get("tabID")
        if tab_id is None:
            continue
        tabs_by_id[tab_id].append(pg)

    tabs: list[Tab] = []
    for tab_id, pgs in tabs_by_id.items():
        main_pg = next((p for p in pgs if p.get("embedderInnerWindowID", 0) == 0), pgs[0])
        iframe_urls: list[str] = []
        seen_iframe = set()
        iwids: list[int] = []
        for p in pgs:
            iwid = p.get("innerWindowID")
            if iwid is not None and iwid not in iwids:
                iwids.append(iwid)
            if p is not main_pg:
                u = p.get("url", "")
                if u and u not in seen_iframe:
                    seen_iframe.add(u)
                    iframe_urls.append(u)
        tab_pids: list[str] = []
        for iwid in iwids:
            for pid in iwid_to_pid.get(iwid, []):
                if pid not in tab_pids:
                    tab_pids.append(pid)
        tabs.append(Tab(
            tab_id=tab_id,
            main_url=main_pg.get("url"),
            main_inner_window_id=main_pg.get("innerWindowID"),
            iframe_urls=iframe_urls,
            inner_window_ids=iwids,
            pids=tab_pids,
        ))
    # Stable sort: tabs with hosting pids first (most actionable), then by tab_id
    tabs.sort(key=lambda t: (0 if t.pids else 1, t.tab_id))

    counters_brief = []
    for c in profile.get("counters") or []:
        s = c.get("samples") or {}
        counts = s.get("count") or []
        counters_brief.append({
            "name": c.get("name"),
            "category": c.get("category"),
            "pid": str(c.get("pid")),
            "samples": s.get("length", 0),
            "delta_sum": sum(counts) if counts else 0,
            "abs_delta_sum": sum(abs(x) for x in counts) if counts else 0,
        })

    start = float(meta.get("profilingStartTime") or 0)
    end = float(meta.get("profilingEndTime") or 0)

    return ProfileSummary(
        path=path,
        product=meta.get("product", "?"),
        version=str(meta.get("version", "?")),
        platform=meta.get("platform", "?"),
        cpu_name=(meta.get("CPUName") or "").strip(),
        logical_cpus=int(meta.get("logicalCPUs") or 0),
        interval_ms=float(meta.get("interval") or 0),
        profiling_start=start,
        profiling_end=end,
        duration_ms=end - start,
        process_count=len(pids),
        thread_count=len(threads),
        page_count=len(pages),
        pages_top=pages_top[:10],
        threads=threads,
        tabs=tabs,
        counters=counters_brief,
        cpu_delta_unit=(meta.get("sampleUnits") or {}).get("threadCPUDelta", "ns"),
    )


# ---------- rendering ----------

def _bar(pct: float, width: int = 20) -> str:
    n = max(0, min(width, round(pct * width / 100)))
    return "#" * n + "." * (width - n)


def _fmt_ms(v: float) -> str:
    if v >= 1000:
        return f"{v/1000:.2f}s"
    return f"{v:.0f}ms"


def render_summary(s: ProfileSummary, top_n: int, thread_filter: str | None) -> str:
    out: list[str] = []
    out.append(f"# Firefox profile: {s.path}")
    out.append(f"product={s.product} version={s.version} platform={s.platform}")
    out.append(f"cpu={s.cpu_name} logical_cpus={s.logical_cpus} sampling_interval_ms={s.interval_ms}")
    out.append(f"duration={_fmt_ms(s.duration_ms)} processes={s.process_count} threads={s.thread_count} pages={s.page_count}")

    if s.tabs:
        out.append(f"\n## tabs ({len(s.tabs)})  — find the tab you care about, then look at its pid below")
        out.append(f"  {'tabID':>6}  {'pids':<22} {'iframes':>7}  url")
        for tab in s.tabs:
            pid_str = ",".join(tab.pids) if tab.pids else "(none)"
            url = tab.main_url or "(no main URL)"
            if len(url) > 110:
                url = url[:107] + "..."
            out.append(f"  {tab.tab_id:>6}  {pid_str[:22]:<22} {len(tab.iframe_urls):>7}  {url}")
            for u in tab.iframe_urls[:3]:
                if len(u) > 100:
                    u = u[:97] + "..."
                out.append(f"          iframe: {u}")
            if len(tab.iframe_urls) > 3:
                out.append(f"          (+{len(tab.iframe_urls)-3} more iframes)")
    elif s.pages_top:
        out.append("\n## pages (first 10 unique URLs; no tabID grouping available)")
        for u in s.pages_top:
            out.append(f"  {u}")

    if s.counters:
        out.append("\n## counters (memory etc.)")
        for c in s.counters:
            out.append(
                f"  {c['name']} pid={c['pid']} samples={c['samples']} "
                f"delta_sum={c['delta_sum']} abs_delta_sum={c['abs_delta_sum']}"
            )

    threads = s.threads
    if thread_filter:
        flt = thread_filter.lower()
        threads = [t for t in threads if flt in t.name.lower() or flt in t.process_name.lower()]

    out.append(f"\n## threads ({len(threads)})  cpu_unit={s.cpu_delta_unit}")
    out.append(f"{'name':<18} {'process':<18} {'pid':<8} samples  markers  duration  cpu_total({s.cpu_delta_unit})  cpu_busy%")
    duration_ns = max(s.duration_ms, 1e-9) * 1_000_000  # for cpu_busy% when unit is ns
    for t in threads:
        if t.cpu_ms is None:
            cpu_str = "-"
            busy_str = "-"
        else:
            cpu_str = f"{t.cpu_ms:.3e}" if t.cpu_ms >= 1e9 else f"{t.cpu_ms:.0f}"
            if s.cpu_delta_unit == "ns":
                busy_str = f"{100.0 * t.cpu_ms / duration_ns:5.1f}%"
            else:
                busy_str = "-"
        out.append(
            f"{t.name[:18]:<18} {t.process_name[:18]:<18} {t.pid:<8} "
            f"{t.sample_count:>7}  {t.marker_count:>7}  {_fmt_ms(t.duration_ms):>8}  "
            f"{cpu_str:>14}  {busy_str:>8}"
        )

    iwid_to_tab: dict[int, Tab] = {}
    for tab in s.tabs:
        for iwid in tab.inner_window_ids:
            iwid_to_tab[iwid] = tab

    for t in threads:
        thread_tabs: list[Tab] = []
        seen_tab_ids: set[int] = set()
        for iwid in t.used_inner_window_ids:
            tab = iwid_to_tab.get(iwid)
            if tab and tab.tab_id not in seen_tab_ids:
                seen_tab_ids.add(tab.tab_id)
                thread_tabs.append(tab)
        out.append(f"\n## thread: {t.name} (pid={t.pid} tid={t.tid} {'MAIN' if t.is_main else 'worker'} process={t.process_name})")
        if thread_tabs:
            out.append(f"  hosts {len(thread_tabs)} tab(s):")
            for tab in thread_tabs:
                u = tab.main_url or "?"
                if len(u) > 100:
                    u = u[:97] + "..."
                out.append(f"    tab {tab.tab_id}: {u}")
        func_total = sum(t.self_time.values()) or 1
        cat_total = sum(t.category_self_time.values())
        if cat_total > 0:
            out.append(f"  category self-time ({cat_total} categorized samples):")
            for cat, n in t.category_self_time.most_common():
                pct = 100.0 * n / cat_total
                out.append(f"    {pct:5.1f}%  {_bar(pct)}  {n:>5}  {cat}")
        else:
            out.append("  category self-time: (no categorized frames in this thread)")
        out.append(f"  top {top_n} self-time funcs (% of {func_total} samples, template params collapsed):")
        for name, n in t.self_time.most_common(top_n):
            pct = 100.0 * n / func_total
            out.append(f"    {pct:5.1f}%  {n:>5}  {name}")
        if t.marker_types:
            out.append(f"  top {top_n} marker types:")
            for name, n in t.marker_types.most_common(top_n):
                out.append(f"    {n:>6}  {name}")
        if t.long_tasks:
            grouped: dict[str, list[float]] = defaultdict(list)
            for name, dur in t.long_tasks:
                grouped[name].append(dur)
            rows = sorted(
                ((n, max(ds), sum(ds)/len(ds), len(ds)) for n, ds in grouped.items()),
                key=lambda r: -r[2],  # sort by mean
            )
            out.append(f"  long-task markers grouped (interval >=50ms; up to top 15 names):")
            out.append(f"    {'count':>5}  {'mean':>8}  {'max':>8}  name")
            for name, mx, mean, cnt in rows[:15]:
                out.append(f"    {cnt:>5}  {mean:8.1f}  {mx:8.1f}  {name}")

    return "\n".join(out) + "\n"


# ---------- diff ----------

def _delta_table(a: Counter, b: Counter, top_n: int) -> list[tuple[str, int, int, int]]:
    """Return rows (name, a_count, b_count, delta) sorted by |delta| desc."""
    keys = set(a) | set(b)
    rows = [(k, a.get(k, 0), b.get(k, 0), b.get(k, 0) - a.get(k, 0)) for k in keys]
    rows.sort(key=lambda r: (-abs(r[3]), -max(r[1], r[2])))
    return rows[:top_n]


def _match_threads(a: list[ThreadSummary], b: list[ThreadSummary]) -> list[tuple[ThreadSummary | None, ThreadSummary | None]]:
    """Pair threads by (process_type, name, is_main) so GeckoMain-Parent matches GeckoMain-Parent.

    Multiple content processes get matched in order of sample count desc, since
    pids differ across runs.
    """
    def key(t: ThreadSummary) -> tuple:
        return (t.process_name, t.name, t.is_main)

    a_groups: dict[tuple, list[ThreadSummary]] = defaultdict(list)
    b_groups: dict[tuple, list[ThreadSummary]] = defaultdict(list)
    for t in a:
        a_groups[key(t)].append(t)
    for t in b:
        b_groups[key(t)].append(t)
    for g in a_groups.values():
        g.sort(key=lambda t: -t.sample_count)
    for g in b_groups.values():
        g.sort(key=lambda t: -t.sample_count)

    pairs: list[tuple[ThreadSummary | None, ThreadSummary | None]] = []
    for k in sorted(set(a_groups) | set(b_groups)):
        ga = a_groups.get(k, [])
        gb = b_groups.get(k, [])
        for i in range(max(len(ga), len(gb))):
            pairs.append((ga[i] if i < len(ga) else None, gb[i] if i < len(gb) else None))
    return pairs


def render_diff(a: ProfileSummary, b: ProfileSummary, top_n: int, thread_filter: str | None) -> str:
    out: list[str] = []
    out.append(f"# Firefox profile diff")
    out.append(f"A (baseline):  {a.path}")
    out.append(f"B (candidate): {b.path}")
    out.append("")
    out.append("## meta")
    out.append(f"  duration:     A={_fmt_ms(a.duration_ms)}  B={_fmt_ms(b.duration_ms)}  delta={_fmt_ms(b.duration_ms - a.duration_ms)}")
    out.append(f"  processes:    A={a.process_count}  B={b.process_count}")
    out.append(f"  threads:      A={a.thread_count}  B={b.thread_count}")
    out.append(f"  pages:        A={a.page_count}  B={b.page_count}")
    if a.product != b.product or a.version != b.version or a.platform != b.platform:
        out.append(f"  build A:      {a.product} {a.version} on {a.platform}")
        out.append(f"  build B:      {b.product} {b.version} on {b.platform}")

    # tab diff: match by main URL since tabIDs aren't stable across captures
    a_tabs_by_url: dict[str, Tab] = {t.main_url: t for t in a.tabs if t.main_url}
    b_tabs_by_url: dict[str, Tab] = {t.main_url: t for t in b.tabs if t.main_url}
    common = sorted(set(a_tabs_by_url) & set(b_tabs_by_url))
    only_a_urls = sorted(set(a_tabs_by_url) - set(b_tabs_by_url))
    only_b_urls = sorted(set(b_tabs_by_url) - set(a_tabs_by_url))
    out.append("\n## tabs diff")
    if common:
        out.append(f"  common tabs ({len(common)}):")
        out.append(f"    {'A tabID':>7} {'B tabID':>7}  {'A pids':<18} {'B pids':<18}  pid_change?  url")
        for url in common:
            ta = a_tabs_by_url[url]
            tb = b_tabs_by_url[url]
            pid_change = "yes" if set(ta.pids) != set(tb.pids) else "no"
            short_url = url if len(url) <= 80 else url[:77] + "..."
            out.append(
                f"    {ta.tab_id:>7} {tb.tab_id:>7}  "
                f"{(','.join(ta.pids) or '-')[:18]:<18} {(','.join(tb.pids) or '-')[:18]:<18}  "
                f"{pid_change:<11}  {short_url}"
            )
    for url in only_a_urls:
        ta = a_tabs_by_url[url]
        short = url if len(url) <= 100 else url[:97] + "..."
        out.append(f"  - only in A: tab {ta.tab_id} (pids={','.join(ta.pids) or '-'}) {short}")
    for url in only_b_urls:
        tb = b_tabs_by_url[url]
        short = url if len(url) <= 100 else url[:97] + "..."
        out.append(f"  + only in B: tab {tb.tab_id} (pids={','.join(tb.pids) or '-'}) {short}")

    pairs = _match_threads(a.threads, b.threads)
    if thread_filter:
        flt = thread_filter.lower()
        def _match(t: ThreadSummary | None) -> bool:
            return t is not None and (flt in t.name.lower() or flt in t.process_name.lower())
        pairs = [(x, y) for (x, y) in pairs if _match(x) or _match(y)]

    out.append(f"\n## thread pairing ({len(pairs)} pairs)")
    out.append(f"{'thread':<18} {'process':<18} {'A samp':>8} {'B samp':>8} {'Δsamp':>8} {'A mark':>8} {'B mark':>8} {'Δmark':>8} {'A busy%':>8} {'B busy%':>8}")
    a_dur_ns = max(a.duration_ms, 1e-9) * 1_000_000
    b_dur_ns = max(b.duration_ms, 1e-9) * 1_000_000
    for (x, y) in pairs:
        ref = x or y
        a_s = x.sample_count if x else 0
        b_s = y.sample_count if y else 0
        a_m = x.marker_count if x else 0
        b_m = y.marker_count if y else 0
        a_busy = f"{100*x.cpu_ms/a_dur_ns:5.1f}%" if (x and x.cpu_ms is not None and a.cpu_delta_unit == 'ns') else "-"
        b_busy = f"{100*y.cpu_ms/b_dur_ns:5.1f}%" if (y and y.cpu_ms is not None and b.cpu_delta_unit == 'ns') else "-"
        out.append(
            f"{ref.name[:18]:<18} {ref.process_name[:18]:<18} "
            f"{a_s:>8} {b_s:>8} {b_s-a_s:>+8} {a_m:>8} {b_m:>8} {b_m-a_m:>+8} {a_busy:>8} {b_busy:>8}"
        )

    a_iwid_to_tab: dict[int, Tab] = {iwid: tab for tab in a.tabs for iwid in tab.inner_window_ids}
    b_iwid_to_tab: dict[int, Tab] = {iwid: tab for tab in b.tabs for iwid in tab.inner_window_ids}

    def _thread_tabs(thread: ThreadSummary | None, lookup: dict[int, Tab]) -> str:
        if not thread:
            return ""
        rows: list[str] = []
        seen_tab_ids: set[int] = set()
        url_counts: Counter = Counter()
        for iwid in thread.used_inner_window_ids:
            tab = lookup.get(iwid)
            if tab and tab.tab_id not in seen_tab_ids:
                seen_tab_ids.add(tab.tab_id)
                url_counts[tab.main_url or "?"] += 1
        for url, n in url_counts.items():
            short = url if len(url) <= 70 else url[:67] + "..."
            rows.append(f"{short} (×{n})" if n > 1 else short)
        return ", ".join(rows)

    for (x, y) in pairs:
        ref = x or y
        a_tabs_str = _thread_tabs(x, a_iwid_to_tab)
        b_tabs_str = _thread_tabs(y, b_iwid_to_tab)
        out.append(f"\n## thread: {ref.name} ({ref.process_name}) {'MAIN' if ref.is_main else ''}")
        if a_tabs_str or b_tabs_str:
            if a_tabs_str == b_tabs_str:
                out.append(f"  tabs (A=B): {a_tabs_str}")
            else:
                out.append(f"  tabs in A: {a_tabs_str or '(none)'}")
                out.append(f"  tabs in B: {b_tabs_str or '(none)'}")
        if not x:
            out.append("  (only in B)")
        if not y:
            out.append("  (only in A)")
        a_self = x.self_time if x else Counter()
        b_self = y.self_time if y else Counter()
        a_cat = x.category_self_time if x else Counter()
        b_cat = y.category_self_time if y else Counter()
        a_mk = x.marker_types if x else Counter()
        b_mk = y.marker_types if y else Counter()

        a_cat_total = sum(a_cat.values())
        b_cat_total = sum(b_cat.values())
        if a_cat_total or b_cat_total:
            out.append("  category self-time delta (B - A):")
            for k, av, bv, dv in _delta_table(a_cat, b_cat, top_n):
                a_pct = 100 * av / a_cat_total if a_cat_total else 0.0
                b_pct = 100 * bv / b_cat_total if b_cat_total else 0.0
                out.append(f"    {dv:+6}  ({a_pct:4.1f}%→{b_pct:4.1f}%)  A={av:<5} B={bv:<5}  {k}")
        else:
            out.append("  category self-time: (no categorized frames in either side)")

        a_self_total = sum(a_self.values()) or 1
        b_self_total = sum(b_self.values()) or 1
        out.append(f"  top {top_n} self-time func deltas (B - A; A_total={a_self_total} B_total={b_self_total}):")
        for k, av, bv, dv in _delta_table(a_self, b_self, top_n):
            out.append(f"    {dv:+6}  A={av:<5} B={bv:<5}  {k}")

        out.append(f"  top {top_n} marker count deltas (B - A):")
        for k, av, bv, dv in _delta_table(a_mk, b_mk, top_n):
            out.append(f"    {dv:+7}  A={av:<6} B={bv:<6}  {k}")

        # long tasks: just show new entries in B
        if y and y.long_tasks:
            a_keys = {(n, round(d, -1)) for n, d in (x.long_tasks if x else [])}
            new = [(n, d) for n, d in y.long_tasks if (n, round(d, -1)) not in a_keys][:10]
            if new:
                out.append("  new long-task markers in B (>=50ms, top 10):")
                for n, d in new:
                    out.append(f"    {d:8.1f}ms  {n}")

    return "\n".join(out) + "\n"


# ---------- main ----------

def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="Parse and compare Firefox performance profiles")
    ap.add_argument("paths", nargs="+", help="One profile to summarize, or two profiles to diff (A then B)")
    ap.add_argument("--top", type=int, default=20, help="Top-N rows in tables (default 20)")
    ap.add_argument("--thread", default=None, help="Filter to threads whose name contains this substring")
    args = ap.parse_args(argv)

    if len(args.paths) == 1:
        prof = load_profile(args.paths[0])
        summary = summarize_profile(prof, args.paths[0])
        sys.stdout.write(render_summary(summary, args.top, args.thread))
        return 0
    if len(args.paths) == 2:
        a = summarize_profile(load_profile(args.paths[0]), args.paths[0])
        b = summarize_profile(load_profile(args.paths[1]), args.paths[1])
        sys.stdout.write(render_diff(a, b, args.top, args.thread))
        return 0
    ap.error("provide 1 profile to summarize or 2 to diff")
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
