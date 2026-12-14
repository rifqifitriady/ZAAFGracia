"""Generate the README hero banner and architecture diagram (dark and light) for ZAAF Gracia.

Usage, from the repository root (Python 3 standard library only, plus ffmpeg for the logo crop):

    ffmpeg -i assets/brand/zaaf-gracia-logo.png -vf "crop=680:680:287:183,scale=128:128:flags=lanczos" \
        -pix_fmt rgba /tmp/zaaf-logo-128.png
    python3 docs/assets/readme/make_svgs.py docs/assets/readme /tmp/zaaf-logo-128.png

The architecture diagram names the status of work that is not on main yet (C2 distribution, E3 health
checks): update those labels here and regenerate when they land.
"""
import base64, sys, pathlib

OUT = pathlib.Path(sys.argv[1])
LOGO = base64.b64encode(pathlib.Path(sys.argv[2]).read_bytes()).decode()

THEMES = {
    'dark': dict(bg1='#120a2e', bg2='#24125c', dot='#2c1d61', panel='#1c1146', panel2='#2a1966', stroke='#44309a',
                 text='#f5f1ff', muted='#c6b9ee', dim='#9686c9', accent='#b9a6ff', primary='#8b6cf0', pink='#e879f9',
                 cyan='#22d3ee', green='#34d399', red='#fb7185', amber='#fbbf24', halo='#7c5cff', edge='#6d5bb8', scheme='dark'),
    'light': dict(bg1='#fbf9ff', bg2='#ece4fb', dot='#ddd2f3', panel='#ffffff', panel2='#f3edfd', stroke='#d6caef',
                  text='#201a32', muted='#5b5170', dim='#7d7296', accent='#6941c6', primary='#6941c6', pink='#b5179e',
                  cyan='#0e7490', green='#17804f', red='#b42336', amber='#805500', halo='#a78bfa', edge='#a596cc', scheme='light'),
}
SANS = "-apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif"
MONO = "ui-monospace,SFMono-Regular,Menlo,Consolas,monospace"


def banner(t):
    W, H = 1200, 360
    clients = [('web app', 112), ('mobile', 180), ('service', 248)]
    gx0, gx1, gy0, gy1 = 820, 966, 92, 268
    backends = [('orders', '2 endpoints', 104), ('catalog', '1 endpoint', 168), ('echo', '1 endpoint', 232)]
    cy_mid = 180
    s = []
    a = s.append
    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" '
      f'aria-label="ZAAF Gracia, an open-source API gateway: requests from clients flow through gatewayd, which matches a route, '
      f'applies JWT and rate-limit policies and Lua plugins, then sends them to the upstream backends">')
    a('<style>'
      f'.title{{font-family:{SANS};font-size:60px;font-weight:800;letter-spacing:-1.5px;fill:{t["text"]}}}'
      f'.eyebrow{{font-family:{SANS};font-size:14px;font-weight:700;letter-spacing:4px;fill:{t["accent"]}}}'
      f'.tag{{font-family:{SANS};font-size:19px;fill:{t["muted"]}}}'
      f'.pill{{font-family:{SANS};font-size:13.5px;font-weight:600;fill:{t["text"]}}}'
      f'.lbl{{font-family:{SANS};font-size:12.5px;font-weight:600;fill:{t["text"]}}}'
      f'.sub{{font-family:{MONO};font-size:10.5px;fill:{t["dim"]}}}'
      f'.col{{font-family:{SANS};font-size:10.5px;font-weight:700;letter-spacing:2.5px;fill:{t["dim"]}}}'
      f'.gw{{font-family:{MONO};font-size:14px;font-weight:700;fill:{t["text"]}}}'
      f'.st{{font-family:{SANS};font-size:11.5px;font-weight:600;fill:{t["text"]}}}'
      f'.log{{font-family:{MONO};font-size:11.5px;fill:{t["dim"]}}}'
      f'.edge{{fill:none;stroke:{t["edge"]};stroke-width:1.3;opacity:.55}}'
      '.rise{animation:rise .9s cubic-bezier(.2,.8,.2,1) both}'
      '.stage{animation:stage 2.4s ease-in-out infinite}'
      '.log1,.log2,.log3{opacity:0;animation:logline 9s linear infinite}.log2{animation-delay:3s}.log3{animation-delay:6s}'
      '.beat{animation:beat 2.2s ease-in-out infinite;transform-box:fill-box;transform-origin:center}'
      '.still{display:none}'
      '@keyframes rise{from{opacity:0;transform:translateY(12px)}}'
      '@keyframes stage{0%,100%{opacity:.18}20%,40%{opacity:.9}60%{opacity:.18}}'
      '@keyframes logline{0%{opacity:0}4%,30%{opacity:1}34%,100%{opacity:0}}'
      '@keyframes beat{0%,100%{transform:scale(1);opacity:1}50%{transform:scale(1.6);opacity:.35}}'
      '@media (prefers-reduced-motion:reduce){*{animation:none!important}.packets{display:none}.still{display:inline}.log1{opacity:1}}'
      '</style>')
    a('<defs>'
      f'<linearGradient id="bg" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="{t["bg1"]}"/><stop offset="1" stop-color="{t["bg2"]}"/></linearGradient>'
      f'<radialGradient id="halo" cx="0.74" cy="0.5" r="0.4"><stop offset="0" stop-color="{t["halo"]}" stop-opacity="0.5"/><stop offset="1" stop-color="{t["halo"]}" stop-opacity="0"/></radialGradient>'
      f'<linearGradient id="brand" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#f472f5"/><stop offset=".55" stop-color="#6d4bff"/><stop offset="1" stop-color="#22d3ee"/></linearGradient>'
      f'<pattern id="dots" width="22" height="22" patternUnits="userSpaceOnUse"><circle cx="1.5" cy="1.5" r="1.2" fill="{t["dot"]}"/></pattern>'
      f'<clipPath id="clip"><rect width="{W}" height="{H}" rx="22"/></clipPath>'
      f'<marker id="ar" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" markerHeight="6" orient="auto"><path d="M0,0 L10,5 L0,10 z" fill="{t["edge"]}"/></marker>'
      '</defs>')
    a('<g clip-path="url(#clip)">')
    a(f'<rect width="{W}" height="{H}" fill="url(#bg)"/><rect width="{W}" height="{H}" fill="url(#dots)" opacity=".75"/>'
      f'<rect width="{W}" height="{H}" fill="url(#halo)" opacity=".45"/>')
    # column labels
    a(f'<text x="690" y="74" text-anchor="middle" class="col">CLIENTS</text>'
      f'<text x="{(gx0+gx1)//2}" y="74" text-anchor="middle" class="col">GATEWAY</text>'
      f'<text x="1100" y="74" text-anchor="middle" class="col">UPSTREAMS</text>')
    # edges
    paths_in, paths_out = [], []
    for _, y in clients:
        p = f'M730,{y} C772,{y} 778,{cy_mid} {gx0},{cy_mid}'
        paths_in.append(p)
        a(f'<path class="edge" d="{p}" marker-end="url(#ar)"/>')
    for _, _, y in backends:
        yb = y + 22
        p = f'M{gx1},{cy_mid} C{gx1+36},{cy_mid} {gx1+40},{yb} 1036,{yb}'
        paths_out.append(p)
        a(f'<path class="edge" d="{p}" marker-end="url(#ar)"/>')
    # packets (SMIL), drawn under the gateway box so they vanish inside it while being processed
    cols = [t['pink'], t['accent'], t['cyan']]
    plan = [(0, 0, 0.0, 3.6), (1, 1, 0.9, 3.9), (2, 2, 1.8, 3.4), (0, 1, 2.7, 4.1), (1, 0, 3.4, 3.7), (2, 2, 4.4, 4.0), (1, 2, 5.3, 3.5)]
    a('<g class="packets">')
    for i, (ci, bi, begin, dur) in enumerate(plan):
        y = clients[ci][1]
        yb = backends[bi][2] + 22
        path = (f'M730,{y} C772,{y} 778,{cy_mid} {gx0},{cy_mid} L{gx1},{cy_mid} '
                f'C{gx1+36},{cy_mid} {gx1+40},{yb} 1036,{yb}')
        c = cols[i % 3]
        a(f'<circle r="4.2" fill="{c}" opacity="0"><animateMotion dur="{dur}s" begin="{begin}s" repeatCount="indefinite" path="{path}"/>'
          f'<animate attributeName="opacity" dur="{dur}s" begin="{begin}s" repeatCount="indefinite" values="0;1;1;0" keyTimes="0;.08;.9;1"/></circle>')
    # one request refused by the rate limit: it stops at the gateway and a 429 appears
    rp = f'M730,{clients[2][1]} C772,{clients[2][1]} 778,{cy_mid} {gx0-4},{cy_mid}'
    a(f'<circle r="4.2" fill="{t["red"]}" opacity="0"><animateMotion dur="6.2s" begin="2.2s" repeatCount="indefinite" path="{rp}" keyPoints="0;1;1" keyTimes="0;.32;1" calcMode="linear"/>'
      f'<animate attributeName="opacity" dur="6.2s" begin="2.2s" repeatCount="indefinite" values="0;1;1;0;0" keyTimes="0;.05;.36;.5;1"/></circle>')
    a(f'<text x="{gx0-30}" y="{cy_mid+26}" class="sub" font-weight="700" fill="{t["red"]}" style="fill:{t["red"]}" opacity="0">429'
      f'<animate attributeName="opacity" dur="6.2s" begin="2.2s" repeatCount="indefinite" values="0;0;1;1;0;0" keyTimes="0;.32;.36;.52;.6;1"/></text>')
    a('</g>')
    # static packets for reduced motion
    a(f'<g class="still"><circle cx="770" cy="{clients[0][1]+10}" r="4.2" fill="{t["pink"]}"/><circle cx="790" cy="{cy_mid-4}" r="4.2" fill="{t["accent"]}"/>'
      f'<circle cx="1000" cy="{backends[1][2]+12}" r="4.2" fill="{t["cyan"]}"/></g>')
    # clients
    for i, (name, y) in enumerate(clients):
        a(f'<g class="rise" style="animation-delay:{.5+i*.08:.2f}s"><rect x="650" y="{y-15}" width="80" height="30" rx="15" fill="{t["panel"]}" stroke="{t["stroke"]}"/>'
          f'<text x="690" y="{y+4.5}" text-anchor="middle" class="lbl">{name}</text></g>')
    # gateway
    a(f'<g class="rise" style="animation-delay:.4s"><rect x="{gx0}" y="{gy0}" width="{gx1-gx0}" height="{gy1-gy0}" rx="22" fill="{t["panel"]}" stroke="url(#brand)" stroke-width="2"/>'
      f'<text x="{(gx0+gx1)/2}" y="{gy0+30}" text-anchor="middle" class="gw">gatewayd</text>')
    stages = ['route match', 'JWT · rate limit', 'Lua plugins']
    for i, st in enumerate(stages):
        y = gy0 + 48 + i * 38
        a(f'<rect x="{gx0+14}" y="{y}" width="{gx1-gx0-28}" height="28" rx="14" fill="{t["panel2"]}" stroke="{t["stroke"]}"/>'
          f'<rect class="stage" style="animation-delay:{i*.4:.1f}s" x="{gx0+14}" y="{y}" width="{gx1-gx0-28}" height="28" rx="14" fill="{t["primary"]}" opacity=".18"/>'
          f'<text x="{(gx0+gx1)/2}" y="{y+18.5}" text-anchor="middle" class="st">{st}</text>')
    a(f'<text x="{(gx0+gx1)/2}" y="{gy1-14}" text-anchor="middle" class="sub">Rust · Pingora</text></g>')
    # backends
    for i, (name, sub, y) in enumerate(backends):
        a(f'<g class="rise" style="animation-delay:{.7+i*.08:.2f}s"><rect x="1040" y="{y}" width="124" height="44" rx="12" fill="{t["panel"]}" stroke="{t["stroke"]}"/>'
          f'<text x="1054" y="{y+19}" class="lbl">{name}</text><text x="1054" y="{y+34}" class="sub">{sub}</text>'
          f'<circle class="beat" style="animation-delay:{i*.5:.1f}s" cx="1148" cy="{y+16}" r="3.6" fill="{t["green"]}"/></g>')
    # brand block
    a(f'<g class="rise" style="animation-delay:.05s"><rect x="64" y="66" width="84" height="84" rx="22" fill="{t["panel"]}" stroke="{t["stroke"]}"/>'
      f'<image x="74" y="76" width="64" height="64" href="data:image/png;base64,{LOGO}"/></g>')
    a(f'<g class="rise" style="animation-delay:.2s"><text x="170" y="126" class="title">ZAAF <tspan fill="{t["accent"]}">Gracia</tspan></text></g>')
    a(f'<g class="rise" style="animation-delay:.32s"><text x="173" y="154" class="eyebrow">OPEN-SOURCE API GATEWAY</text></g>')
    a('<g class="rise" style="animation-delay:.45s"><text x="64" y="202" class="tag">Route, secure and observe HTTP, gRPC and WebSocket</text>'
      '<text x="64" y="229" class="tag">traffic with a Rust data plane and a web console.</text></g>')
    pills = [('Rust · Pingora', t['pink']), ('JWT · rate limit', t['accent']), ('Lua plugins', t['cyan']), ('Hot reload', t['green'])]
    x = 64.0
    for i, (p, c) in enumerate(pills):
        w = 36 + len(p) * 7.4
        a(f'<g class="rise" style="animation-delay:{.6+i*.1:.2f}s"><rect x="{x:.1f}" y="254" width="{w:.0f}" height="32" rx="16" fill="{t["panel"]}" stroke="{t["stroke"]}"/>'
          f'<circle cx="{x+16:.1f}" cy="270" r="4.5" fill="{c}"/><text x="{x+27:.1f}" y="274.5" class="pill">{p}</text></g>')
        x += w + 10
    logs = [
        '{"method":"GET","path":"/orders","route_id":"orders-api","backend_id":"orders","status":200,"policy":"allowed"}',
        '{"method":"GET","path":"/catalog","route_id":"catalog-api","backend_id":"catalog","status":200,"policy":null}',
        '{"method":"GET","path":"/api/echo","route_id":"echo-route","status":429,"error":"rate_limited","policy":"rate_limited"}',
    ]
    for i, line in enumerate(logs):
        esc = line.replace('&', '&amp;').replace('<', '&lt;').replace('"', '&quot;')
        a(f'<text x="64" y="327" class="log log{i+1}">{esc}</text>')
    a('</g>')
    a(f'<rect x=".5" y=".5" width="{W-1}" height="{H-1}" rx="22" fill="none" stroke="{t["stroke"]}"/>')
    a('</svg>')
    return '\n'.join(s) + '\n'


def arch(t):
    W, H = 1200, 660
    s = []
    a = s.append
    a(f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="{W}" height="{H}" role="img" '
      'aria-label="ZAAF Gracia architecture: clients reach gatewayd, the Rust data plane on Pingora, which runs listener, route match, '
      'JWT and rate-limit policies, Lua plugins and weighted upstream selection before the backends. gatewayd exposes an admin socket, '
      'Prometheus metrics and a JSON access log. The web console and zaaf-console manage one gateway locally through gatewayd check, '
      'explain and the admin socket. The control plane gateway-control (C1, on main) keeps drafts, validation, publishing, audit and an '
      'outbox in PostgreSQL; distribution to nodes (C2) is in progress and upstream health checks (E3) are in review">')
    a('<style>'
      f'.hd{{font-family:{SANS};font-size:12px;font-weight:700;letter-spacing:3px;fill:{t["accent"]}}}'
      f'.bt{{font-family:{SANS};font-size:15px;font-weight:700;fill:{t["text"]}}}'
      f'.bs{{font-family:{MONO};font-size:11.5px;fill:{t["muted"]}}}'
      f'.st{{font-family:{SANS};font-size:13px;font-weight:700;fill:{t["text"]}}}'
      f'.ss{{font-family:{MONO};font-size:10.5px;fill:{t["muted"]}}}'
      f'.lb{{font-family:{MONO};font-size:10.5px;fill:{t["dim"]}}}'
      f'.ft{{font-family:{SANS};font-size:12.5px;fill:{t["muted"]}}}'
      '.box{animation:rise .7s cubic-bezier(.2,.8,.2,1) both}'
      '.mv{stroke-dasharray:6 6;animation:flow 1.1s linear infinite}'
      '.plan{stroke-dasharray:3 6}'
      '@keyframes flow{to{stroke-dashoffset:-24}}@keyframes rise{from{opacity:0;transform:translateY(10px)}}'
      '@media (prefers-reduced-motion:reduce){*{animation:none!important}}'
      '</style>')
    a('<defs>')
    for mid, col in (('req', t['primary']), ('ops', t['cyan']), ('mgmt', t['pink']), ('dim', t['edge'])):
        a(f'<marker id="m-{mid}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="{col}"/></marker>')
    a(f'<linearGradient id="brand" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#f472f5"/><stop offset=".55" stop-color="#6d4bff"/><stop offset="1" stop-color="#22d3ee"/></linearGradient>')
    a(f'<pattern id="dots" width="22" height="22" patternUnits="userSpaceOnUse"><circle cx="1.5" cy="1.5" r="1.1" fill="{t["dot"]}"/></pattern>')
    a('</defs>')
    a(f'<rect x=".5" y=".5" width="{W-1}" height="{H-1}" rx="18" fill="{t["bg1"]}" stroke="{t["stroke"]}"/>')
    a(f'<rect x="1" y="1" width="{W-2}" height="{H-2}" rx="18" fill="url(#dots)" opacity=".6"/>')

    def box(x, y, w, h, title, lines, delay, dashed=False, stroke=None, fill=None, tcls='bt', scls='bs', lh=17):
        st = stroke or t['stroke']
        da = ' stroke-dasharray="5 5"' if dashed else ''
        a(f'<g class="box" style="animation-delay:{delay:.2f}s"><rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="{fill or t["panel"]}" stroke="{st}" stroke-width="1.4"{da}/>'
          f'<text x="{x+14}" y="{y+24}" class="{tcls}">{title}</text>')
        for i, ln in enumerate(lines):
            a(f'<text x="{x+14}" y="{y+44+i*lh}" class="{scls}">{ln}</text>')
        a('</g>')

    def line(d, kind, moving=True, plan=False):
        col = {'req': t['primary'], 'ops': t['cyan'], 'mgmt': t['pink'], 'dim': t['edge']}[kind]
        cls = 'mv' if moving else ('plan' if plan else '')
        a(f'<path d="{d}" fill="none" stroke="{col}" stroke-width="1.8" class="{cls}" marker-end="url(#m-{kind})"/>')

    # Section 1: request path
    a(f'<text x="40" y="44" class="hd">REQUEST PATH</text>')
    box(40, 90, 170, 120, 'Clients', ['HTTP/1.1 · HTTP/2', 'h2c · TLS (ALPN)', 'gRPC · WebSocket', 'SSE'], .05)
    a(f'<g class="box" style="animation-delay:.1s"><rect x="250" y="64" width="720" height="176" rx="16" fill="{t["panel2"]}" stroke="url(#brand)" stroke-width="2"/>'
      f'<text x="270" y="90" class="bt">gatewayd</text><text x="352" y="90" class="lb">Rust · Pingora 0.9.1 · one configuration generation per request</text></g>')
    stages = [('Listener', ['HTTP or HTTPS', 'h2 via ALPN, h2c']),
              ('Route match', ['host · method', 'path · headers', 'query']),
              ('Policies', ['JWT RS256 (JWKS)', 'local rate limit']),
              ('Lua plugins', ['before_upstream', 'bounded executor']),
              ('Upstream', ['weighted RR', 'TLS verified', 'stale-conn retry'])]
    sx, sw, gap = 266, 128, 10
    for i, (title, lines) in enumerate(stages):
        x = sx + i * (sw + gap)
        box(x, 104, sw, 94, title, lines, .2 + i * .08, tcls='st', scls='ss', lh=14)
        if i < len(stages) - 1:
            line(f'M{x+sw+1},150 L{x+sw+gap-1},150', 'req')
    a(f'<text x="270" y="222" class="lb">gateway errors: 400 · 401 · 404 · 413 · 429 · 431 · 500 · 502 · 503 · 504, each with an error code</text>')
    box(1010, 90, 150, 120, 'Backends', ['HTTP1 or HTTP2', 'optional TLS', 'weighted endpoints'], .6)
    line('M211,150 L249,150', 'req')
    line('M971,150 L1009,150', 'req')
    # E3 note
    a(f'<g class="box" style="animation-delay:.7s"><rect x="1000" y="222" width="170" height="30" rx="15" fill="none" stroke="{t["amber"]}" stroke-dasharray="4 4"/>'
      f'<text x="1085" y="241" text-anchor="middle" class="lb" style="fill:{t["amber"]}">E3 health checks: PR #19</text></g>')

    # Section 2: operations
    a(f'<text x="40" y="292" class="hd">OPERATE ONE NODE</text>')
    ops = [(250, 'Admin socket', ['/health/live · /health/ready', '/v1/status · POST /v1/reload']),
           (500, 'Metrics', ['Prometheus text on', 'telemetry.metrics_address']),
           (750, 'Access log', ['JSON lines on stderr', 'schema 1, bounded queue'])]
    for i, (x, title, lines) in enumerate(ops):
        box(x, 310, 220, 86, title, lines, .8 + i * .08)
        line(f'M{x+110},241 L{x+110},308', 'ops')
    box(1010, 310, 150, 86, 'Reload', ['SIGHUP · admin', 'atomic, drains', 'old generations'], 1.0, lh=15)

    # Section 3: management
    a(f'<text x="40" y="446" class="hd">MANAGE</text>')
    box(40, 466, 190, 120, 'Web console', ['React · example mode', 'local console (U2)', 'apply + live traffic (U3)'], 1.1, stroke=t['pink'])
    box(270, 466, 230, 120, 'zaaf-console', ['FastAPI on 127.0.0.1', 'gatewayd check · explain', 'apply · rollback · audit', 'via the admin socket'], 1.18, stroke=t['pink'], lh=16)
    box(540, 466, 300, 120, 'gateway-control (C1, on main)', ['FastAPI · PostgreSQL 17 · OIDC + RBAC', 'drafts · validate with gatewayd check', 'publish revisions · audit log', 'transactional outbox'], 1.26, stroke=t['pink'], lh=16)
    box(880, 466, 280, 120, 'Distribution (C2, in progress)', ['mTLS gRPC stream to nodes', 'gatewayd serve --managed', 'ACK / NACK per revision'], 1.34, dashed=True, stroke=t['dim'])
    line('M231,526 L268,526', 'mgmt')
    line('M385,465 C385,430 360,420 360,398', 'mgmt')  # zaaf-console -> admin socket
    line('M470,465 C490,430 560,432 560,398', 'mgmt')  # zaaf-console reads /metrics for live traffic (U3c)
    line('M841,526 L878,526', 'dim', moving=False, plan=True)
    line('M990,465 L990,262 Q990,244 974,241', 'dim', moving=False, plan=True)

    # legend
    a(f'<g class="box" style="animation-delay:1.4s">'
      f'<line x1="40" y1="628" x2="70" y2="628" stroke="{t["primary"]}" stroke-width="1.8" class="mv"/><text x="78" y="632" class="ft">request path</text>'
      f'<line x1="190" y1="628" x2="220" y2="628" stroke="{t["cyan"]}" stroke-width="1.8" class="mv"/><text x="228" y="632" class="ft">node operations</text>'
      f'<line x1="360" y1="628" x2="390" y2="628" stroke="{t["pink"]}" stroke-width="1.8" class="mv"/><text x="398" y="632" class="ft">management (on main)</text>'
      f'<line x1="560" y1="628" x2="590" y2="628" stroke="{t["edge"]}" stroke-width="1.8" stroke-dasharray="3 6"/><text x="598" y="632" class="ft">planned or in progress, not on main</text>'
      '</g>')
    a('</svg>')
    return '\n'.join(s) + '\n'


for name, t in THEMES.items():
    (OUT / f'banner-{name}.svg').write_text(banner(t))
    (OUT / f'architecture-{name}.svg').write_text(arch(t))
print('ok')
