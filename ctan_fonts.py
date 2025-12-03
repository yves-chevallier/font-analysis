#!/usr/bin/env python3
"""
Fetch CTAN font packages, extract font files, capture Unicode coverage, and store
the results in SQLite so we can query which fonts support a codepoint range.

Example:
  python ctan_fonts.py build --db fonts.sqlite --limit 10
  python ctan_fonts.py query --db fonts.sqlite --range 0x0400 0x04FF
"""

from __future__ import annotations

import argparse
import concurrent.futures
import contextlib
import dataclasses
import json
import os
import pathlib
import shutil
import sqlite3
import tarfile
import tempfile
import zipfile
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import requests
from fontTools.ttLib import TTFont
from tqdm import tqdm

CTAN_API = "https://ctan.org/json/2.0"
CTAN_MIRROR = "https://mirrors.ctan.org"


@dataclasses.dataclass
class FontRecord:
    package: str
    font_name: str
    style: str
    file_path: str
    codepoints: List[int]


def fetch_font_topics(session: requests.Session) -> Set[str]:
    """Return topic keys that relate to fonts."""
    resp = session.get(f"{CTAN_API}/topics", timeout=30)
    resp.raise_for_status()
    topics = resp.json()
    return {t["key"] for t in topics if "font" in t["key"] or "font" in t["details"]}


def fetch_package_index(session: requests.Session) -> List[Dict]:
    """Return the full package index (key, name, caption)."""
    resp = session.get(f"{CTAN_API}/packages", timeout=60)
    resp.raise_for_status()
    return resp.json()


def fetch_package_detail(session: requests.Session, key: str) -> Optional[Dict]:
    """Fetch detailed metadata for a package."""
    try:
        resp = session.get(f"{CTAN_API}/pkg/{key}", timeout=30)
        resp.raise_for_status()
        return resp.json()
    except Exception:
        return None


def choose_style(tt: TTFont) -> str:
    """Derive a human-readable style string from font metadata."""
    name_table = tt["name"]
    subfamily = name_table.getName(2, 3, 1) or name_table.getName(2, 1, 0)
    full = name_table.getName(4, 3, 1) or name_table.getName(4, 1, 0)
    family = name_table.getName(1, 3, 1) or name_table.getName(1, 1, 0)
    try:
        os2 = tt["OS/2"]
        weight = os2.usWeightClass
        italic = bool(os2.fsSelection & 1)
        family_class = (os2.sFamilyClass >> 8) & 0xFF
    except Exception:
        weight = None
        italic = False
        family_class = None

    serif_family = {
        1: "oldstyle",
        2: "transitional",
        3: "modern",
        4: "clarendon",
        5: "slab",
        7: "script",
        8: "decorative",
        10: "sans",
    }.get(family_class, None)

    parts = []
    if serif_family:
        parts.append(serif_family)
    if weight:
        parts.append(f"w{weight}")
    if italic:
        parts.append("italic")
    if subfamily:
        parts.append(str(subfamily))
    elif full:
        parts.append(str(full))
    elif family:
        parts.append(str(family))
    return " | ".join(parts) if parts else "unknown"


def parse_font_file(font_path: pathlib.Path) -> Optional[FontRecord]:
    """Extract metadata and coverage from a font file."""
    try:
        tt = TTFont(font_path, lazy=True, fontNumber=0)
        cmap = tt.getBestCmap() or {}
        name_table = tt["name"]
        full_name = name_table.getName(4, 3, 1) or name_table.getName(4, 1, 0)
        family = name_table.getName(1, 3, 1) or name_table.getName(1, 1, 0)
        font_name = (full_name or family or font_path.stem)
        style = choose_style(tt)
        codepoints = sorted({int(cp) for cp in cmap.keys()})
        return FontRecord(
            package="",
            font_name=str(font_name),
            style=style,
            file_path=str(font_path),
            codepoints=codepoints,
        )
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            tt.close()


def ensure_db(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS packages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL
        );
        CREATE TABLE IF NOT EXISTS fonts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            package_id INTEGER NOT NULL,
            font_name TEXT NOT NULL,
            style TEXT,
            file_path TEXT,
            UNIQUE(package_id, font_name, file_path),
            FOREIGN KEY(package_id) REFERENCES packages(id)
        );
        CREATE TABLE IF NOT EXISTS codepoints (
            font_id INTEGER NOT NULL,
            codepoint INTEGER NOT NULL,
            PRIMARY KEY(font_id, codepoint),
            FOREIGN KEY(font_id) REFERENCES fonts(id)
        );
        CREATE INDEX IF NOT EXISTS idx_codepoints_codepoint ON codepoints(codepoint);
        """
    )
    conn.commit()


def reset_db(db_path: pathlib.Path) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(db_path)
    ensure_db(conn)
    return conn


def insert_font(conn: sqlite3.Connection, record: FontRecord) -> None:
    cur = conn.cursor()
    cur.execute("INSERT OR IGNORE INTO packages(name) VALUES (?)", (record.package,))
    cur.execute("SELECT id FROM packages WHERE name = ?", (record.package,))
    package_id = cur.fetchone()[0]

    cur.execute(
        "INSERT OR IGNORE INTO fonts(package_id, font_name, style, file_path) VALUES (?, ?, ?, ?)",
        (package_id, record.font_name, record.style, record.file_path),
    )
    cur.execute(
        "SELECT id FROM fonts WHERE package_id=? AND font_name=? AND file_path=?",
        (package_id, record.font_name, record.file_path),
    )
    font_id = cur.fetchone()[0]

    cur.executemany(
        "INSERT OR IGNORE INTO codepoints(font_id, codepoint) VALUES (?, ?)",
        [(font_id, cp) for cp in record.codepoints],
    )
    conn.commit()


def download_archive(session: requests.Session, pkg: Dict, dest_dir: pathlib.Path) -> Optional[pathlib.Path]:
    """Download a CTAN package archive. Returns path to archive or None."""
    path = pkg.get("ctan", {}).get("path")
    if not path:
        return None

    dest_dir.mkdir(parents=True, exist_ok=True)
    base = path.rstrip("/")
    candidates = [base + ".zip", base + ".tar.gz", base + ".tgz"]
    for rel in candidates:
        url = CTAN_MIRROR + rel
        archive_path = dest_dir / pathlib.Path(rel).name
        try:
            resp = session.get(url, stream=True, timeout=60)
            if resp.status_code != 200:
                continue
            with open(archive_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=8192):
                    if chunk:
                        f.write(chunk)
            return archive_path
        except Exception:
            continue
    return None


def extract_archive(archive_path: pathlib.Path, target_dir: pathlib.Path) -> Optional[pathlib.Path]:
    target_dir.mkdir(parents=True, exist_ok=True)
    try:
        if zipfile.is_zipfile(archive_path):
            with zipfile.ZipFile(archive_path) as zf:
                zf.extractall(target_dir)
        elif tarfile.is_tarfile(archive_path):
            with tarfile.open(archive_path) as tf:
                tf.extractall(target_dir)
        else:
            return None
        return target_dir
    except Exception:
        return None


def discover_fonts(root: pathlib.Path) -> Iterable[pathlib.Path]:
    for path in root.rglob("*"):
        if path.suffix.lower() in {".ttf", ".otf"}:
            yield path


def process_package(session: requests.Session, pkg: Dict, work_dir: pathlib.Path) -> List[FontRecord]:
    results: List[FontRecord] = []
    archive = download_archive(session, pkg, work_dir)
    if not archive:
        return results

    with tempfile.TemporaryDirectory(dir=work_dir) as tmpdir:
        extracted = extract_archive(archive, pathlib.Path(tmpdir))
        if not extracted:
            return results
        for font_path in discover_fonts(extracted):
            rec = parse_font_file(font_path)
            if rec:
                rec.package = pkg["id"]
                results.append(rec)
    return results


def build_database(db_path: pathlib.Path, limit: Optional[int] = None) -> None:
    session = requests.Session()
    topics = fetch_font_topics(session)
    packages = fetch_package_index(session)

    conn = reset_db(db_path)

    # Fetch package details in parallel to find ones related to fonts.
    font_packages: List[Dict] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
        futures = {
            executor.submit(fetch_package_detail, session, pkg["key"]): pkg["key"]
            for pkg in packages
        }
        for future in tqdm(
            concurrent.futures.as_completed(futures),
            total=len(futures),
            desc="Inspecting packages",
        ):
            detail = future.result()
            if not detail:
                continue
            if any(t in topics for t in detail.get("topics", [])):
                font_packages.append(detail)
            if limit and len(font_packages) >= limit:
                break

    work_dir = pathlib.Path("ctan_downloads")
    work_dir.mkdir(exist_ok=True)

    for pkg in tqdm(font_packages, desc="Processing font packages"):
        records = process_package(session, pkg, work_dir)
        for rec in records:
            insert_font(conn, rec)

    conn.close()


def query_range(db_path: pathlib.Path, start: int, end: int) -> List[Tuple[str, str, str]]:
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    needed = end - start + 1
    cur.execute(
        """
        SELECT p.name, f.font_name, f.style, COUNT(*) as covered
        FROM codepoints c
        JOIN fonts f ON f.id = c.font_id
        JOIN packages p ON p.id = f.package_id
        WHERE c.codepoint BETWEEN ? AND ?
        GROUP BY c.font_id
        HAVING covered >= ?
        ORDER BY covered DESC
        """,
        (start, end, needed),
    )
    rows = cur.fetchall()
    conn.close()
    return [(r[0], r[1], r[2]) for r in rows]


def compress_ranges(codepoints: Sequence[int]) -> List[Tuple[int, int]]:
    if not codepoints:
        return []
    ranges = []
    start = prev = codepoints[0]
    for cp in codepoints[1:]:
        if cp == prev + 1:
            prev = cp
            continue
        ranges.append((start, prev))
        start = prev = cp
    ranges.append((start, prev))
    return ranges


def export_web(db_path: pathlib.Path, out_path: pathlib.Path, limit_fonts: Optional[int] = None) -> None:
    """Export font coverage as compressed ranges for a lightweight web explorer."""
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute(
        """
        SELECT f.id, p.name, f.font_name, f.style
        FROM fonts f
        JOIN packages p ON p.id = f.package_id
        ORDER BY p.name, f.font_name
        """
    )
    fonts = cur.fetchall()
    if limit_fonts:
        fonts = fonts[:limit_fonts]

    payload = {"fonts": []}
    for idx, (font_id, pkg_name, font_name, style) in enumerate(tqdm(fonts, desc="Exporting fonts")):
        cur.execute(
            "SELECT codepoint FROM codepoints WHERE font_id=? ORDER BY codepoint",
            (font_id,),
        )
        cps = [row[0] for row in cur.fetchall()]
        ranges = compress_ranges(cps)
        payload["fonts"].append(
            {
                "id": font_id,
                "label": f"{pkg_name} — {font_name}",
                "style": style,
                "ranges": ranges,
                "index": idx,
            }
        )
    conn.close()

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(payload, f)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="CTAN font coverage indexer")
    sub = parser.add_subparsers(dest="command", required=True)

    build = sub.add_parser("build", help="Fetch CTAN font packages and build SQLite DB")
    build.add_argument("--db", default="fonts.sqlite", help="Path to SQLite database")
    build.add_argument(
        "--limit",
        type=int,
        help="Process only the first N font packages (useful for testing)",
    )

    query = sub.add_parser("query", help="Query fonts that cover a codepoint range")
    query.add_argument("--db", default="fonts.sqlite", help="Path to SQLite database")
    query.add_argument("range", nargs=2, help="Range boundaries (e.g. 0x0400 0x04FF)")

    export = sub.add_parser(
        "export-web",
        help="Export compressed coverage ranges for the web explorer (writes JSON)",
    )
    export.add_argument("--db", default="fonts.sqlite", help="Path to SQLite database")
    export.add_argument("--out", default="web/data.json", help="Output JSON path")
    export.add_argument(
        "--limit-fonts",
        type=int,
        help="Limit number of fonts exported (useful for testing)",
    )

    return parser.parse_args()


def main() -> None:
    args = parse_args()
    if args.command == "build":
        build_database(pathlib.Path(args.db), limit=args.limit)
    elif args.command == "query":
        start = int(args.range[0], 0)
        end = int(args.range[1], 0)
        rows = query_range(pathlib.Path(args.db), start, end)
        for pkg, font_name, style in rows:
            print(f"{pkg}: {font_name} [{style}]")
    elif args.command == "export-web":
        export_web(
            db_path=pathlib.Path(args.db),
            out_path=pathlib.Path(args.out),
            limit_fonts=args.limit_fonts,
        )


if __name__ == "__main__":
    main()
