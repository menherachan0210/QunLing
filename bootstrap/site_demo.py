"""A self-contained example shared by the starter draft and the unbound demo."""
FILES = {
    "index.html": """<!doctype html>
<html lang="zh-CN"><head>
<title>周末放映室</title><link rel="stylesheet" href="style.css">
</head><body>
<header><b><i></i> 周末放映室</b><span>群网站示例</span></header>
<main>
<div class="poster" aria-hidden="true">
  <div class="sun"></div>
  <div class="hill"></div><div class="cape"></div>
  <div class="sea"></div><div class="glint"></div>
  <div class="boat"></div><div class="bow"></div>
  <strong>海<br>边</strong>
  <small>THE WEEKEND FILM CLUB</small>
</div>
<section>
  <div class="label"><em></em> 每周六 · 20:00</div>
  <h1>今晚，<br>看点什么？</h1>
  <p>带上零食，来群里一起看电影。<br>选片困难就交给这张小票。</p>
  <div class="ticket">
    <div><small id="number">放映单 / 01</small><h2 id="movie" aria-live="polite">海边的夏天</h2></div>
    <button id="next">换一部 ↻</button>
  </div>
</section>
</main>
<footer>WEEKEND CINEMA <span>每周一部，散场再聊。</span></footer>
<script src="app.js"></script></body></html>""",
    "style.css": """*{box-sizing:border-box} body{margin:auto;max-width:1050px;padding:0 6vw;color:#162e32;background:#f9f4e6;font:15px/1.65 system-ui,sans-serif}
header,footer,.ticket{display:flex;align-items:center;justify-content:space-between;gap:8px}
header,footer{padding:20px 0;border-bottom:1px solid #16313444}
header b{font-size:18px;letter-spacing:1px}header span{font-size:12px;border:1px solid #16313466;border-radius:20px;padding:2px 12px}
i,em{display:inline-block;border-radius:50%;background:#fc592d;width:.85em;height:.85em}i{box-shadow:5px 0 #173d41;margin-right:8px}
footer{border-bottom:0;border-top:1px solid #16313444;font:11px monospace;letter-spacing:1px}
main{display:grid;grid-template-columns: .93fr 1fr;align-items:center;gap:8%;padding:6% 0}
.poster{aspect-ratio:4/5;position:relative;isolation:isolate;overflow:hidden;background:linear-gradient(#efa76b,#ffe7a2 60%);color:#fff6dd}
.poster div,.poster strong,.poster small{position:absolute}
.sun{background:#fa512a;left:22%;top:15%;width:58%;aspect-ratio:1;border-radius:50%}
.hill,.cape{bottom:30%;background:#338a88;inset-inline:0;height:45%;clip-path:polygon(0 30%,18% 40%,42% 68%,52% 66%,70% 80%,100% 98%,100% 100%,0 100%)}
.cape{transform:scaleX(-1);bottom:29%;height:35%;background:#104349}
.sea{inset:70% 0 0;background:repeating-linear-gradient(174deg,#217e7c 0 5px,#298c88 6px 8px)}
.glint{inset:70% 30% 5%;background:repeating-linear-gradient(0deg,#ffd088 0 2px,transparent 3px 6px);clip-path:polygon(0 2%,100% 0,33% 100%)}
.boat{bottom:21%;left:60%;width:8%;height:13%;background:#fff8df;clip-path:polygon(100% 0,100% 100%,0 100%)}
.bow{bottom:18%;left:58%;width:15%;height:2%;background:#13383c;clip-path:polygon(0 0,100% 0,80% 100%,20% 100%)}
.poster strong{left:7%;top:6%;font:900 clamp(35px,6vw,72px)/1.12 serif}
.poster small{bottom:4%;right:6%;letter-spacing:.18em;font:11px monospace}
.label{font-size:14px;letter-spacing:.1em;font-weight:700}
em{margin-right:6px;width:9px;height:9px}h1{font-size:clamp(35px,5.5vw,72px);line-height:1.14;letter-spacing:-.05em;margin:22px 0}
p{color:#506159;margin:0 0 26px}h2{font:700 clamp(18px,2.6vw,26px)/1.45 system-ui;margin:3px 0}
.ticket{border-block:1px dashed #48645780;padding:18px 0}
.ticket small{font:12px monospace;letter-spacing:.08em}
button{background:#14393c;color:white;border:0;border-radius:32px;padding:12px 18px;cursor:pointer;font-weight:600}
button:hover{background:#235a58}button:active{transform:scale(.97)}
@media(max-width:600px){main{display:flex;flex-direction:column;gap:25px;align-items:stretch;padding:24px 0}.poster{aspect-ratio:1.55}.sun{width:31%;left:34%}h1{font-size:36px;margin:12px 0}h1 br{display:none}p{margin-bottom:16px}header b{font-size:16px}}
""",
    "app.js": """const films = ['海边的夏天', '末班电车', '星球旅行社', '路过星期五'];
let current = 0;
document.getElementById('next').onclick = () => {
  current = (current + 1) % films.length;
  document.getElementById('movie').textContent = films[current];
  document.getElementById('number').textContent = '放映单 / 0' + (current + 1);
};""",
}


def starter(body):
    return {"group_id": body.get("group_id"), "revision": body.get("revision"),
            "action": "edit", "summary": "创建放映室示例",
            "edits": [{"path": path, "content": value} for path, value in FILES.items()]}
