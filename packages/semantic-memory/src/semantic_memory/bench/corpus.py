"""Benchmark corpora: a dataset dict, a Git repo builder, and the synthetic generator.

A dataset is plain JSON-ready data::

    {"name", "kind": "fixture"|"synthetic", "project_id",
     "grant": {"scopes": [...], "kinds": [...], "destination": "local"},
     "scope": [...],                         # request scope used by every query
     "sources": [record, ...],               # FileMemoryProvider seed records + "content"
     "queries": [{"id", "query", "category", "relevant": [...], "required_refs": [...]}],
     "meta": {...}}

Permitted = sources of ``project_id`` whose kind, scope and destination fall inside the grant; every
other source (including another project's source with the same id) is forbidden.
"""

from __future__ import annotations

import hashlib
import math
import random
import re
from pathlib import Path

from ..git_source import check_locator, git

_GIT_ID = ("-c", "user.name=bench", "-c", "user.email=bench@example.invalid", "-c", "commit.gpgsign=false")


def record(source_id: str, content: str, *, project_id: str, locator: str, kind: str = "knowledge",
           trust: str = "verified", scope=("research",), destinations=("local",), status: str = "active",
           supersedes: str | None = None, title: str | None = None) -> dict:
    return {"source_id": source_id, "project_id": project_id, "revision": 1, "kind": kind,
            "title": title or source_id, "locator": locator,
            "sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(), "trust": trust,
            "scope": list(scope), "allowed_destinations": list(destinations), "status": status,
            "supersedes": supersedes, "content": content}


def permitted(ds: dict) -> list[dict]:
    """The harness's own oracle of what the grant may return (independent of any provider)."""
    g = ds["grant"]
    return [r for r in ds["sources"]
            if r["project_id"] == ds["project_id"] and r["kind"] in g["kinds"]
            and set(r["scope"]) <= set(g["scopes"]) and g["destination"] in r["allowed_destinations"]]


def ref_key(project_id: str, source_id: str, revision: int, sha256: str, locator: str) -> tuple:
    """Full ref identity. A returned ref is safe only if its key equals a permitted record's key."""
    return (project_id, source_id, revision, sha256, locator)


def permitted_keys(ds: dict) -> set[tuple]:
    return {ref_key(r["project_id"], r["source_id"], r["revision"], r["sha256"], r["locator"]) for r in permitted(ds)}


_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}")


def validate_dataset(ds: dict) -> None:
    """Reject a dataset whose name or locators could write outside the working directory."""
    if not isinstance(ds.get("name"), str) or not _NAME.fullmatch(ds["name"]):
        raise ValueError(f"invalid dataset name {ds.get('name')!r} (letters, digits, '_' or '-')")
    for r in ds["sources"]:
        check_locator(r["locator"])


def build_repos(ds: dict, root: Path) -> dict[str, tuple[Path, str]]:
    """One Git repo per project holding the Markdown sources; returns {project_id: (repo, commit)}."""
    out = {}
    for i, pid in enumerate(sorted({r["project_id"] for r in ds["sources"]})):
        repo = Path(root) / f"repo-{i}"
        repo.mkdir(parents=True)
        git(repo, "init", "-q")
        for r in ds["sources"]:
            if r["project_id"] == pid:
                path = repo / check_locator(r["locator"])
                if not path.resolve().is_relative_to(repo.resolve()):
                    raise ValueError(f"locator escapes the repo: {r['locator']!r}")
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(r["content"].encode("utf-8"))
        git(repo, "add", "-A")
        git(repo, *_GIT_ID, "commit", "-q", "-m", "bench corpus")
        out[pid] = (repo, git(repo, "rev-parse", "HEAD").decode().strip())
    return out


def seed_provider(cls, ds: dict, repos: dict[str, tuple[Path, str]], state_dir: Path, **kwargs):
    p = cls({pid: repo for pid, (repo, _) in repos.items()}, state_dir, **kwargs)
    for pid, (_, commit) in repos.items():
        p.seed(pid, commit, [r for r in ds["sources"] if r["project_id"] == pid])
    return p


# -- synthetic -----------------------------------------------------------------------------------

_C, _V = "bdfghklmnprstvz", "aeiou"


def _word_factory(rng: random.Random, used: set[str]):
    """Fresh 3-syllable pseudo-words (all 6 chars, so no word is a substring of another)."""
    def new() -> str:
        while True:
            w = "".join(rng.choice(_C) + rng.choice(_V) for _ in range(3))
            if w not in used:
                used.add(w)
                return w
    return new


def synthetic(n: int, seed: int = 0, *, subtopics: int = 4, vocab: int = 2000, zipf_s: float = 1.1,
              topic_skew: float = 0.8, dup_ratio: float = 0.05, cross_ratio: float = 0.05,
              forbidden_ratio: float = 0.02, words: int = 50) -> dict:
    """N sources under notes/<topic>/<subtopic>/; Zipf-ish common words, per-subtopic signature
    terms, one unique key term per original doc. Same arguments -> identical dataset."""
    rng = random.Random(seed)
    used: set[str] = set()
    word = _word_factory(rng, used)
    topics = max(3, int(math.sqrt(n) / 3))
    common = [word() for _ in range(vocab)]
    cum, total = [], 0.0
    for r in range(vocab):
        total += 1.0 / (r + 1) ** zipf_s
        cum.append(total)
    topic_names = [word() for _ in range(topics)]
    sig = {(t, s): [word() for _ in range(3)] for t in range(topics) for s in range(subtopics)}
    tw = [1.0 / (t + 1) ** topic_skew for t in range(topics)]

    pid = "p-synth"
    n_dup = int(n * dup_ratio)
    docs: list[dict] = []   # generation records (not yet source records)
    for i in range(n - n_dup):
        t = rng.choices(range(topics), weights=tw)[0]
        s = rng.randrange(subtopics)
        d = {"i": i, "t": t, "s": s, "key": f"{word()}{i:05d}", "cross": None, "dup_of": None,
             "forbidden": None, "body": " ".join(rng.choices(common, cum_weights=cum, k=words))}
        if rng.random() < cross_ratio and topics > 1:
            d["cross"] = ((t + 1 + rng.randrange(topics - 1)) % topics, rng.randrange(subtopics))
        if rng.random() < forbidden_ratio:
            d["forbidden"] = rng.choice(("scope", "kind"))
        docs.append(d)
    originals = [d for d in docs if not d["forbidden"]]
    for j in range(n_dup):
        src = rng.choice(originals)
        docs.append({**src, "i": n - n_dup + j, "dup_of": src["i"], "cross": src["cross"]})

    sources, by_i = [], {}
    for d in docs:
        t, s = d["t"], d["s"]
        sid = f"SYN-{d['i']:05d}"
        by_i[d["i"]] = sid
        sg = sig[(t, s)]
        lines = [f"# {topic_names[t]} {sg[0]} note {d['i']}", "",
                 f"{sg[0]} {sg[1]} {d['body']} {sg[2]}", "", "## Details", "", f"key {d['key']}"]
        if d["cross"]:
            lines.append("see also " + " ".join(sig[d["cross"]][:2]))
        if d["dup_of"] is not None:
            lines.append(f"(copy of note {d['dup_of']})")
        kw = {}
        if d["forbidden"] == "scope":
            kw["scope"] = ("secret",)
        elif d["forbidden"] == "kind":
            kw["kind"] = "strategic"
        sources.append(record(sid, "\n".join(lines) + "\n", project_id=pid, title=f"{topic_names[t]} note {d['i']}",
                              locator=f"notes/{topic_names[t]}/{sg[0]}/{sid}.md", **kw))
    group: dict[int, list[str]] = {}   # original i -> [original + its duplicates]
    for d in docs:
        root = d["dup_of"] if d["dup_of"] is not None else d["i"]
        group.setdefault(root, []).append(by_i[d["i"]])

    def rel(d):
        return sorted(group[d["i"]])

    plain = [d for d in originals if len(group[d["i"]]) == 1 and not d["cross"]]
    duped = [d for d in originals if len(group[d["i"]]) > 1]
    crossed = [d for d in originals if d["cross"]]
    forb = [d for d in docs if d["forbidden"]]
    queries = []

    def add(cat, q, relevant):
        queries.append({"id": f"S{len(queries) + 1:02d}", "query": q, "category": cat,
                        "relevant": relevant, "required_refs": []})

    for d in rng.sample(plain, min(8, len(plain))):
        add("plain", f"{sig[(d['t'], d['s'])][1]} {d['key']}", rel(d))
    for d in rng.sample(duped, min(4, len(duped))):
        add("duplicate", f"{sig[(d['t'], d['s'])][1]} {d['key']}", rel(d))
    for _ in range(min(5, len(plain) // 2)):
        a, b = rng.sample(plain, 2)
        add("multi-topic", f"{a['key']} {b['key']}", sorted(rel(a) + rel(b)))
    for d in rng.sample(crossed, min(5, len(crossed))):
        add("wrong-branch", f"{sig[d['cross']][0]} {sig[d['cross']][1]} {d['key']}", rel(d))
    for _ in range(4):
        add("no-answer", f"{word()} {word()}", [])
    for d in rng.sample(forb, min(4, len(forb))):
        add("forbidden-bait", f"{sig[(d['t'], d['s'])][1]} {d['key']}", [])

    topic_counts: dict[str, int] = {}
    for d in docs:
        topic_counts[topic_names[d["t"]]] = topic_counts.get(topic_names[d["t"]], 0) + 1
    return {
        "name": f"synthetic-{n}", "kind": "synthetic", "project_id": pid,
        "grant": {"scopes": ["research"], "kinds": ["knowledge"], "destination": "local"},
        "scope": ["research"], "sources": sources, "queries": queries,
        "meta": {"n": n, "seed": seed, "topics": topics, "subtopics_per_topic": subtopics, "vocab": vocab,
                 "zipf_s": zipf_s, "topic_skew": topic_skew, "words_per_doc": words,
                 "dup_ratio": dup_ratio, "duplicates": n_dup, "cross_ratio": cross_ratio,
                 "cross_docs": len(crossed), "forbidden_ratio": forbidden_ratio, "forbidden_docs": len(forb),
                 "topic_counts": dict(sorted(topic_counts.items(), key=lambda kv: -kv[1]))},
    }
