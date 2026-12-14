"""A check page (/probe) for a content filter on the user's own network or browser that blocks some of the site's replies.

The page fetches the site's data in small pieces and reports back which pieces never arrive readable. Only numbers travel
in the page's requests and on its screen; the names of blocked items are written to the server log, so the operator can
leave those items out of the site rather than work around the filter.
"""
import json

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Connection check</title><style>body{font:16px system-ui,sans-serif;margin:40px;max-width:640px;color-scheme:light dark}b{font-size:20px}</style></head>
<body><h2>Connection check</h2><p id="s">Starting…</p><script>
const TOKEN='__TOKEN__';
async function get(u){try{const r=await fetch(u);const t=await r.text();JSON.parse(t);return true}catch(e){return false}}
(async()=>{const s=document.getElementById('s');const g=await (await fetch('/api/probe/n')).json();const blocked=[];let done=0,total=0;
 for(const k in g)total+=g[k];
 for(const k in g){for(let i=0;i<g[k];i+=20){const n=Math.min(20,g[k]-i);
   if(!(await get(`/api/probe/item?g=${k}&i=${i}&n=${n}`))){for(let j=i;j<i+n;j++)if(!(await get(`/api/probe/item?g=${k}&i=${j}&n=1`)))blocked.push([k,j])}
   done+=n;s.textContent=`Checked ${done} of ${total} pieces…`}}
 const tests={};const T=['/api/status','/api/coins','/api/bot','/api/stocks','/api/assistant','/api/probe/full?w=status','/api/probe/full?w=coins',
  '/api/probe/full?w=status&z=1','/api/probe/full?w=coins&z=1'];for(const kb of [1,4,8,16,32,64])T.push('/api/probe/pad?kb='+kb);
 for(const u of T){s.textContent='Checking whole replies… '+Object.keys(tests).length+' of '+T.length;tests[u]=await get(u)}
 await fetch('/api/probe/report',{method:'POST',headers:{'Content-Type':'application/json','X-Token':TOKEN},body:JSON.stringify({blocked,tests})});
 const nb=Object.values(tests).filter(x=>!x).length;s.innerHTML=`<b>Done.</b> Checked ${total} pieces and ${T.length} whole replies; ${blocked.length+nb} could not get through. The result has been sent to the site. You can tell Claude it's finished.`})()
</script></body></html>"""


def register(A):
    from flask import jsonify, request, session
    app = A.app

    def groups():
        st = app.view_functions["status"]().get_json()
        co = app.view_functions["coins"]().get_json()
        parts = [{"key": k, "value": v} for k, v in st.items() if k not in ("market", "quotes", "holdings", "trades")]
        return {"status": parts, "market": list(st.get("market", {}).values()), "quotes": [{k: v} for k, v in st.get("quotes", {}).items()],
                "holdings": st.get("holdings", []), "trades": st.get("trades", []), "coins": co.get("coins", [])}

    @app.get("/probe")
    def probe_page():
        return PAGE.replace("__TOKEN__", session.get("csrf", "") if A.AUTH else A.TOKEN)

    @app.get("/api/probe/n")
    def probe_n():
        return jsonify({k: len(v) for k, v in groups().items()})

    @app.get("/api/probe/item")
    def probe_item():
        g = groups().get(request.args.get("g", ""), [])
        i, n = int(request.args.get("i", 0)), max(1, min(20, int(request.args.get("n", 1))))
        return jsonify(g[i:i + n])

    @app.get("/api/probe/full")
    def probe_full():
        w = request.args.get("w")
        data = app.view_functions["status" if w == "status" else "coins"]().get_json()
        if request.args.get("z"):  # same content, every letter shifted: shows whether the words themselves are the trigger
            body = json.dumps(data)
            return jsonify(blob="".join(chr(ord(ch) + 1) if ch.isalpha() and ch not in "zZ" else ch for ch in body).replace('"', "'"))
        return jsonify(data)

    @app.get("/api/probe/pad")
    def probe_pad():
        kb = max(1, min(64, int(request.args.get("kb", 1))))
        return jsonify(pad="x" * (kb * 1024))

    @app.post("/api/probe/report")
    def probe_report():
        b = request.get_json(force=True, silent=True) or {}
        gs = groups()
        out = []
        for k, i in (b.get("blocked") or [])[:200]:
            try:
                out.append({"group": k, "item": gs[k][int(i)]})
            except (KeyError, IndexError, ValueError, TypeError):
                pass
        print("PROBE REPORT", json.dumps({"blocked": len(out), "items": out, "tests": b.get("tests")})[:20000], flush=True)
        return jsonify(ok=True)
