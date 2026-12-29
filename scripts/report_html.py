"""Convert the report's Markdown headings, tables and lists into standalone HTML."""

from html import escape
import re
from urllib.parse import urlsplit

INLINE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)|\*\*([^*]+)\*\*")


def inline(value):
    parts = []
    cursor = 0
    for match in INLINE.finditer(value):
        parts.append(escape(value[cursor:match.start()]))
        label, url, strong = match.groups()
        if strong:
            parts.append(f"<strong>{escape(strong)}</strong>")
        elif urlsplit(url).scheme in ("http", "https"):
            parts.append(f'<a href="{escape(url, quote=True)}">{escape(label)}</a>')
        else:
            parts.append(escape(label))
        cursor = match.end()
    parts.append(escape(value[cursor:]))
    return "".join(parts)


def render_html(markdown):
    parts = []
    lines = iter(markdown.splitlines())
    for line in lines:
        if line.startswith("|"):
            headers = line.strip("|").split("|")
            next(lines, "")
            parts.append('<div class="table-wrap"><table><thead><tr>')
            parts.extend(f'<th scope="col">{inline(cell.strip())}</th>' for cell in headers)
            parts.append("</tr></thead><tbody>")
            for row in lines:
                if not row.startswith("|"):
                    break
                parts.append("<tr>")
                parts.extend(f"<td>{inline(cell.strip())}</td>" for cell in row.strip("|").split("|"))
                parts.append("</tr>")
            parts.append("</tbody></table></div>")
        elif line.startswith("## "):
            parts.append(f"<h2>{inline(line[3:])}</h2>")
        elif line.startswith("# "):
            parts.append(f"<h1>{inline(line[2:])}</h1>")
        elif line.startswith("  - "):
            parts.append(f'<p class="event">{inline(line[4:])}</p>')
        elif line.startswith("- "):
            parts.append(f'<p class="item">{inline(line[2:])}</p>')
        elif line.strip():
            parts.append(f"<p>{inline(line)}</p>")

    return """<!doctype html>
<html lang="zh-Hant">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>台股 PQC 觀察報告</title>
<style>
:root { color-scheme: light; font: 16px/1.65 system-ui,sans-serif; color: #182331; background: #f4f6f8; }
body { margin: 0; }
main { max-width: 1120px; margin: auto; padding: clamp(16px, 4vw, 48px); }
h1 { font-size: clamp(26px, 4vw, 42px); margin: 0; letter-spacing: -.025em; }
h2 { font-size: 22px; margin: 32px 0 12px; border-bottom: 2px solid #d8e1eb; }
p { margin: 8px 0; }
a { color: #12538d; text-underline-offset: .16em; }
.table-wrap { overflow-x: auto; margin: 16px 0; background: white; border: 1px solid #d8e1eb; border-radius: 10px; }
table { width: 100%; min-width: 760px; border-collapse: collapse; font-variant-numeric: tabular-nums; }
th,td { text-align: left; padding: 10px 13px; vertical-align: top; border-bottom: 1px solid #e4e9ef; }
th { background: #eaf1f7; white-space: nowrap; }
td:first-child { font-weight: 650; white-space: nowrap; }
tbody tr:nth-child(even) { background: #f8fafc; }
.item { margin-top: 14px; }
.event { margin-left: 1em; color: #43536a; }
</style>
<main>
""" + "\n".join(parts) + "\n</main>\n</html>\n"
