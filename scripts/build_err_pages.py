#!/usr/bin/env python3
"""Generate the nginx error pages in err_html/ (same look as the landing page and console:
pixel type, ink borders with hard shadows, a mint window title bar on a grid background), in
the dark theme that is the site default (app/static/theme.css; no script here, so no light switch).

They are served by nginx itself (see the bank-tls site config), so they must not depend on the
app being up: no images, no scripts, only Google Fonts like the rest of the site.

    python scripts/build_err_pages.py
"""
from pathlib import Path

PAGES = {
    401: ("Sign in first", "You need to be signed in to see this.",
          ["Sign in with Discord from the home page", "Your session may have expired"]),
    403: ("Not allowed", "Your account can't open this.",
          ["This belongs to another customer or business", "An admin may have restricted your account"]),
    404: ("Not found", "There's nothing at this address.",
          ["The link may be mistyped or out of date", "The page may have moved"]),
    429: ("Slow down", "Too many requests in a short time.",
          ["Wait a minute and try again", "Automated clients should back off"]),
    500: ("Something broke", "The bank hit an error handling that.",
          ["Nothing was lost: every posting is checked before it is written", "Try again in a moment"]),
    502: ("Bank is closed", "The bank isn't answering right now.",
          ["It is probably restarting after a deploy", "Try again in a minute"]),
    503: ("Back soon", "The bank is down for maintenance.",
          ["Balances and postings are safe", "Try again in a few minutes"]),
    504: ("Took too long", "The bank didn't answer in time.",
          ["It may be under heavy load", "Try again in a minute"]),
}

TEMPLATE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{code} {title} | Bank</title>
<link rel="icon" type="image/png" sizes="32x32" href="/static/favicon-32.png">
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Press+Start+2P&family=VT323&family=Nunito:wght@600;700;800&display=swap" rel="stylesheet">
<style>
:root{{color-scheme:dark;--bg:#101215;--fg:#ECEEF0;--ink:#CDD3D8;--mut:#9BA2A9;--acc:#3DDC84;--on-acc:#101215;--mint:#173A2B;--bad:#FF6B6E;--red:#E5484D;--ok:#4ADE9A;--card:#1A1D21;--rule:#4A5057;
  --pixel:'Press Start 2P',monospace;--digits:VT323,monospace}}
*{{box-sizing:border-box}}
body{{margin:0;min-height:100vh;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:24px 16px;color:var(--fg);
  font:700 15px/1.45 Nunito,system-ui,sans-serif;background-color:var(--bg);
  background-image:linear-gradient(rgba(236,238,240,.045) 1px,transparent 1px),linear-gradient(90deg,rgba(236,238,240,.045) 1px,transparent 1px);background-size:32px 32px}}
a{{color:var(--fg)}} a:hover{{color:var(--ok)}}
.brand{{font:14px/1.6 var(--pixel);margin:0 0 18px;text-decoration:none}}
.box{{width:100%;max-width:460px;border:2px solid var(--ink);background:var(--card);box-shadow:6px 6px 0 var(--ink);padding:18px}}
.box>h2{{display:flex;align-items:center;gap:8px;min-height:30px;margin:-18px -18px 18px;padding:0 10px;font:9px/1.6 var(--pixel);text-transform:uppercase;
  background:var(--mint);border-bottom:2px solid var(--ink);user-select:none}}
.lights{{margin-left:auto;display:flex;gap:6px}} .lights i{{width:12px;height:12px;border:1px solid var(--ink);background:var(--acc)}} .lights i+i{{background:var(--red)}}
.code{{font:96px/1 var(--digits);color:{color};margin:0;letter-spacing:2px}}
h1{{font:clamp(13px,3.6vw,16px)/1.6 var(--pixel);margin:6px 0 10px;text-transform:uppercase;text-wrap:balance}}
.sub{{margin:0 0 18px;color:var(--mut)}}
.btn{{display:inline-block;font:8px/1.6 var(--pixel);text-transform:uppercase;color:var(--on-acc);background:var(--acc);border:2px solid var(--ink);box-shadow:3px 3px 0 var(--ink);
  padding:10px 14px;text-decoration:none}}
.btn:hover{{filter:brightness(1.08);color:var(--on-acc)}} .btn:active{{transform:translate(3px,3px);box-shadow:none}}
h4{{font:7px/1.6 var(--pixel);text-transform:uppercase;color:var(--mut);margin:24px 0 4px;padding-bottom:4px;border-bottom:2px solid var(--ink)}}
ul{{list-style:none;margin:0;padding:0}} li{{padding:7px 0;border-bottom:1px dashed var(--rule);color:var(--mut)}} li:last-child{{border-bottom:0}}
li::before{{content:'>';font:18px/1 var(--digits);color:var(--ok);margin-right:8px}}
.foot{{margin-top:18px;font:18px/1 var(--digits);color:var(--mut)}}
</style></head>
<body>
<a class="brand" href="/">Bank.</a>
<main class="box">
<h2>error {code}<span class="lights"><i></i><i></i></span></h2>
<p class="code">{code}</p>
<h1>{title}</h1>
<p class="sub">{subtitle}</p>
<a class="btn" href="/">Back to the bank</a>
<h4>What happened?</h4>
<ul>
{items}
</ul>
</main>
<p class="foot">HTTP {code}</p>
</body></html>
"""

out = Path(__file__).resolve().parent.parent / "err_html"
out.mkdir(exist_ok=True)
for code, (title, subtitle, items) in PAGES.items():
    color = "var(--bad)" if code >= 500 else "var(--ok)"
    html = TEMPLATE.format(code=code, title=title, subtitle=subtitle, color=color,
                           items="\n".join(f"<li>{i}</li>" for i in items))
    (out / f"{code}.html").write_text(html)
    print(f"wrote err_html/{code}.html")
print("install on the host with: sudo cp err_html/*.html /var/www/bank-err/")
