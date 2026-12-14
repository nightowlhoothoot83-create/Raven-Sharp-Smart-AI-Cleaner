"""Cross-source organisation plan + storage/subscription savings.

Gathers like files together across every drive/account/device, proposes a
logical folder structure and per-file moves. PROPOSALS ONLY: nothing is
deleted, renamed or moved without explicit per-action user permission.
"""
import os
import re
from collections import defaultdict
from datetime import datetime

CATEGORY_RULES = [
    ("Screenshots", r"screenshot|screen[ _-]?shot"),
    ("Receipts & Invoices", r"receipt|invoice|tax[ _-]?invoice|payment|order[ _-]?confirm"),
    ("Finance", r"bank|statement|tax|superannuation|budget|loan|mortgage|centrelink|pay ?slip"),
    ("Legal & ID", r"contract|agreement|lease|licence|license|passport|certificate|legal|court|insurance"),
    ("Work & Business", r"proposal|quote|client|project|business|marketing|resume|cv\b|cover[ _-]?letter"),
    ("Health", r"medical|health|doctor|prescription|medicare|clinic"),
    ("Education", r"assignment|lecture|course|school|university|study|exam"),
]
EXT_CATEGORY = {
    ".jpg": "Photos", ".jpeg": "Photos", ".png": "Photos", ".gif": "Photos",
    ".heic": "Photos", ".webp": "Photos", ".tiff": "Photos",
    ".mp4": "Videos", ".mov": "Videos", ".mkv": "Videos", ".avi": "Videos", ".webm": "Videos",
    ".mp3": "Audio", ".wav": "Audio", ".m4a": "Audio", ".flac": "Audio",
    ".pdf": "Documents", ".docx": "Documents", ".doc": "Documents", ".txt": "Documents",
    ".md": "Documents", ".rtf": "Documents", ".odt": "Documents",
    ".xlsx": "Spreadsheets", ".xls": "Spreadsheets", ".csv": "Spreadsheets",
    ".pptx": "Presentations", ".ppt": "Presentations",
    ".zip": "Archives", ".rar": "Archives", ".7z": "Archives", ".tar": "Archives", ".gz": "Archives",
    ".exe": "Installers", ".msi": "Installers", ".dmg": "Installers", ".apk": "Installers",
    ".psd": "Design", ".ai": "Design", ".svg": "Design", ".fig": "Design",
    ".py": "Code", ".js": "Code", ".ts": "Code", ".html": "Code", ".css": "Code", ".json": "Code",
}


def categorize(file):
    name = (file.get("name") or "").lower()
    text = (file.get("text_preview") or "")[:500].lower()
    for label, pattern in CATEGORY_RULES:
        if re.search(pattern, name) or re.search(pattern, text):
            return f"Documents/{label}"
    ext = os.path.splitext(name)[1]
    base = EXT_CATEGORY.get(ext)
    mime = file.get("mime_type") or ""
    if not base:
        if mime.startswith("image/"):
            base = "Photos"
        elif mime.startswith("video/"):
            base = "Videos"
        elif mime.startswith("audio/"):
            base = "Audio"
        else:
            base = "Other"
    if base in ("Photos", "Videos"):
        when = None
        try:
            when = datetime.fromisoformat(str(file.get("created_at")).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            pass
        if when:
            return f"{base}/{when.year}/{when.year}-{when.month:02d}"
    return base


def organization_plan(files, revision_plan=None, current_storage_gb=None,
                      current_monthly_aud=None):
    """Proposed structure + moves + GB freed + subscription saving estimate."""
    folders = defaultdict(lambda: {"file_count": 0, "bytes": 0, "sources": set()})
    moves, by_source = [], defaultdict(lambda: {"file_count": 0, "bytes": 0})
    total_bytes = 0
    for f in files:
        folder = categorize(f)
        size = f.get("size") or 0
        total_bytes += size
        folders[folder]["file_count"] += 1
        folders[folder]["bytes"] += size
        folders[folder]["sources"].add(f.get("source") or "internal")
        by_source[f.get("source") or "internal"]["file_count"] += 1
        by_source[f.get("source") or "internal"]["bytes"] += size
        current_path = f.get("name") or ""
        if not current_path.startswith(folder + "/"):
            moves.append({
                "file_id": f["id"], "name": f.get("name"), "source": f.get("source"),
                "source_id": f.get("source_id"), "from": current_path,
                "to_folder": folder, "size": size,
                "requires_approval": True, "status": "proposed_only",
            })
    recoverable = (revision_plan or {}).get("space_recoverable", 0)
    gb = lambda b: round(b / 1_000_000_000, 3)
    savings = {
        "total_gb_scanned": gb(total_bytes),
        "gb_recoverable": gb(recoverable),
        "percent_recoverable": round(100 * recoverable / total_bytes, 1) if total_bytes else 0,
        "note": "Estimate only. Actual freed space depends on which removals you approve and provider trash/recycle-bin emptying.",
    }
    if current_storage_gb and current_monthly_aud:
        remaining = max(0.0, current_storage_gb - gb(recoverable))
        # Illustrative tier ladder; user must check their provider's prices.
        ladder = [(15, 0), (100, 2.99), (200, 4.49), (2000, 12.99)]
        next_tier = next((t for t in ladder if remaining <= t[0]), None)
        savings.update({
            "current_storage_gb": current_storage_gb,
            "current_monthly_aud": current_monthly_aud,
            "estimated_remaining_gb": round(remaining, 3),
            "possible_tier_gb": next_tier[0] if next_tier else None,
            "possible_monthly_aud": next_tier[1] if next_tier else None,
            "possible_saving_aud_per_month": round(max(0.0, current_monthly_aud - next_tier[1]), 2) if next_tier else 0,
            "possible_saving_aud_per_year": round(max(0.0, current_monthly_aud - next_tier[1]) * 12, 2) if next_tier else 0,
            "pricing_note": "Illustrative AUD tier prices — check your Google One / Microsoft 365 / Dropbox plan before downgrading. Downgrading is your decision; nothing is changed automatically.",
        })
    return {
        "folder_structure": [
            {"folder": name, "file_count": v["file_count"], "gb": gb(v["bytes"]),
             "sources": sorted(v["sources"])}
            for name, v in sorted(folders.items())],
        "by_source": {k: {"file_count": v["file_count"], "gb": gb(v["bytes"])}
                      for k, v in sorted(by_source.items())},
        "proposed_moves": moves,
        "proposed_move_count": len(moves),
        "permission_rule": "No file is deleted, renamed or moved without your explicit approval for that action.",
        "savings": savings,
    }
