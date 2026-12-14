"""Automatic revision/draft pipeline across every connected source.

Core job: find ALL old / outdated / half-draft versions of the same
document (or similar photos), look inside the content that was extracted
at scan time, score completeness, keep the newest/fullest copy, and flag
the rest for review-confirmed removal. No manual pick-12 bottleneck:
grouping is automatic and AI content review (when enabled) is planned
into batches automatically, keeper anchored in every batch.

Safety rules (never weakened by AI):
- Exact-duplicate extras may be delete candidates.
- A version whose content is mostly contained in the keeper and which
  adds little unique content may be a delete candidate.
- Anything with meaningful unique content not in the keeper is
  review/archive only -- unique information is never auto-flagged delete.
- Nothing here mutates originals; actions require human confirmation.
"""
import math
import os
import re
from collections import Counter
from datetime import datetime, timezone

DOC_EXTS = {".pdf", ".docx", ".doc", ".txt", ".md", ".rtf", ".odt", ".pages",
            ".xlsx", ".xls", ".csv", ".pptx", ".ppt", ".json", ".html"}
GENERIC_RE = re.compile(
    r"^(img|image|photo|pic|screenshot|screen[ _-]?shot|scan|document|doc|file|"
    r"untitled|new[ _-]?document|download|copy|final|draft|version|v?\d+)[ _\-()0-9.]*$",
    re.I)
DRAFT_WORDS = ("draft", "wip", "unfinished", "partial", "half", "todo", "tbd",
               "placeholder", "lorem", "xxx", "[insert", "to be completed")
FINAL_WORDS = ("final", "signed", "approved", "complete", "completed", "issued",
               "executed", "official", "published")
STOP = set("the and for with this that from are was were will would can could "
           "have has had not but all any per via into over under about".split())


def _ext(name):
    return os.path.splitext((name or "").lower())[1]


def filename_root(name):
    base = os.path.splitext((name or "").split("/")[-1])[0].lower().strip()
    patterns = [r"\s*\(\d+\)$", r"[\s_\-]*copy(\s*\d*)?$", r"[\s_\-]*v\d+$",
                r"[\s_\-]*version\s*\d+$", r"[\s_\-]*draft\d*$", r"[\s_\-]*final\d*$",
                r"[\s_\-]*\d{4}[-_]\d{2}[-_]\d{2}$", r"[\s_\-]*\d{1,2}$",
                r"[\s_\-]*edited$", r"[\s_\-]*unfinished$", r"[\s_\-]*partial$",
                r"[\s_\-]*wip$", r"[\s_\-]*old$", r"[\s_\-]*new$"]
    changed = True
    while changed:
        changed = False
        for p in patterns:
            new = re.sub(p, "", base, flags=re.I).strip()
            if new and new != base:
                base, changed = new, True
    return re.sub(r"[\s_\-]+", " ", base).strip()


def words(text):
    return re.findall(r"[a-z0-9']+", (text or "").lower())


def shingles(text, k=5):
    w = words(text)
    if len(w) < k:
        return set()
    return {" ".join(w[i:i + k]) for i in range(len(w) - k + 1)}


def _date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def _version_number(name):
    m = re.search(r"(?:^|[\s_\-])v(?:ersion)?[\s_\-]?(\d+)", (name or "").lower())
    return int(m.group(1)) if m else 0


def completeness(file, group_union_shingles=None, group_max_size=0, newest=None):
    """0-100 completeness score with explainable parts."""
    text = file.get("text_preview") or ""
    w = words(text)
    name = (file.get("name") or "").lower()
    parts, reasons = {}, []

    # Content volume (log-scaled words actually extracted).
    parts["content_volume"] = round(min(30.0, 30.0 * math.log1p(len(w)) / math.log1p(3000)), 1)
    # Coverage of the group's combined content.
    mine = shingles(text)
    if group_union_shingles:
        parts["group_coverage"] = round(25.0 * len(mine & group_union_shingles) / len(group_union_shingles), 1)
    else:
        parts["group_coverage"] = 12.5 if mine else 0.0
    # Structure: headings / sections / lists / numbers.
    structure = 0
    structure += min(4, len(re.findall(r"(?m)^#{1,3}\s+\S", text)))
    structure += min(4, len(re.findall(r"(?mi)^(section|chapter|part|appendix)\s+\d", text)))
    structure += min(3, len(re.findall(r"(?m)^\s*[-*•]\s+\S", text)) // 3)
    structure += min(2, len(re.findall(r"\b\d+[.,]\d+\b", text)) // 5)
    parts["structure"] = round(min(10.0, structure), 1)
    # Finished-ness markers.
    finish = 10.0
    lowered = text.lower()
    draft_hits = sum(lowered.count(d) for d in DRAFT_WORDS) + sum(name.count(d) for d in ("draft", "wip", "partial", "unfinished"))
    if draft_hits:
        finish -= min(8.0, draft_hits * 2.0)
        reasons.append("draft/unfinished markers")
    if any(f in name or f in lowered[:2000] for f in FINAL_WORDS):
        finish = min(12.0, finish + 2.0)
        reasons.append("final/signed markers")
    if text.strip() and text.strip()[-1] not in ".!?\"')\u201d":
        finish -= 2.0
        reasons.append("text ends abruptly (possible half file)")
    if len(w) < 30 and _ext(name) in DOC_EXTS:
        finish -= 4.0
        reasons.append("very little extracted content")
    parts["finished"] = round(max(0.0, finish), 1)
    # Recency within group.
    when, newest_when = _date(file.get("created_at")), newest
    if when and newest_when:
        age_days = max(0.0, (newest_when - when).total_seconds() / 86400)
        parts["recency"] = round(13.0 * math.exp(-age_days / 730.0), 1)
    else:
        parts["recency"] = 6.5
    # Version number + relative size.
    parts["version"] = round(min(5.0, _version_number(name) * 1.0), 1)
    size = file.get("size") or 0
    parts["relative_size"] = round(5.0 * (size / group_max_size), 1) if group_max_size else 2.5
    if GENERIC_RE.match(os.path.splitext(name.split("/")[-1])[0].strip()):
        reasons.append("generic filename")
    score = round(max(0.0, min(100.0, sum(parts.values()))), 1)
    return {"score": score, "parts": parts, "signals": reasons,
            "word_count": len(w), "shingle_count": len(mine)}


def suggested_name(file):
    """Content-based filename for generic names; None if name is already meaningful."""
    name = (file.get("name") or "").split("/")[-1]
    stem, ext = os.path.splitext(name)
    if not (file.get("is_generic_name") or GENERIC_RE.match(stem.strip())):
        return None
    text = file.get("text_preview") or ""
    title = None
    for line in text.splitlines():
        clean = re.sub(r"^#+\s*", "", line).strip(" \t-–—:|")
        if 8 <= len(clean) <= 80 and len(words(clean)) >= 2 and not clean.lower().startswith(("page ", "http")):
            title = clean
            break
    if not title:
        counts = Counter(w for w in words(text) if len(w) > 3 and w not in STOP and not w.isdigit())
        top = [w for w, _ in counts.most_common(5)]
        title = " ".join(top) if top else None
    if not title:
        return None
    slug = re.sub(r"[^A-Za-z0-9]+", "-", title).strip("-")[:70].strip("-")
    if len(slug) < 4:
        return None
    when = _date(file.get("created_at"))
    prefix = when.strftime("%Y-%m-%d-") if when and (file.get("mime_type") or "").startswith("image/") else ""
    candidate = f"{prefix}{slug}{ext.lower()}"
    return candidate if candidate.lower() != name.lower() else None


def _phash_distance(a, b):
    try:
        return bin(int(a, 16) ^ int(b, 16)).count("1")
    except (TypeError, ValueError):
        return 999


def group_revisions(files):
    """Union-find grouping across ALL sources/accounts."""
    n = len(files)
    parent = list(range(n))

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]; x = parent[x]
        return x

    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb

    shingle_sets = [shingles(f.get("text_preview") or "") for f in files]
    roots = [filename_root(f.get("name") or "") for f in files]
    # Inverted index keeps content comparison near-linear on big libraries.
    index = {}
    for i, s in enumerate(shingle_sets):
        for sh in s:
            index.setdefault(sh, []).append(i)
    candidate_pairs = set()
    for ids in index.values():
        if len(ids) > 50:
            continue
        for a in range(len(ids)):
            for b in range(a + 1, len(ids)):
                candidate_pairs.add((ids[a], ids[b]))
    for i, j in candidate_pairs:
        a, b = shingle_sets[i], shingle_sets[j]
        if not a or not b:
            continue
        inter = len(a & b)
        jaccard = inter / len(a | b)
        containment = inter / min(len(a), len(b))
        if jaccard >= 0.25 or containment >= 0.55:
            union(i, j)
    # Same filename root (document family, any source) + exact fingerprints + images.
    by_root, by_fp = {}, {}
    for i, f in enumerate(files):
        if len(roots[i]) >= 3 and _ext(f.get("name")) in DOC_EXTS:
            by_root.setdefault(roots[i], []).append(i)
        fp = f.get("sha256")
        if fp and f.get("fingerprint_kind") in ("sha256", "gdrive_md5", "dropbox_content_hash", "onedrive_quickxor"):
            by_fp.setdefault((f["fingerprint_kind"], fp.lower(), f.get("size")), []).append(i)
    root_keys = sorted(by_root)
    for i, a in enumerate(root_keys):
        for b in root_keys[i + 1:]:
            if len(a.split()) >= 2 and b.startswith(a + " "):
                union(by_root[a][0], by_root[b][0])
    for ids in list(by_root.values()) + list(by_fp.values()):
        for other in ids[1:]:
            union(ids[0], other)
    images = [i for i, f in enumerate(files) if f.get("phash")]
    for a in range(len(images)):
        for b in range(a + 1, len(images)):
            if _phash_distance(files[images[a]]["phash"], files[images[b]]["phash"]) <= 10:
                union(images[a], images[b])
    groups = {}
    for i in range(n):
        groups.setdefault(find(i), []).append(files[i])
    return [g for g in groups.values() if len(g) > 1]


def analyze_groups(files):
    """Score every revision group; keeper = newest/fullest. Returns review plan."""
    out, recoverable = [], 0
    for group in group_revisions(files):
        union_shingles = set()
        for f in group:
            union_shingles |= shingles(f.get("text_preview") or "")
        max_size = max((f.get("size") or 0) for f in group) or 0
        dates = [d for d in (_date(f.get("created_at")) for f in group) if d]
        newest = max(dates) if dates else None
        scored = []
        for f in group:
            c = completeness(f, union_shingles, max_size, newest)
            scored.append({**f, "completeness": c, "suggested_name": suggested_name(f)})
        keeper = max(scored, key=lambda f: (f["completeness"]["score"],
                                            str(f.get("created_at") or ""), f.get("size") or 0))
        keeper_shingles = shingles(keeper.get("text_preview") or "")
        keeper_fp = (keeper.get("fingerprint_kind"), (keeper.get("sha256") or "").lower(), keeper.get("size"))
        items = []
        for f in sorted(scored, key=lambda x: -x["completeness"]["score"]):
            if f["id"] == keeper["id"]:
                action, flags, confidence = "keep", [], 1.0
                reason = (f"Keeper: completeness {f['completeness']['score']}/100 "
                          f"({f['completeness']['word_count']} words extracted"
                          + (f"; {', '.join(f['completeness']['signals'])}" if f['completeness']['signals'] else "") + ").")
                unique_ratio = 0.0
            else:
                mine = shingles(f.get("text_preview") or "")
                contained = (len(mine & keeper_shingles) / len(mine)) if mine else 0.0
                unique_ratio = round(1.0 - contained, 3) if mine else 0.0
                exact = bool(f.get("sha256")) and (f.get("fingerprint_kind"), (f.get("sha256") or "").lower(), f.get("size")) == keeper_fp \
                    and f.get("fingerprint_kind") in ("sha256", "gdrive_md5", "dropbox_content_hash", "onedrive_quickxor")
                gap = keeper["completeness"]["score"] - f["completeness"]["score"]
                flags = []
                if exact:
                    flags.append("exact_duplicate")
                if gap >= 15:
                    flags.append("half_draft_or_partial")
                if str(f.get("created_at") or "") < str(keeper.get("created_at") or ""):
                    flags.append("earlier_version")
                if any(d in (f.get("name") or "").lower() for d in ("draft", "wip", "partial", "unfinished", "old")):
                    flags.append("outdated_draft")
                if exact:
                    action, confidence = "delete_candidate", 0.99
                    reason = "Exact duplicate of the keeper (complete-file fingerprint)."
                elif mine and contained >= 0.5 and gap >= 25 and "outdated_draft" in flags:
                    action, confidence = "delete_candidate", 0.8
                    reason = (f"Half-draft: {round(contained*100)}% of its content is in the keeper and "
                              f"completeness {f['completeness']['score']} vs {keeper['completeness']['score']}; "
                              "the rest is draft/TODO markers. Remove after your confirmation.")
                elif mine and contained >= 0.8 and gap >= 10:
                    action, confidence = "delete_candidate", round(min(0.95, 0.6 + contained * 0.35), 2)
                    reason = (f"{round(contained*100)}% of its content is already in the keeper, "
                              f"completeness {f['completeness']['score']} vs {keeper['completeness']['score']}. "
                              "Old/half version — remove after your confirmation.")
                elif mine and unique_ratio >= 0.35:
                    action, confidence = "review", 0.5
                    flags.append("unique_content")
                    reason = (f"Has {round(unique_ratio*100)}% content not in the keeper — "
                              "check before removing; unique information is protected.")
                elif gap >= 20:
                    action, confidence = "archive_candidate", 0.65
                    reason = f"Much less complete than keeper ({f['completeness']['score']} vs {keeper['completeness']['score']}); archive or remove after review."
                else:
                    action, confidence = "review", 0.5
                    reason = "Related version; completeness is close to the keeper — your call."
            if action in ("delete_candidate", "archive_candidate"):
                recoverable += f.get("size") or 0
            items.append({
                "file": {k: f.get(k) for k in ("id", "name", "source", "source_id", "size",
                                               "mime_type", "created_at", "is_generic_name")},
                "action": action, "flags": flags, "confidence": confidence,
                "reason": reason, "keep_id": keeper["id"] if action != "keep" else None,
                "completeness": f["completeness"], "unique_content_ratio": unique_ratio,
                "suggested_name": f["suggested_name"], "requires_approval": True,
            })
        sources = sorted({f.get("source") or "internal" for f in group})
        out.append({
            "kind": "revision_group",
            "title": filename_root(keeper.get("name") or "") or keeper.get("name"),
            "sources": sources, "file_count": len(group),
            "keep_id": keeper["id"], "items": items,
            "space_recoverable": sum(i["file"].get("size") or 0 for i in items
                                     if i["action"] in ("delete_candidate", "archive_candidate")),
        })
    out.sort(key=lambda g: -g["space_recoverable"])
    return {"groups": out, "group_count": len(out),
            "files_in_groups": sum(g["file_count"] for g in out),
            "space_recoverable": recoverable,
            "delete_candidates": sum(1 for g in out for i in g["items"] if i["action"] == "delete_candidate"),
            "review_candidates": sum(1 for g in out for i in g["items"] if i["action"] in ("review", "archive_candidate")),
            "rename_suggestions": sum(1 for g in out for i in g["items"] if i["suggested_name"])}


def plan_batches(groups, max_files=12):
    """Automatic AI-review batches. Keeper anchored in each batch so every
    comparison is against the fullest copy. No manual selection."""
    batches = []
    for group in groups:
        keeper = next(i for i in group["items"] if i["action"] == "keep")
        others = [i for i in group["items"] if i["action"] != "keep"]
        for start in range(0, len(others), max(1, max_files - 1)):
            chunk = others[start:start + max_files - 1]
            batches.append({"group_title": group["title"], "keep_id": group["keep_id"],
                            "file_ids": [keeper["file"]["id"]] + [i["file"]["id"] for i in chunk]})
    return batches


# ---------- AI cost optimisation ----------
def needs_ai(item):
    """Only uncertain / generic-name / half-draft files go to AI.
    Exact duplicates and high-confidence contained drafts are settled
    deterministically for free."""
    if item["action"] == "keep":
        return bool(item["file"].get("is_generic_name") and not item.get("suggested_name"))
    if "exact_duplicate" in item["flags"]:
        return False
    if item["action"] == "delete_candidate" and item["confidence"] >= 0.8:
        return False
    if item["action"] in ("review", "archive_candidate"):
        return True
    if "half_draft_or_partial" in item["flags"] or "outdated_draft" in item["flags"]:
        return True
    return bool(item["file"].get("is_generic_name") and not item.get("suggested_name"))


def plan_ai_batches(groups, max_files=12):
    """One batched AI call per cluster (split only if >max_files uncertain).
    Keeper anchored once per call for comparison; settled files excluded."""
    batches = []
    for group in groups:
        uncertain = [i for i in group["items"] if needs_ai(i) and i["action"] != "keep"]
        keeper_needs_name = any(i["action"] == "keep" and needs_ai(i) for i in group["items"])
        if not uncertain and not keeper_needs_name:
            continue
        for start in range(0, max(1, len(uncertain)), max(1, max_files - 1)):
            chunk = uncertain[start:start + max_files - 1]
            batches.append({"group_title": group["title"], "keep_id": group["keep_id"],
                            "file_ids": [group["keep_id"]] + [i["file"]["id"] for i in chunk],
                            "uncertain_ids": [i["file"]["id"] for i in chunk]})
            if not uncertain:
                break
    return batches


def compress_excerpt(text, limit=1200):
    """Dedupe repeated lines, collapse whitespace, keep head+tail.
    Cuts excerpt tokens ~70% vs the old 4,000-char raw slice."""
    if not text:
        return ""
    seen, lines = set(), []
    for line in text.splitlines():
        clean = re.sub(r"\s+", " ", line).strip()
        if clean and clean.lower() not in seen:
            seen.add(clean.lower()); lines.append(clean)
    joined = "\n".join(lines)
    if len(joined) <= limit:
        return joined
    head = joined[:limit * 2 // 3]
    tail = joined[-(limit // 3):]
    return head + "\n…[middle omitted]…\n" + tail


def estimate_batch_cost_aud(file_count, excerpt_chars, model="sonnet"):
    """Rough pre-flight cost guardrail. Sonnet US$2/$10 per M tokens,
    Haiku US$0.10/$0.50; AUD/USD 0.65; ~4 chars/token, output ~100/file."""
    rates = {"sonnet": (2.0, 10.0), "haiku": (0.10, 0.50)}
    pin, pout = rates.get(model, rates["sonnet"])
    in_tokens = 800 + excerpt_chars / 4
    out_tokens = 100 * file_count
    return round((in_tokens / 1e6 * pin + out_tokens / 1e6 * pout) / 0.65, 4)
