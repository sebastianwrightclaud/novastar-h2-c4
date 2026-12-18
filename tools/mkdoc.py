#!/usr/bin/env python3
"""Render the driver's dealer documentation from Markdown to one self-contained HTML file.

Composer Pro shows the file named in driver.xml (<documentation file="www/documentation.html"/>)
on the driver's Documentation tab. This converter is standard-library only and supports the
Markdown subset the guide uses:

  - ATX headings (# .. ######) with stable anchor ids, and a [TOC] or <!-- TOC --> line for a
    contents list
  - paragraphs, blockquotes, horizontal rules
  - bullet and numbered lists, nested by indentation, tight or loose
  - GitHub-style pipe tables with column alignment
  - fenced code blocks (```) and inline `code`
  - **bold**, *italic* / _italic_, ~~strike~~, [links](url), <autolinks>, backslash escapes

Usage:
    python tools/mkdoc.py [input.md [output.html]]
    python tools/mkdoc.py --check     # exit 1 if the HTML is out of date (for CI)

The output is deterministic (no timestamps), so regenerating an unchanged guide changes nothing.
"""

import html
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_IN = os.path.join(ROOT, "src", "www", "documentation.md")
DEFAULT_OUT = os.path.join(ROOT, "src", "www", "documentation.html")

# Conservative CSS: Composer's embedded browser may be old, so no variables, flexbox or grid.
CSS = """
body { margin: 0; padding: 0; background: #ffffff; color: #1f2933;
  font-family: "Segoe UI", Tahoma, Arial, Helvetica, sans-serif; font-size: 14px; line-height: 1.5; }
.doc { max-width: 980px; margin: 0 auto; padding: 16px 24px 48px 24px; }
h1, h2, h3, h4, h5, h6 { color: #102a43; line-height: 1.25; margin: 1.4em 0 0.5em 0; }
h1 { font-size: 26px; margin-top: 0.4em; padding-bottom: 6px; border-bottom: 3px solid #2f6fd6; }
h2 { font-size: 20px; padding-bottom: 4px; border-bottom: 1px solid #d9e2ec; }
h3 { font-size: 16px; }
h4, h5, h6 { font-size: 14px; }
p { margin: 0.6em 0; }
a { color: #1d5bbf; text-decoration: none; }
a:hover { text-decoration: underline; }
ul, ol { margin: 0.4em 0 0.6em 0; padding-left: 26px; }
li { margin: 0.2em 0; }
li > ul, li > ol { margin: 0.2em 0; }
code { font-family: Consolas, "Courier New", monospace; font-size: 12.5px; background: #f0f4f8;
  border: 1px solid #e1e7ee; border-radius: 3px; padding: 0 3px; }
pre { background: #f0f4f8; border: 1px solid #d9e2ec; border-radius: 4px; padding: 10px 12px;
  overflow: auto; font-size: 12.5px; line-height: 1.4; }
pre code { background: transparent; border: 0; padding: 0; font-size: 12.5px; }
table { border-collapse: collapse; margin: 0.6em 0 1em 0; width: 100%; }
th, td { border: 1px solid #d9e2ec; padding: 5px 8px; vertical-align: top; text-align: left; }
th { background: #e8eef5; color: #102a43; font-weight: 600; }
tr:nth-child(even) td { background: #f8fafc; }
blockquote { margin: 0.8em 0; padding: 6px 12px; background: #fff8e6; border-left: 4px solid #f0b429;
  color: #3e2c00; }
blockquote p { margin: 0.3em 0; }
hr { border: 0; border-top: 1px solid #d9e2ec; margin: 1.5em 0; }
div.toc { background: #f5f7fa; border: 1px solid #d9e2ec; border-radius: 4px; padding: 8px 16px;
  margin: 1em 0; }
div.toc p { margin: 0.2em 0; font-weight: 600; }
div.toc ul { margin: 0.2em 0; }
""".strip()

FENCE_RE = re.compile(r"^(\s*)(`{3,}|~{3,})\s*([\w+-]*)\s*$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
HR_RE = re.compile(r"^\s{0,3}(?:(?:\*\s*){3,}|(?:-\s*){3,}|(?:_\s*){3,})$")
LIST_RE = re.compile(r"^(\s*)([-*+]|\d{1,9}[.)])(\s+)(.*)$")
TABLE_SEP_RE = re.compile(r"^\s*\|?\s*:?-{1,}:?\s*(\|\s*:?-{1,}:?\s*)*\|?\s*$")
QUOTE_RE = re.compile(r"^\s{0,3}>\s?(.*)$")
# "[TOC]", or "<!-- TOC -->" which GitHub hides when it renders the Markdown.
TOC_RE = re.compile(r"^\s*(?:\[TOC\]|<!--\s*TOC\s*-->)\s*$", re.IGNORECASE)

TOC_TOKEN = "\x01TOC\x01"


# --------------------------------------------------------------------------- inline


class Inline(object):
    """Inline formatting with placeholders, so code spans and escapes are never re-processed."""

    def __init__(self):
        self.slots = []

    def _stash(self, html_text):
        self.slots.append(html_text)
        return "\x00%d\x00" % (len(self.slots) - 1)

    def _restore(self, text):
        # Placeholders can nest (a link's text may hold a code span), so loop until none remain.
        pattern = re.compile(r"\x00(\d+)\x00")
        while pattern.search(text):
            text = pattern.sub(lambda m: self.slots[int(m.group(1))], text)
        return text

    def render(self, text):
        return self._restore(self._render(text))

    def _render(self, text):
        # Backslash escapes.
        text = re.sub(r"\\([\\`*_{}\[\]()#+\-.!|<>~])", lambda m: self._stash(html.escape(m.group(1))), text)
        # Code spans (1+ backticks, matching run closes).
        text = re.sub(r"(`+)(.+?)\1",
                      lambda m: self._stash("<code>%s</code>" % html.escape(m.group(2).strip(), quote=False)),
                      text)
        # Autolinks <http://...>.
        text = re.sub(r"<((?:https?|mailto):[^\s<>]+)>",
                      lambda m: self._stash('<a href="%s">%s</a>' % (html.escape(m.group(1)),
                                                                      html.escape(m.group(1), quote=False))),
                      text)
        # Links [text](url "title").
        text = re.sub(r"\[([^\]]+)\]\(\s*([^\s)]+)(?:\s+\"([^\"]*)\")?\s*\)", self._link, text)
        # Everything left is literal text: escape it, then apply emphasis.
        text = html.escape(text, quote=False)
        text = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<strong>\1</strong>", text)
        text = re.sub(r"(?<![\w])__(?=\S)(.+?)(?<=\S)__(?![\w])", r"<strong>\1</strong>", text)
        text = re.sub(r"(?<![\*\w])\*(?=[^\s*])(.+?)(?<=[^\s*])\*(?![\*\w])", r"<em>\1</em>", text)
        text = re.sub(r"(?<![\w])_(?=\S)(.+?)(?<=\S)_(?![\w])", r"<em>\1</em>", text)
        text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<del>\1</del>", text)
        return text

    def _link(self, m):
        label = self._render(m.group(1))
        href = html.escape(m.group(2))
        title = ' title="%s"' % html.escape(m.group(3)) if m.group(3) else ""
        return self._stash('<a href="%s"%s>%s</a>' % (href, title, label))


def slugify(text, used):
    """Anchor id from heading text: lowercase, ASCII letters/digits/hyphens, unique."""
    plain = re.sub(r"<[^>]+>", "", text)
    plain = html.unescape(plain).lower()
    slug = re.sub(r"[^a-z0-9\s-]", "", plain)
    slug = re.sub(r"[\s-]+", "-", slug).strip("-") or "section"
    base, n = slug, 2
    while slug in used:
        slug = "%s-%d" % (base, n)
        n += 1
    used.add(slug)
    return slug


# --------------------------------------------------------------------------- blocks


def split_row(line):
    """Split a table row on unescaped pipes outside code spans; drop the outer pipes."""
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells, cur, in_code, i = [], [], False, 0
    while i < len(s):
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] == "|":
            cur.append("\\|")
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
        if ch == "|" and not in_code:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def indent_of(line):
    expanded = line.expandtabs(4)
    return len(expanded) - len(expanded.lstrip(" "))


def strip_indent(line, n):
    """Remove up to n leading spaces (tabs count as 4)."""
    expanded = line.expandtabs(4)
    k = 0
    while k < n and k < len(expanded) and expanded[k] == " ":
        k += 1
    return expanded[k:]


class Renderer(object):
    def __init__(self):
        self.headings = []      # (level, id, html)
        self.used_ids = set()
        self.title = None

    def inline(self, text):
        return Inline().render(text)

    # Block-level parse: returns a list of HTML fragments.
    def blocks(self, lines):
        out = []
        i, n = 0, len(lines)
        while i < n:
            line = lines[i]
            if not line.strip():
                i += 1
                continue

            m = FENCE_RE.match(line)
            if m:
                fence, lang = m.group(2), m.group(3)
                body, i = [], i + 1
                pad = len(m.group(1))
                while i < n and not lines[i].strip().startswith(fence[0] * len(fence)):
                    body.append(strip_indent(lines[i], pad))
                    i += 1
                i += 1  # skip the closing fence (or run past the end)
                cls = ' class="language-%s"' % html.escape(lang) if lang else ""
                out.append("<pre><code%s>%s</code></pre>" % (cls, html.escape("\n".join(body), quote=False)))
                continue

            if TOC_RE.match(line):
                out.append(TOC_TOKEN)
                i += 1
                continue

            m = HEADING_RE.match(line)
            if m:
                level = len(m.group(1))
                content = self.inline(m.group(2))
                hid = slugify(content, self.used_ids)
                if level == 1 and self.title is None:
                    self.title = html.unescape(re.sub(r"<[^>]+>", "", content))
                self.headings.append((level, hid, content))
                out.append('<h%d id="%s">%s</h%d>' % (level, hid, content, level))
                i += 1
                continue

            if HR_RE.match(line) and not LIST_RE.match(line):
                out.append("<hr>")
                i += 1
                continue

            if "|" in line and i + 1 < n and TABLE_SEP_RE.match(lines[i + 1]) and "-" in lines[i + 1]:
                i = self._table(lines, i, out)
                continue

            if QUOTE_RE.match(line):
                body = []
                while i < n and lines[i].strip() and QUOTE_RE.match(lines[i]):
                    body.append(QUOTE_RE.match(lines[i]).group(1))
                    i += 1
                out.append("<blockquote>\n%s\n</blockquote>" % "\n".join(self.blocks(body)))
                continue

            if LIST_RE.match(line):
                i = self._list(lines, i, out)
                continue

            # Paragraph: runs until a blank line or the start of another block.
            para = []
            while i < n and lines[i].strip():
                if para and (FENCE_RE.match(lines[i]) or HEADING_RE.match(lines[i]) or QUOTE_RE.match(lines[i])
                             or LIST_RE.match(lines[i]) or HR_RE.match(lines[i])):
                    break
                para.append(lines[i].strip())
                i += 1
            out.append("<p>%s</p>" % self.inline("\n".join(para)))
        return out

    def _table(self, lines, i, out):
        header = split_row(lines[i])
        aligns = []
        for cell in split_row(lines[i + 1]):
            c = cell.strip()
            if c.startswith(":") and c.endswith(":"):
                aligns.append("center")
            elif c.endswith(":"):
                aligns.append("right")
            else:
                aligns.append(None)
        i += 2
        rows = []
        while i < len(lines) and lines[i].strip() and "|" in lines[i]:
            rows.append(split_row(lines[i]))
            i += 1

        def cell(tag, text, col):
            al = aligns[col] if col < len(aligns) else None
            style = ' style="text-align:%s"' % al if al else ""
            return "<%s%s>%s</%s>" % (tag, style, self.inline(text), tag)

        parts = ["<table>", "<thead><tr>%s</tr></thead>" % "".join(cell("th", h, k) for k, h in enumerate(header)),
                 "<tbody>"]
        for r in rows:
            r = (r + [""] * len(header))[:len(header)]
            parts.append("<tr>%s</tr>" % "".join(cell("td", c, k) for k, c in enumerate(r)))
        parts.append("</tbody></table>")
        out.append("\n".join(parts))
        return i

    def _list(self, lines, i, out):
        first = LIST_RE.match(lines[i])
        base = indent_of(lines[i])
        ordered = first.group(2)[0].isdigit()
        start = int(first.group(2)[:-1]) if ordered else 1
        items = []          # each: list of content lines (dedented)
        blank_between = False
        n = len(lines)
        while i < n:
            line = lines[i]
            m = LIST_RE.match(line)
            if m and indent_of(line) == base and (m.group(2)[0].isdigit()) == ordered:
                content_indent = base + len(m.group(2)) + len(m.group(3).expandtabs(4))
                body = [m.group(4)]
                i += 1
                while i < n:
                    nxt = lines[i]
                    if not nxt.strip():
                        # A blank line continues the item only if indented content follows.
                        j = i
                        while j < n and not lines[j].strip():
                            j += 1
                        if j < n and indent_of(lines[j]) > base:
                            body.extend([""] * (j - i))
                            i = j
                            continue
                        sib = LIST_RE.match(lines[j]) if j < n else None
                        if sib and indent_of(lines[j]) == base and sib.group(2)[0].isdigit() == ordered:
                            blank_between = True
                        i = j
                        break
                    nm = LIST_RE.match(nxt)
                    if indent_of(nxt) > base:
                        body.append(strip_indent(nxt, content_indent))
                        i += 1
                    elif nm:
                        break  # sibling item (or a list of another kind at this level)
                    elif HEADING_RE.match(nxt) or FENCE_RE.match(nxt) or TABLE_SEP_RE.match(nxt):
                        break
                    else:
                        body.append(nxt.strip())  # lazy continuation of the item's paragraph
                        i += 1
                items.append(body)
                if i < n and lines[i].strip() == "" or i >= n:
                    break
                m2 = LIST_RE.match(lines[i]) if i < n else None
                if not (m2 and indent_of(lines[i]) == base and (m2.group(2)[0].isdigit()) == ordered):
                    break
            else:
                break
        # Loose (paragraphs keep their <p>) when items are separated by blank lines, or when an item has a blank
        # line between two of its own top-level blocks. Blank lines inside a nested list do not count.
        loose = blank_between or any(
            body[k] == "" and k > 0 and k + 1 < len(body) and body[k + 1].strip() and indent_of(body[k + 1]) == 0
            for body in items for k in range(len(body)))
        tag = "ol" if ordered else "ul"
        attr = ' start="%d"' % start if ordered and start != 1 else ""
        parts = ["<%s%s>" % (tag, attr)]
        for body in items:
            inner = self.blocks(body)
            if not loose:
                inner = [re.sub(r"^<p>(.*)</p>$", r"\1", frag, flags=re.S) for frag in inner]
            parts.append("<li>%s</li>" % "\n".join(inner))
        parts.append("</%s>" % tag)
        out.append("\n".join(parts))
        return i

    def toc(self):
        entries = [(lvl, hid, txt) for (lvl, hid, txt) in self.headings if lvl in (2, 3)]
        if not entries:
            return ""
        parts = ['<div class="toc">', "<p>Contents</p>", "<ul>"]
        open_sub = False
        for k, (lvl, hid, txt) in enumerate(entries):
            link = '<a href="#%s">%s</a>' % (hid, re.sub(r"</?a[^>]*>", "", txt))
            if lvl == 2:
                if open_sub:
                    parts.append("</ul></li>")
                    open_sub = False
                nxt_is_sub = k + 1 < len(entries) and entries[k + 1][0] == 3
                if nxt_is_sub:
                    parts.append("<li>%s<ul>" % link)
                    open_sub = True
                else:
                    parts.append("<li>%s</li>" % link)
            else:
                if not open_sub:
                    parts.append("<li><ul>")
                    open_sub = True
                parts.append("<li>%s</li>" % link)
        if open_sub:
            parts.append("</ul></li>")
        parts.append("</ul>")
        parts.append("</div>")
        return "\n".join(parts)


def convert(markdown_text):
    """Return the complete HTML document for a Markdown string."""
    lines = markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    r = Renderer()
    body = "\n".join(r.blocks(lines))
    body = body.replace(TOC_TOKEN, r.toc())
    title = html.escape(r.title or "Driver Documentation")
    return (
        "<!DOCTYPE html>\n"
        '<html lang="en">\n'
        "<head>\n"
        '<meta charset="utf-8">\n'
        '<meta http-equiv="X-UA-Compatible" content="IE=edge">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        "<!-- Generated from documentation.md by tools/mkdoc.py. Edit the Markdown, not this file. -->\n"
        "<title>%s</title>\n"
        "<style>\n%s\n</style>\n"
        "</head>\n"
        "<body>\n"
        '<div class="doc">\n%s\n</div>\n'
        "</body>\n"
        "</html>\n" % (title, CSS, body)
    )


def main(argv):
    args = [a for a in argv[1:] if not a.startswith("--")]
    check = "--check" in argv[1:]
    src = args[0] if len(args) > 0 else DEFAULT_IN
    dst = args[1] if len(args) > 1 else DEFAULT_OUT
    with open(src, "r", encoding="utf-8") as f:
        result = convert(f.read())
    if check:
        try:
            with open(dst, "r", encoding="utf-8") as f:
                current = f.read()
        except IOError:
            current = None
        if current != result:
            sys.stderr.write("%s is out of date; run tools/mkdoc.py\n" % dst)
            return 1
        print("%s is up to date" % dst)
        return 0
    with open(dst, "w", encoding="utf-8", newline="\n") as f:
        f.write(result)
    print("wrote %s (%d bytes)" % (dst, len(result.encode("utf-8"))))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
