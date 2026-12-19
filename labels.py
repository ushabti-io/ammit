#!/usr/bin/env python3
"""Label harvested review comments in a spreadsheet instead of editing cases.json by hand.

  python labels.py export cases.json labels.xlsx    # one row per comment, a "valid" dropdown to fill in
  python labels.py merge  cases.json labels.xlsx    # writes valid true/false back into cases.json

valid: yes = a real defect a reviewer should catch (bug, security, wrong behaviour, broken contract)
       no  = noise: style, naming, wording, docs nits, wrong suggestion, or something that is not a defect
       skip = cannot tell; left out of scoring
The "hint" column is a guess from the thread: a reply saying fixed/addressed, or the file changing later in the PR.
It is only a starting point. Needs openpyxl (uv run --with openpyxl python labels.py ...).
"""
from __future__ import annotations

import json
import sys

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font
from openpyxl.worksheet.datavalidation import DataValidation

COLS = ["key", "case", "pr_link", "file", "line", "author", "comment", "replies", "hint", "valid", "note"]
WIDTHS = [8, 30, 14, 40, 7, 16, 90, 60, 22, 8, 30]


def export(cases_path: str, xlsx: str) -> None:
    cases = json.load(open(cases_path))
    wb = Workbook()
    ws = wb.active
    ws.title = "labels"
    ws.append(COLS)
    for cell in ws[1]:
        cell.font = Font(bold=True)
    dv = DataValidation(type="list", formula1='"yes,no,skip"', allow_blank=True)
    ws.add_data_validation(dv)
    for ci, c in enumerate(cases):
        for ei, e in enumerate(c["expected"]):
            v = {True: "yes", False: "no"}.get(e.get("valid"), "")
            ws.append([f"{ci}.{ei}", c["id"], f'{c["github"]}#{c["pr"]}', e["file"], e["line"], e["author"],
                       e["description"], "\n".join(e.get("replies", [])), e.get("hint", ""), v, ""])
            r = ws.max_row
            ws.cell(r, 3).hyperlink = e.get("url") or f'https://github.com/{c["github"]}/pull/{c["pr"]}'
            dv.add(ws.cell(r, COLS.index("valid") + 1))
            for col in (7, 8):
                ws.cell(r, col).alignment = Alignment(wrap_text=True, vertical="top")
    for i, w in enumerate(WIDTHS):
        ws.column_dimensions[chr(65 + i)].width = w
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    wb.save(xlsx)
    print(f"{xlsx}: {ws.max_row - 1} comments to label")


def merge(cases_path: str, xlsx: str) -> None:
    cases = json.load(open(cases_path))
    ws = load_workbook(xlsx).active
    head = [c.value for c in ws[1]]
    k, v = head.index("key"), head.index("valid")
    counts = {"yes": 0, "no": 0, "skip": 0, "": 0}
    for row in ws.iter_rows(min_row=2, values_only=True):
        ci, ei = map(int, str(row[k]).split("."))
        val = (row[v] or "").strip().lower()
        cases[ci]["expected"][ei]["valid"] = {"yes": True, "no": False}.get(val)
        counts[val if val in counts else ""] += 1
    json.dump(cases, open(cases_path, "w"), indent=1)
    print(f"{cases_path}: {counts['yes']} valid, {counts['no']} noise, {counts['skip']} skipped, {counts['']} blank")


if __name__ == "__main__":
    if len(sys.argv) != 4 or sys.argv[1] not in ("export", "merge"):
        sys.exit(__doc__)
    (export if sys.argv[1] == "export" else merge)(sys.argv[2], sys.argv[3])
