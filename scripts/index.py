import html as H
import os
import re
import stat
import sys
from hashlib import sha256

PACK = sys.argv[1] if len(sys.argv) > 1 else os.getcwd()
OUT = sys.argv[2] if len(sys.argv) > 2 else os.path.join(PACK, "index.html")
NAME = H.escape(os.path.basename(os.path.abspath(PACK)))
if os.path.isfile(os.path.join(PACK, "tools", "hachi.ps1")):
    NAME = "Hachinosu"
WORKSPACE = "projects" in sys.argv[3:] or os.path.isfile(os.path.join(PACK, "AGENTS.md"))
PUBLIC_DIRS = {"wiki", "rules", "agents", "skills", "templates", "domains"}
ROOT_DOCS = {"README.md", "AGENTS.md", "USAGE.md", "CHANGELOG.md", "GLOSSARY.md", "EVAL_CATALOG.md"}
EXCLUDE_DIRS = {".git", "node_modules", "target", "dist", "build", "__pycache__"} | set(sys.argv[3:])

CSS = """
:root{--bg:#f7f6f3;--fg:#1d1d1f;--mut:#6b6b70;--acc:#b45309;--line:#ddd9d1;--card:#fffefb;--hl:#ffe08a}
[data-theme=dark]{--bg:#141416;--fg:#e8e6e1;--mut:#9b9a95;--acc:#e0a458;--line:#33322f;--card:#1b1b1e;--hl:#6b5a1f}
[data-theme=sepia]{--bg:#f3ecdc;--fg:#3b2f24;--mut:#7d6b55;--acc:#9c5a1e;--line:#d9cbb2;--card:#efe6d2;--hl:#f0d38a}
*{box-sizing:border-box}
body{margin:0;font:16px/1.65 Georgia,'Times New Roman',serif;background:var(--bg);color:var(--fg);hyphens:auto}
#topbar{position:sticky;top:0;z-index:9;display:flex;gap:12px;align-items:center;padding:10px 16px;background:var(--card);border-bottom:1px solid var(--line);font-family:Consolas,monospace;font-size:13px}
#topbar b{font-size:14px}
#q{flex:1;max-width:520px;padding:7px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit}
#side .pin,.pin{color:var(--acc)}.folder summary{font:600 14px system-ui}.folder[hidden]{display:none}
#theme,#expand,#featured{padding:6px 10px;border:1px solid var(--line);border-radius:6px;background:var(--bg);color:var(--fg);font:inherit;cursor:pointer}
#progress{position:fixed;top:0;left:0;height:2px;background:var(--acc);z-index:10;width:0}
#wrap{display:flex;align-items:flex-start}
#side{position:sticky;top:49px;width:320px;max-height:calc(100vh - 49px);overflow:auto;padding:12px;border-right:1px solid var(--line);font-family:Consolas,monospace;font-size:12.5px;flex-shrink:0}
#side .grp{margin:12px 0 3px;color:var(--acc);font-weight:bold;text-transform:uppercase;font-size:11px;letter-spacing:.06em}
#side a{display:block;color:var(--fg);text-decoration:none;padding:2px 4px;border-radius:4px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
#side a:hover{background:var(--line)}
#side a.hide{display:none}
#side .meta{color:var(--mut);font-size:11px}
#main{padding:24px 40px;max-width:980px;min-width:0;flex:1}
article{border-bottom:1px solid var(--line);padding-bottom:26px;margin-bottom:34px;max-width:76ch}
article h1{margin:0 0 4px;font-size:26px;line-height:1.25}
.path{font-family:Consolas,monospace;font-size:12px;color:var(--mut);margin-bottom:10px;word-break:break-all}
details{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 12px;margin:10px 0;font-size:14px}
summary{cursor:pointer;color:var(--acc);font-family:Consolas,monospace;font-size:12.5px}
details ol,details ul{margin:6px 0 6px 20px;padding:0}
details li{margin:2px 0}
h2{font-size:21px;margin:26px 0 8px;line-height:1.3}
h3{font-size:18px;margin:20px 0 6px}
h4{font-size:16px;margin:16px 0 4px}
p{margin:8px 0}
ul,ol{margin:8px 0 8px 22px;padding:0}
li{margin:3px 0}
code{font-family:Consolas,monospace;font-size:13.5px;background:var(--line);padding:1px 4px;border-radius:3px;hyphens:none}
pre{background:var(--card);border:1px solid var(--line);border-radius:8px;padding:12px;overflow:auto;font-size:13px}
pre code{background:none;padding:0}
table{border-collapse:collapse;margin:10px 0;font-size:14px;display:block;overflow:auto;max-width:100%}
th,td{border:1px solid var(--line);padding:5px 9px;text-align:left;vertical-align:top}
th{background:var(--card)}
blockquote{margin:10px 0;padding:6px 14px;border-left:3px solid var(--acc);color:var(--mut)}
hr{border:0;border-top:1px solid var(--line);margin:20px 0}
a{color:var(--acc)}
mark{background:var(--hl);color:inherit;padding:0 1px}
#totop{position:fixed;right:18px;bottom:14px;font-family:Consolas,monospace;font-size:12px;background:var(--card);border:1px solid var(--line);border-radius:8px;padding:6px 10px;text-decoration:none;color:var(--fg)}
#hint{color:var(--mut);font-size:11px}
.kbd{border:1px solid var(--line);border-radius:4px;padding:0 5px;font-size:11px}
article{overflow-wrap:anywhere;scroll-margin-top:85px}
article :is(h1,h2,h3,h4){scroll-margin-top:85px}
#topbar{flex-wrap:wrap;gap:8px 12px}
#topbar .count{white-space:nowrap;color:var(--mut);font-size:12px}
#q{min-width:120px}
#empty{margin:24px 0}
@media(max-width:1140px){#hint{display:none}}
@media(max-width:900px){#wrap{display:block}#side{position:static;width:100%;max-height:42vh;border:0}#main{padding:18px}#topbar .count{display:none}}
@media(max-width:630px){
  #topbar{padding:10px 14px;gap:8px;justify-content:space-between}
  #topbar b{max-width:31%;white-space:nowrap;text-overflow:ellipsis;overflow:hidden;font-size:12px}
  #q{flex:1 0 100%;order:5;max-width:none;font-size:16px}
  #expand,#theme,#featured{padding:6px;font-size:11px}#topbar{flex-wrap:wrap}
  article,article :is(h1,h2,h3,h4){scroll-margin-top:135px}
  #main{padding:16px}
  article h1{font-size:23px}
}
"""

JS = """
const docs=[...document.querySelectorAll('article')];
const links=[...document.querySelectorAll('#side a')];
const q=document.getElementById('q');
const textOf=id=>document.getElementById(id+'-text')?.textContent.toLowerCase()||'';
let onlyImportant=false;
const featured=document.getElementById('featured');
featured.onclick=()=>{onlyImportant=!onlyImportant;featured.setAttribute('aria-pressed',String(onlyImportant));featured.textContent=onlyImportant?'Все':'Важное';setQuery(q.value)};
let matches=[];
function setQuery(v){
  const s=v.trim().toLowerCase();
  matches=[];
  cur=-1;
  document.getElementById('empty').hidden=true;
  for(const a of links){
    const id=a.getAttribute('href').slice(1);
    const byName=a.dataset.f.includes(s);
    const byText=textOf(id).includes(s);
    const pinned=!!document.getElementById(id).querySelector('.pin');
    a.classList.toggle('hide',(onlyImportant&&!pinned)||(!byName&&!byText));
    if(byText&&!byName)matches.push(id);
  }
  for(const g of document.querySelectorAll('.folder')){
    g.hidden=!g.querySelector('a:not(.hide)');
    g.open=!!s || g.querySelector('summary').textContent.startsWith('Для начала');
  }
  const visible=new Set(links.filter(a=>!a.classList.contains('hide')).map(a=>a.getAttribute('href').slice(1)));
  docs.forEach(d=>d.style.display=visible.has(d.id)?'':'none');
  order=docs.filter(d=>visible.has(d.id)).map(d=>d.id);
  document.getElementById('empty').hidden=order.length>0;
}
q.addEventListener('input',()=>setQuery(q.value));
document.addEventListener('keydown',e=>{
  if(e.key==='/'&&document.activeElement!==q){e.preventDefault();q.focus();}
  else if(e.key==='Escape'){q.value='';setQuery('');q.blur();}
});
let order=docs.map(d=>d.id),cur=-1;
function jump(n){if(!order.length)return;cur=Math.max(0,Math.min(order.length-1,n));document.getElementById(order[cur]).scrollIntoView();}
document.addEventListener('keydown',e=>{
  if(document.activeElement===q)return;
  if(e.key==='j')jump(cur+1);else if(e.key==='k')jump(cur-1);
  else if(e.key==='g')jump(0);else if(e.key==='G')jump(order.length-1);
});
const themes=['light','dark','sepia'];
let ti=themes.indexOf(localStorage.getItem('reader-theme')||'light');
function applyTheme(){document.documentElement.dataset.theme=themes[ti];localStorage.setItem('reader-theme',themes[ti]);document.getElementById('theme').textContent='тема: '+themes[ti];}
document.getElementById('theme').onclick=()=>{ti=(ti+1)%3;applyTheme();};
applyTheme();
window.addEventListener('scroll',()=>{
  const h=document.documentElement;
  document.getElementById('progress').style.width=(h.scrollTop/(h.scrollHeight-h.clientHeight)*100)+'%';
},{passive:true});
let expanded=false;
document.getElementById('expand').onclick=()=>{
  expanded=!expanded;
  document.querySelectorAll('details').forEach(d=>d.open=expanded);
  document.getElementById('expand').textContent=expanded?'свернуть всё':'раскрыть всё';
};
"""

INLINE_CODE = re.compile(r"`([^`]+)`")
IMPORTANT = re.compile(r"⚠|ВАЖНО|КРИТ\b|P0\b")


def render_link(match):
    label, url = match.groups()
    # Input has already been HTML-escaped. Only relative links and HTTP(S) are useful here.
    target = H.unescape(url).strip()
    if not re.match(r"^https?://", target, re.I) and (
        ":" in target or target.startswith(("/", "\\")) or any(ord(c) < 32 for c in target)
    ):
        return label
    return f'<a href="{url}">{label}</a>'


def inline(text):
    parts = INLINE_CODE.split(text)
    out = []
    for i, part in enumerate(parts):
        if i % 2 == 1:
            out.append("<code>" + part + "</code>")
            continue
        part = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", part)
        part = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", render_link, part)
        out.append(part)
    return "".join(out)


def anchor_of(path, n):
    s = re.sub(r"[^a-z0-9]+", "-", path.lower()).strip("-")
    return f"{s}-{sha256(path.encode()).hexdigest()[:10]}--{n}"


def md_to_html(text, path):
    """Markdown -> HTML. Возвращает (html, headings, important_lines, plain_text)."""
    lines = text.split("\n")
    out, heads, important = [], [], []
    i = 0
    h = 0
    in_list = None
    while i < len(lines):
        line = lines[i]
        if line.startswith("```"):
            block = []
            i += 1
            while i < len(lines) and not lines[i].startswith("```"):
                block.append(lines[i])
                i += 1
            i += 1
            out.append("<pre><code>" + H.escape("\n".join(block)) + "</code></pre>")
            continue
        m = re.match(r"^(#{1,4})\s+(.*)$", line)
        if m:
            h += 1
            lvl = len(m.group(1))
            text_h = m.group(2)
            aid = anchor_of(path, h)
            heads.append((lvl, text_h, aid))
            out.append(f'<h{lvl} id="{aid}">{inline(H.escape(text_h))}</h{lvl}>')
            i += 1
            continue
        if line.strip().startswith("|"):
            rows = [line.strip()]
            i += 1
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i].strip())
                i += 1
            cells = [[c.strip() for c in r.strip("|").split("|")] for r in rows]
            body = [c for c in cells if not all(re.fullmatch(r":?-{3,}:?", x or "---") for x in c)]
            if body:
                out.append("<table><thead><tr>" + "".join(f"<th>{inline(H.escape(c))}</th>" for c in body[0]) + "</tr></thead><tbody>")
                for r in body[1:]:
                    out.append("<tr>" + "".join(f"<td>{inline(H.escape(c))}</td>" for c in r) + "</tr>")
                out.append("</tbody></table>")
            continue
        m = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", line)
        if m:
            kind = "ol" if m.group(2)[0].isdigit() else "ul"
            if in_list != kind:
                if in_list:
                    out.append(f"</{in_list}>")
                out.append(f"<{kind}>")
                in_list = kind
            out.append("<li>" + inline(H.escape(m.group(3))) + "</li>")
            if IMPORTANT.search(line):
                important.append(line.strip()[:200])
            i += 1
            continue
        if in_list:
            out.append(f"</{in_list}>")
            in_list = None
        if line.strip().startswith(">"):
            out.append("<blockquote>" + inline(H.escape(line.strip()[1:].strip())) + "</blockquote>")
            i += 1
            continue
        if re.fullmatch(r"-{3,}|\*{3,}", line.strip()):
            out.append("<hr>")
            i += 1
            continue
        if not line.strip():
            i += 1
            continue
        para = [line]
        i += 1
        while i < len(lines) and lines[i].strip() and not re.match(r"^(#{1,4}\s|\||\s*([-*]|\d+\.)\s|>|```)", lines[i]):
            para.append(lines[i])
            i += 1
        joined = " ".join(x.strip() for x in para)
        out.append("<p>" + inline(H.escape(joined)) + "</p>")
        if IMPORTANT.search(joined):
            important.append(joined[:200])
    if in_list:
        out.append(f"</{in_list}>")
    plain = re.sub(r"<[^>]+>", " ", "\n".join(out))
    return "\n".join(out), heads, important, plain


def is_link(path: str) -> bool:
    """Junction/symlink: не спускаться (иначе индексируется весь диск за ссылкой)."""
    if os.path.islink(path):
        return True
    try:
        attrs = os.lstat(path).st_file_attributes
    except (AttributeError, OSError):
        return False
    return bool(attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT)


files = []
for root, dirs, names in os.walk(PACK):
    if WORKSPACE and root == PACK:
        dirs[:] = [d for d in dirs if d in PUBLIC_DIRS]
        names = [name for name in names if name in ROOT_DOCS]
    dirs[:] = sorted(
        d for d in dirs if d not in EXCLUDE_DIRS and not is_link(os.path.join(root, d))
        and (not WORKSPACE or (not d.startswith(".") and d.lower() not in
             {"local", "scratch", "inbox", "archive", "references", "state", "projects"}))
    )
    for n in sorted(names):
        if n.lower().endswith(".md"):
            full = os.path.join(root, n)
            if is_link(full) or not os.path.isfile(full) or (WORKSPACE and n.lower().endswith(".local.md")):
                continue
            rel = os.path.relpath(full, PACK).replace("\\", "/")
            files.append((rel, full))
files.sort(key=lambda x: (x[0].count("/"), x[0].lower()))

side = {}
READ_FIRST = {"README.md", "USAGE.md", "domains/README.md", "rules/verification.md", "wiki/README.md"}
sections = []
total_words = 0
for rel, full in files:
    aid = anchor_of(rel, 0)
    text = open(full, encoding="utf-8", errors="replace").read()
    body, heads, important, plain = md_to_html(text, rel)
    words = len(plain.split())
    total_words += words
    minutes = max(1, round(words / 170))
    folder = rel.partition("/")[0] if "/" in rel else "Корень"
    group = "Для начала" if rel in READ_FIRST else folder
    side.setdefault(group, []).append(f'<a href="#{aid}" data-f="{H.escape(rel.lower())}">{H.escape(rel)} <span class="meta">· {minutes} мин</span></a>')
    toc = ""
    big_heads = [hd for hd in heads if hd[0] <= 3]
    if len(big_heads) > 2:
        items = "".join(f'<li><a href="#{a}">{H.escape(t)}</a></li>' for _, t, a in big_heads)
        toc = f'<details><summary>оглавление ({len(big_heads)})</summary><ol>{items}</ol></details>'
    imp = ""
    if important:
        items = "".join(f"<li>{inline(H.escape(x))}</li>" for x in important[:12])
        more = f" и ещё {len(important) - 12}" if len(important) > 12 else ""
        imp = f'<details><summary>важное ({len(important)}{more})</summary><ul>{items}</ul></details>'
    # Ссылка на сам .md: от корня пакета (детерминированно, не зависит от места OUT);
    # через диски - абсолютный file:///.
    try:
        md_href = os.path.relpath(full, PACK).replace(os.sep, "/")
    except ValueError:
        md_href = "file:///" + os.path.abspath(full).replace("\\", "/")
    badge = '<strong class="pin">Важно для чтения</strong> ' if rel in READ_FIRST else ''
    sections.append(
        f'<article id="{aid}"><div class="path">{badge}<a href="{H.escape(md_href)}">{H.escape(rel)}</a> · {words} слов · ~{minutes} мин чтения '
        f'<a href="#topbar" style="text-decoration:none">↑</a></div>{imp}{toc}{body}'
        f'<div id="{aid}-text" style="display:none">{H.escape(plain)}</div></article>'
    )

nav = "".join(
    f'<details class="folder"{" open" if group == "Для начала" else ""}><summary>{H.escape(group)} · {len(items)}</summary>{"".join(items)}</details>'
    for group, items in sorted(side.items(), key=lambda pair: (pair[0] != "Для начала", pair[0]))
)
doc = f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{NAME} · читатель документов</title>
<style>{CSS}</style></head>
<body>
<div id="progress"></div>
<div id="topbar"><b>{NAME}</b><span class="count">{len(files)} док. · {total_words} слов</span>
<input id="q" type="search" aria-label="Поиск по документам" placeholder="Поиск по имени и тексту">
<button id="featured" aria-pressed="false">Важное</button><button id="theme">тема</button><button id="expand">раскрыть всё</button>
<span id="hint"><span class="kbd">/</span> поиск · <span class="kbd">j</span>/<span class="kbd">k</span> навигация · <span class="kbd">Esc</span> сброс</span></div>
<div id="wrap"><nav id="side">{nav}</nav><main id="main"><p id="empty" role="status" hidden>Совпадений нет. Измените запрос или нажмите Esc.</p>{''.join(sections)}</main></div>
<a id="totop" href="#topbar">↑ наверх</a>
<script>{JS}</script>
</body></html>"""

os.makedirs(os.path.dirname(os.path.abspath(OUT)), exist_ok=True)
with open(OUT, "w", encoding="utf-8") as f:
    f.write(doc)
print(f"{PACK}: {len(files)} md -> {OUT} ({len(doc)} chars, {total_words} слов)")
