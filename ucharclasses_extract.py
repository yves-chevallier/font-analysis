#!/usr/bin/env python3
"""
Récupère les classes Unicode définies par le package ucharclasses,
et ajoute, pour chaque classe, les fontes de la base SQLite qui couvrent
un pourcentage minimal du range (par défaut 70%).

Usage :
  python ucharclasses_extract.py --db fonts.sqlite --out ucharclasses_fonts.json --max-fonts 50 --min-cover 0.7
  # Pour stocker les résultats dans SQLite :
  python ucharclasses_extract.py --db fonts.sqlite --store-in-db
"""

from __future__ import annotations

import argparse
import io
import json
import re
import sqlite3
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import requests
from tqdm import tqdm

CTAN_URL = "https://mirrors.ctan.org/macros/xetex/latex/ucharclasses.zip"


def fetch_sty() -> str:
    resp = requests.get(CTAN_URL, timeout=60)
    resp.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        return zf.read("ucharclasses/ucharclasses.sty").decode("utf-8")


def parse_classes(sty_text: str) -> List[Dict]:
    pattern = re.compile(r"\\do\{([A-Za-z0-9]+)\}\{\"([0-9A-Fa-f]+)\}\{\"([0-9A-Fa-f]+)\}")
    classes = []
    for name, start_hex, end_hex in pattern.findall(sty_text):
        start = int(start_hex, 16)
        end = int(end_hex, 16)
        classes.append(
            {
                "name": name,
                "start": start,
                "end": end,
                "start_hex": f"0x{start:04X}",
                "end_hex": f"0x{end:04X}",
            }
        )
    return classes


def parse_version(sty_text: str) -> str:
    m = re.search(r"\\ProvidesPackage\{ucharclasses\}\[(.*?)\]", sty_text)
    if m:
        return m.group(1)
    return "unknown"


def fonts_covering_range(
    conn: sqlite3.Connection,
    start: int,
    end: int,
    min_cover: float,
    limit: Optional[int] = None,
) -> List[Dict]:
    needed = end - start + 1
    sql = """
    SELECT f.id, p.name, f.font_name, f.style, COUNT(DISTINCT c.codepoint) as covered
    FROM codepoints c
    JOIN fonts f ON f.id = c.font_id
    JOIN packages p ON p.id = f.package_id
    WHERE c.codepoint BETWEEN ? AND ?
    GROUP BY f.id
    HAVING covered >= ?
    ORDER BY covered DESC
    """
    params: Tuple = (start, end, int(min_cover * needed))
    if limit:
        sql += " LIMIT ?"
        params += (limit,)
    cur = conn.cursor()
    cur.execute(sql, params)
    rows = cur.fetchall()
    return [
        {
            "font_id": r[0],
            "package": r[1],
            "font": r[2],
            "style": r[3],
            "covered": r[4],
            "total": needed,
            "percent": r[4] / needed if needed else 0.0,
        }
        for r in rows
    ]


def ensure_uc_tables(conn: sqlite3.Connection) -> None:
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE IF NOT EXISTS uchar_classes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            start INTEGER NOT NULL,
            end INTEGER NOT NULL,
            version TEXT,
            start_hex TEXT,
            end_hex TEXT
        );
        CREATE TABLE IF NOT EXISTS uchar_class_fonts (
            class_id INTEGER NOT NULL,
            font_id INTEGER NOT NULL,
            covered INTEGER NOT NULL,
            total INTEGER NOT NULL,
            percent REAL NOT NULL,
            PRIMARY KEY (class_id, font_id),
            FOREIGN KEY(class_id) REFERENCES uchar_classes(id),
            FOREIGN KEY(font_id) REFERENCES fonts(id)
        );
        CREATE INDEX IF NOT EXISTS idx_ucf_class ON uchar_class_fonts(class_id);
        CREATE INDEX IF NOT EXISTS idx_ucf_font ON uchar_class_fonts(font_id);
        """
    )
    conn.commit()


def store_in_db(conn: sqlite3.Connection, classes: Sequence[Dict]) -> None:
    ensure_uc_tables(conn)
    cur = conn.cursor()
    for cls in classes:
        cur.execute(
            """
            INSERT INTO uchar_classes(name, start, end, version, start_hex, end_hex)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(name) DO UPDATE SET start=excluded.start, end=excluded.end,
                version=excluded.version, start_hex=excluded.start_hex, end_hex=excluded.end_hex
            """,
            (cls["name"], cls["start"], cls["end"], cls.get("version"), cls["start_hex"], cls["end_hex"]),
        )
        cur.execute("SELECT id FROM uchar_classes WHERE name=?", (cls["name"],))
        class_id = cur.fetchone()[0]
        cur.execute("DELETE FROM uchar_class_fonts WHERE class_id=?", (class_id,))
        rows = [
            (
                class_id,
                f["font_id"],
                f["covered"],
                f["total"],
                f["percent"],
            )
            for f in cls["fonts"]
        ]
        cur.executemany(
            """
            INSERT OR REPLACE INTO uchar_class_fonts(class_id, font_id, covered, total, percent)
            VALUES (?, ?, ?, ?, ?)
            """,
            rows,
        )
    conn.commit()


def build_json(
    db_path: Path,
    out_path: Optional[Path],
    max_fonts: Optional[int],
    min_cover: float,
    store_db: bool,
) -> None:
    sty_text = fetch_sty()
    classes = parse_classes(sty_text)
    version = parse_version(sty_text)

    conn = sqlite3.connect(db_path)

    output = {
        "source": "ucharclasses",
        "version": version,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "db": str(db_path),
        "min_cover": min_cover,
        "classes": [],
    }

    for cls in tqdm(classes, desc="Processing classes"):
        fonts = fonts_covering_range(
            conn, cls["start"], cls["end"], min_cover=min_cover, limit=max_fonts
        )
        enriched = {**cls, "fonts": fonts}
        output["classes"].append(enriched)

    if store_db:
        for cls in output["classes"]:
            cls["version"] = version
        store_in_db(conn, output["classes"])

    conn.close()

    if out_path:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(output, f, ensure_ascii=False, indent=2)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Extrait les classes de ucharclasses + fonts compatibles depuis la base SQLite."
    )
    parser.add_argument("--db", default="fonts.sqlite", help="Chemin de la base SQLite")
    parser.add_argument(
        "--out",
        default="ucharclasses_fonts.json",
        help="Chemin du JSON de sortie (facultatif si --store-in-db)",
    )
    parser.add_argument(
        "--max-fonts",
        type=int,
        help="Limiter le nombre de fontes listées par classe (utile pour éviter un JSON trop volumineux)",
    )
    parser.add_argument(
        "--min-cover",
        type=float,
        default=0.7,
        help="Seuil minimal de couverture (0.7 = 70%%) pour inclure une fonte",
    )
    parser.add_argument(
        "--store-in-db",
        action="store_true",
        help="Insère les résultats dans la base SQLite (tables uchar_classes et uchar_class_fonts)",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    out_path = Path(args.out) if args.out else None
    build_json(
        Path(args.db),
        out_path,
        args.max_fonts,
        args.min_cover,
        args.store_in_db,
    )


if __name__ == "__main__":
    main()
