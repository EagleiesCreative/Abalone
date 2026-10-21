#!/usr/bin/env python3
"""Assemble frontend/src → frontend/dist/index.html and backend/web/index.html (no npm needed)."""
from pathlib import Path

src = Path(__file__).resolve().parent
root = src.parent.parent
page = (src / "index.html").read_text(encoding="utf-8")
page = page.replace("/*__BASE_CSS__*/", (src / "base.css").read_text(encoding="utf-8"))
page = page.replace("/*__QR_LIB__*/", (src / "qrcode.min.js").read_text(encoding="utf-8"))
for out in (root / "frontend" / "dist" / "index.html", root / "backend" / "web" / "index.html"):
    out.write_text(page, encoding="utf-8")
    print("wrote", out.relative_to(root), f"({len(page) // 1024} KB)")
