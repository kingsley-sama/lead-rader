"""Minimal stdlib .xlsx reader with cell fill colours and comments."""
import re, zipfile, html, posixpath

def _col(ref):
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n

def read(path):
    z = zipfile.ZipFile(path)
    names = z.namelist()
    ss = []
    if "xl/sharedStrings.xml" in names:
        for si in re.findall(r"<si>(.*?)</si>", z.read("xl/sharedStrings.xml").decode(), re.S):
            ss.append(html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", si, re.S))))
    st = z.read("xl/styles.xml").decode()
    fills = []
    fills_xml = re.search(r"<fills[^>]*>(.*?)</fills>", st, re.S).group(1)
    for f in re.findall(r"<fill>(.*?)</fill>|<fill/>", fills_xml, re.S):
        m = re.search(r'patternType="solid".*?<fgColor ([^/]*)/>', f or "", re.S)
        if m:
            rgb = re.search(r'rgb="([0-9A-Fa-f]+)"', m.group(1)); th = re.search(r'theme="(\d+)"', m.group(1))
            fills.append(rgb.group(1)[-6:].upper() if rgb else f"theme{th.group(1)}" if th else "solid")
        else:
            fills.append(None)
    xfs = re.search(r"<cellXfs[^>]*>(.*?)</cellXfs>", st, re.S).group(1)
    xf_fill = [int(re.search(r'fillId="(\d+)"', x).group(1)) if 'fillId="' in x else 0
               for x in re.findall(r"<xf [^>]*?(?:/>|>.*?</xf>)", xfs, re.S)]
    wb = z.read("xl/workbook.xml").decode()
    rels = z.read("xl/_rels/workbook.xml.rels").decode()
    relmap = {i: t for i, t in re.findall(r'<Relationship [^>]*Id="([^"]+)"[^>]*Target="([^"]+)"', rels)}
    relmap.update({i: t for t, i in re.findall(r'<Relationship [^>]*Target="([^"]+)"[^>]*Id="([^"]+)"', rels)})
    out = {}
    for name, rid in re.findall(r'<sheet [^>]*name="([^"]+)"[^>]*r:id="([^"]+)"', wb):
        target = relmap[rid].lstrip("/")
        spath = target if target.startswith("xl/") else "xl/" + target
        x = z.read(spath).decode()
        cells = {}
        for attrs, body in re.findall(r"<c ([^>]*?)(?:/>|>(.*?)</c>)", x, re.S):
            ref = re.search(r'r="([A-Z]+\d+)"', attrs).group(1)
            t = re.search(r't="(\w+)"', attrs); s = re.search(r's="(\d+)"', attrs)
            v = re.search(r"<v>(.*?)</v>", body or "", re.S); isv = re.search(r"<is>(.*?)</is>", body or "", re.S)
            val = None
            if t and t.group(1) == "s" and v: val = ss[int(v.group(1))]
            elif isv: val = html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", isv.group(1), re.S)))
            elif v: val = html.unescape(v.group(1))
            fill = fills[xf_fill[int(s.group(1))]] if s and int(s.group(1)) < len(xf_fill) and xf_fill[int(s.group(1))] < len(fills) else None
            row = int(re.search(r"\d+", ref).group(0))
            cells[(row, _col(ref))] = (val, fill)
        comments = {}
        srels = posixpath.join(posixpath.dirname(spath), "_rels", posixpath.basename(spath) + ".rels")
        if srels in names:
            for tgt in re.findall(r'Target="([^"]*comments[^"]*)"', z.read(srels).decode()):
                cp = posixpath.normpath(posixpath.join(posixpath.dirname(spath), tgt))
                if cp in names:
                    for ref, body in re.findall(r'<comment ref="([A-Z]+\d+)"[^>]*>(.*?)</comment>', z.read(cp).decode(), re.S):
                        comments[ref] = html.unescape("".join(re.findall(r"<t[^>]*>(.*?)</t>", body, re.S)))
        out[name] = {"cells": cells, "comments": comments}
    return out
