"""Output formats: a Maps-style text panel, GeoJSON, and a self-contained HTML map.

The HTML map works offline and in notebooks: ``to_html`` returns a standalone page and
``show_map`` returns an object that renders inline in Jupyter-style frontends.
"""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .models import METERS_PER_MILE, Route, RouteResult


def fmt_duration(seconds: float) -> str:
    mins = round(seconds / 60)
    if mins < 60:
        return f"{mins} min"
    h, m = divmod(mins, 60)
    return f"{h} hr {m} min" if m else f"{h} hr"


def fmt_distance(meters: float) -> str:
    mi = meters / METERS_PER_MILE
    if mi < 0.1:
        return f"{round(meters * 3.28084 / 10) * 10:.0f} ft"
    return f"{mi:.1f} mi"


def _route_header(r: Route) -> list[str]:
    lines = [f"{fmt_duration(r.duration_s)} ({r.distance_mi:.1f} miles)"]
    if r.summary:
        lines.append(f"via {r.summary}")
    if r.traffic_note:
        lines.append(r.traffic_note)
    for w in r.warnings:
        lines.append(f"! {w}")
    return lines


def to_text(result: RouteResult, show_steps: bool = True) -> str:
    req = result.request
    when = req.departure.strftime("%a %b %d %Y, %I:%M %p %Z") if req.departure else "now"
    out = [
        f"From: {req.origin}",
        f"To:   {req.destination}",
        f"Depart: {when}   [provider: {result.provider}]",
        "",
    ]
    out += _route_header(result.best)
    if result.comparison_note:
        out.append(result.comparison_note)
    if show_steps:
        out.append("")
        out.append("Directions:")
        for i, s in enumerate(result.best.steps, 1):
            out.append(f"  {i:>2}. {s.instruction}")
            for n in s.notes:
                out.append(f"      ({n})")
            out.append(f"      {fmt_duration(s.duration_s)} ({fmt_distance(s.distance_m)})")
    if result.alternates:
        out.append("")
        out.append("Alternate routes:")
        for i, r in enumerate(result.alternates, 1):
            hdr = _route_header(r)
            out.append(f"  {i}. " + hdr[0])
            out += [f"     {h}" for h in hdr[1:]]
    return "\n".join(out)


def to_geojson(result: RouteResult) -> dict:
    feats = []
    for i, r in enumerate(result.routes):
        feats.append(
            {
                "type": "Feature",
                "properties": {
                    "rank": i,
                    "role": "best" if i == 0 else "alternate",
                    "summary": r.summary,
                    "duration_s": r.duration_s,
                    "static_duration_s": r.static_duration_s,
                    "distance_m": r.distance_m,
                    "labels": r.labels,
                },
                "geometry": {"type": "LineString", "coordinates": [[lon, lat] for lat, lon in r.geometry]},
            }
        )
    return {"type": "FeatureCollection", "features": feats}


# ---------- self-contained HTML map ----------
#
# The page carries everything it needs: inline CSS, an inline SVG renderer with
# pan/zoom, and the route data as escaped JSON. It requests nothing over the
# network (no tiles, fonts, scripts or styles), and a Content-Security-Policy
# meta tag enforces that in the browser. Untrusted text (addresses, road names,
# instructions) only ever reaches the DOM through ``textContent``.

# Where the road geometry came from, shown in the map's attribution line.
_ATTRIBUTION = {
    "google": "Route data © Google",
    "osrm": "Road data © OpenStreetMap contributors (ODbL) via OSRM",
    "opennav": "Road data © OpenStreetMap contributors (ODbL)",
}

_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "img-src data:; base-uri 'none'; form-action 'none'")


def _ascii_html(text: str) -> str:
    """HTML-escape *text* and turn non-ASCII into character references.

    Keeping the document pure ASCII means it survives any file encoding
    (``Path.write_text`` uses the locale codepage on Windows).
    """
    return html.escape(text, quote=True).encode("ascii", "xmlcharrefreplace").decode("ascii")


def _script_json(obj: Any) -> str:
    """JSON that is safe inside a ``<script>`` element: it cannot close the tag or open a comment."""
    s = json.dumps(obj, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    return s.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _coords(points: list[tuple[float, float]]) -> list[list[float]]:
    # 1e-6 degrees is ~0.1 m and matches polyline6, the finest precision any provider returns.
    return [[round(lon, 6), round(lat, 6)] for lat, lon in points]


def _bbox(points: list[tuple[float, float]]) -> list[float] | None:
    if not points:
        return None
    lats = [p[0] for p in points]
    lons = [p[1] for p in points]
    return [round(min(lons), 6), round(min(lats), 6), round(max(lons), 6), round(max(lats), 6)]


def _route_payload(r: Route, rank: int) -> dict[str, Any]:
    delay = r.traffic_delay_s
    return {
        "rank": rank,
        "summary": r.summary or ("Recommended route" if rank == 0 else f"Alternate {rank}"),
        "duration": fmt_duration(r.duration_s),
        "distance": f"{r.distance_mi:.1f} mi",
        "delay": fmt_duration(delay) if delay and delay >= 60 else None,
        "note": r.traffic_note,
        "labels": list(r.labels),
        "warnings": list(r.warnings),
        "coords": _coords(r.geometry),
        "steps": [
            {
                "text": s.instruction,
                "notes": list(s.notes),
                "meta": f"{fmt_duration(s.duration_s)} · {fmt_distance(s.distance_m)}",
                "bbox": _bbox(s.geometry),
            }
            for s in r.steps
        ],
    }


def map_payload(result: RouteResult, attribution: str | None = None) -> dict[str, Any]:
    """The data the HTML map draws, with display strings already formatted."""
    req = result.request
    when = req.departure.strftime("%a %b %d %Y, %I:%M %p %Z").strip() if req.departure else "Now"
    return {
        "origin": result.origin_resolved or req.origin,
        "destination": result.destination_resolved or req.destination,
        "depart": when,
        "provider": result.provider,
        "comparison": result.comparison_note,
        "attribution": attribution or _ATTRIBUTION.get(result.provider, f"Route data: {result.provider}"),
        "routes": [_route_payload(r, i) for i, r in enumerate(result.routes)],
    }


def to_html(result: RouteResult, *, title: str | None = None, attribution: str | None = None) -> str:
    """A standalone, offline HTML page with an interactive map of *result*.

    Open it straight from disk; it makes no network requests. ``attribution``
    overrides the data-source credit derived from ``result.provider``.
    """
    payload = map_payload(result, attribution)
    if title is None:
        title = f"{payload['origin']} to {payload['destination']} · OpenNav"
    # Never expand template markers inside user-provided titles or route data.
    before, after = _HTML.replace("__CSP__", _CSP).split("__DATA__")
    return before.replace("__TITLE__", _ascii_html(title)) + _script_json(payload) + after


class RouteMap:
    """Rich notebook display of a route map (Jupyter, VS Code, Colab, ...).

    The page is embedded in an ``<iframe srcdoc>`` so its script and styles stay
    isolated from the notebook and from other maps in the same notebook.
    Needs no IPython import; any frontend that calls ``_repr_html_`` works.
    """

    def __init__(self, result: RouteResult, *, height: int = 560, title: str | None = None,
                 attribution: str | None = None):
        if height < 240:
            raise ValueError("height must be at least 240 pixels")
        self.height = int(height)
        self.html = to_html(result, title=title, attribution=attribution)

    def _repr_html_(self) -> str:
        return (f'<iframe sandbox="allow-scripts" srcdoc="{html.escape(self.html, quote=True)}" '
                f'style="width:100%;height:{self.height}px;border:1px solid rgba(127,127,127,.35);'
                f'border-radius:8px" title="OpenNav route map" loading="lazy"></iframe>')

    def save(self, path: str | Path) -> Path:
        """Write the standalone page to *path* and return it."""
        p = Path(path)
        p.write_text(self.html, encoding="ascii")
        return p


def show_map(result: RouteResult, *, height: int = 560, title: str | None = None,
             attribution: str | None = None) -> RouteMap:
    """Return a :class:`RouteMap`; as the last expression in a notebook cell it renders inline."""
    return RouteMap(result, height=height, title=title, attribution=attribution)


_HTML = r"""<!DOCTYPE html>
<html lang="en"><head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="__CSP__">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="generator" content="OpenNav">
<title>__TITLE__</title>
<style>
:root{--bg:#f6f7f9;--panel:#fff;--ink:#14171c;--muted:#5d6672;--line:#e3e6eb;--grid:#e6e9ee;--land:#eef1f4;
 --best:#2f5bea;--alt:#97a3b6;--altsel:#7c8aa0;--halo:#fff;--start:#13865a;--end:#d33a2c;--warn:#a15c00;--warnbg:#fff4e0;
 --chip:#eef2fd;--chipink:#2346b8;--shadow:0 1px 2px rgba(16,24,40,.06),0 4px 16px rgba(16,24,40,.08)}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--panel:#171b21;--ink:#e8ebf0;--muted:#98a2b0;--line:#272d36;
 --grid:#20262e;--land:#13171c;--best:#6e8fff;--alt:#4d5868;--altsel:#6b7889;--halo:#0f1216;--start:#33c48a;--end:#ff6b5e;
 --warn:#ffb54d;--warnbg:#2b2114;--chip:#1d2540;--chipink:#aebfff;--shadow:0 1px 2px rgba(0,0,0,.4),0 4px 16px rgba(0,0,0,.35)}}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--ink);
 font:14px/1.45 system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",Arial,sans-serif}
#app{display:flex;height:100%;min-height:240px}
#side{width:360px;flex:none;overflow:auto;background:var(--panel);border-right:1px solid var(--line)}
#map{position:relative;flex:1;min-width:0;overflow:hidden;background:var(--land);touch-action:none;cursor:grab;outline:none}
#map.drag{cursor:grabbing}
#map:focus-visible{box-shadow:inset 0 0 0 2px var(--best)}
svg{display:block;width:100%;height:100%}
.trip{padding:16px 16px 12px;border-bottom:1px solid var(--line)}
.ends{display:grid;grid-template-columns:14px 1fr;gap:6px 10px;align-items:center}
.dot{width:12px;height:12px;border-radius:50%;border:3px solid var(--start);background:var(--panel)}
.dot.b{border-color:var(--end)}
.place{font-weight:600;overflow-wrap:anywhere}
.depart{margin-top:10px;color:var(--muted);font-size:13px}
.cmp{margin-top:6px;color:var(--muted);font-size:13px}
h2{margin:0;padding:12px 16px 6px;font-size:11px;letter-spacing:.08em;text-transform:uppercase;color:var(--muted);font-weight:600}
.routes{padding:0 10px 8px}
.card{display:block;width:100%;text-align:left;font:inherit;color:inherit;background:none;border:1px solid var(--line);
 border-radius:10px;padding:10px 12px;margin:0 0 8px;cursor:pointer;position:relative}
.card:hover{border-color:var(--altsel)}
.card[aria-pressed=true]{border-color:var(--best);box-shadow:inset 3px 0 0 var(--best)}
.card .row{display:flex;align-items:baseline;gap:8px}
.card .dur{font-size:20px;font-weight:650;letter-spacing:-.01em}
.card[aria-pressed=true] .dur{color:var(--best)}
.card .dist{color:var(--muted)}
.card .via{margin-top:2px;overflow-wrap:anywhere}
.card .sub{margin-top:4px;font-size:12.5px;color:var(--muted)}
.chip{display:inline-block;font-size:11px;font-weight:600;padding:1px 7px;border-radius:99px;background:var(--chip);color:var(--chipink);margin-left:auto}
.warn{margin-top:6px;font-size:12.5px;color:var(--warn);background:var(--warnbg);border-radius:6px;padding:4px 8px}
ol.steps{list-style:none;margin:0;padding:0 0 16px;counter-reset:s}
.steps li{counter-increment:s;display:grid;grid-template-columns:26px 1fr;gap:2px 8px;padding:8px 16px;border-top:1px solid var(--line)}
.steps li::before{content:counter(s);grid-row:span 3;width:22px;height:22px;border-radius:50%;background:var(--chip);
 color:var(--chipink);font-size:11px;font-weight:650;display:flex;align-items:center;justify-content:center;margin-top:1px}
.steps li.zoom{cursor:pointer}
.steps li.zoom:hover{background:var(--bg)}
.steps .t{overflow-wrap:anywhere}
.steps .n{font-size:12.5px;color:var(--warn)}
.steps .m{font-size:12.5px;color:var(--muted)}
.empty{padding:12px 16px;color:var(--muted)}
.ctl{position:absolute;top:12px;right:12px;display:flex;flex-direction:column;background:var(--panel);border-radius:10px;
 box-shadow:var(--shadow);overflow:hidden}
.ctl button{width:36px;height:36px;border:0;background:none;color:var(--ink);font:600 18px/1 system-ui,sans-serif;cursor:pointer}
.ctl button+button{border-top:1px solid var(--line)}
.ctl button:hover{background:var(--bg)}
.ctl button:focus-visible{outline:2px solid var(--best);outline-offset:-2px}
.scale{position:absolute;left:12px;bottom:28px;font-size:11px;color:var(--muted);pointer-events:none}
.scale i{display:block;height:6px;border:2px solid var(--muted);border-top:0;margin-top:2px}
.attr{position:absolute;right:0;bottom:0;max-width:100%;font-size:11px;color:var(--muted);background:var(--panel);opacity:.92;
 padding:2px 8px;border-top-left-radius:6px;overflow-wrap:anywhere}
.coord{position:absolute;left:12px;top:12px;font:11px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--muted);
 background:var(--panel);opacity:.9;border-radius:6px;padding:2px 6px;pointer-events:none}
.nogeo{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;color:var(--muted)}
.halo{stroke:var(--halo);fill:none;pointer-events:none;stroke-linecap:round;stroke-linejoin:round}
.line{fill:none;stroke-linecap:round;stroke-linejoin:round;cursor:pointer}
.gl{stroke:var(--grid);stroke-width:1;fill:none}
@media (max-width:720px){#app{flex-direction:column-reverse}#side{width:auto;flex:1 1 45%;border-right:0;border-top:1px solid var(--line)}
 #map{flex:1 1 55%;min-height:200px}}
</style></head>
<body><div id="app">
<aside id="side" aria-label="Route details"></aside>
<div id="map" tabindex="0" role="application" aria-label="Route map. Drag or use arrow keys to pan, plus and minus to zoom, 0 to fit.">
<svg id="svg" aria-hidden="true"><g id="grid"></g><g id="lines"></g><g id="pins"></g></svg>
<div class="ctl"><button type="button" id="zin" title="Zoom in" aria-label="Zoom in">+</button><button type="button" id="zout" title="Zoom out" aria-label="Zoom out">&minus;</button><button type="button" id="fit" title="Fit route" aria-label="Fit route">&#x2922;</button></div>
<div class="coord" id="coord" hidden></div>
<div class="scale" id="scale"><span></span><i></i></div>
<div class="attr" id="attr"></div>
</div></div>
<script type="application/json" id="route-data">__DATA__</script>
<script>
(function(){
"use strict";
var D=JSON.parse(document.getElementById("route-data").textContent);
var NS="http://www.w3.org/2000/svg";
var mapEl=document.getElementById("map"),svg=document.getElementById("svg");
var gGrid=document.getElementById("grid"),gLines=document.getElementById("lines"),gPins=document.getElementById("pins");
var side=document.getElementById("side");
function el(tag,cls,text){var e=document.createElement(tag);if(cls)e.className=cls;if(text!=null)e.textContent=String(text);return e;}
function sv(tag,attrs){var e=document.createElementNS(NS,tag);for(var k in attrs)e.setAttribute(k,attrs[k]);return e;}

/* Web Mercator in unit space: x,y in [0,1]. */
function mx(lon){return (lon+180)/360;}
function my(lat){lat=Math.max(-85.05,Math.min(85.05,lat));var s=Math.sin(lat*Math.PI/180);return 0.5-Math.log((1+s)/(1-s))/(4*Math.PI);}
function ilon(x){return x*360-180;}
function ilat(y){return 360/Math.PI*Math.atan(Math.exp((0.5-y)*2*Math.PI))-90;}

var routes=D.routes.map(function(r){var xs=new Float64Array(r.coords.length),ys=new Float64Array(r.coords.length);
  r.coords.forEach(function(c,i){xs[i]=mx(c[0]);ys[i]=my(c[1]);});return {r:r,xs:xs,ys:ys};});
var sel=0,W=0,H=0,cx=0.5,cy=0.5,k=256,MINK=64,MAXK=256*Math.pow(2,21),raf=0;

function boundsOf(list){var b=[Infinity,Infinity,-Infinity,-Infinity];
  list.forEach(function(p){for(var i=0;i<p.xs.length;i++){var x=p.xs[i],y=p.ys[i];
    if(x<b[0])b[0]=x;if(y<b[1])b[1]=y;if(x>b[2])b[2]=x;if(y>b[3])b[3]=y;}});return b[0]<=b[2]?b:null;}
function fitBox(b,pad){if(!b||!W||!H)return;pad=pad==null?48:pad;
  var w=Math.max(b[2]-b[0],1e-9),h=Math.max(b[3]-b[1],1e-9);
  k=Math.max(MINK,Math.min(MAXK,Math.min((W-2*pad)/w,(H-2*pad)/h),256*Math.pow(2,17)));
  cx=(b[0]+b[2])/2;cy=(b[1]+b[3])/2;draw();}
function fitAll(){fitBox(boundsOf(routes));}
function sx(x){return (x-cx)*k+W/2;}
function sy(y){return (y-cy)*k+H/2;}

function pathD(p){var s=[],lx=NaN,ly=NaN;
  for(var i=0;i<p.xs.length;i++){var x=Math.round(sx(p.xs[i])*10)/10,y=Math.round(sy(p.ys[i])*10)/10;
    if(x===lx&&y===ly&&i!==p.xs.length-1)continue;s.push((s.length?"L":"M")+x+" "+y);lx=x;ly=y;}
  return s.join("");}

function niceStep(raw){var e=Math.pow(10,Math.floor(Math.log10(raw))),f=raw/e;return (f<1.5?1:f<3.5?2:f<7.5?5:10)*e;}
function drawGrid(){gGrid.textContent="";
  var lon0=ilon(cx-W/2/k),lon1=ilon(cx+W/2/k),lat1=ilat(cy-H/2/k),lat0=ilat(cy+H/2/k);
  var st=niceStep((lon1-lon0)/6),d="";
  for(var lo=Math.ceil(lon0/st)*st;lo<=lon1;lo+=st){var x=Math.round(sx(mx(lo)))+.5;d+="M"+x+" 0V"+H;}
  for(var la=Math.ceil(lat0/st)*st;la<=lat1;la+=st){var y=Math.round(sy(my(la)))+.5;d+="M0 "+y+"H"+W;}
  gGrid.appendChild(sv("path",{"class":"gl",d:d}));}

function drawScale(){var lat=ilat(cy),mpp=40075016.686*Math.cos(lat*Math.PI/180)/k;
  var ft=mpp*3.28084*110,useMi=ft>=2640,v,label,px;
  if(useMi){v=niceStep(ft/5280);px=v*1609.344/mpp;label=v+" mi";}else{v=niceStep(ft);px=v/3.28084/mpp;label=v+" ft";}
  var s=document.getElementById("scale");s.firstChild.textContent=label;s.lastChild.style.width=Math.round(px)+"px";}

function pin(p,fill,letter){var g=sv("g",{transform:"translate("+p[0]+" "+p[1]+")"});
  g.appendChild(sv("circle",{r:9,fill:"var(--halo)",stroke:fill,"stroke-width":3.5}));
  var t=sv("text",{"text-anchor":"middle",dy:"3.6",fill:fill,"font-size":"10","font-weight":"700","font-family":"system-ui,sans-serif"});
  t.textContent=letter;g.appendChild(t);return g;}

function draw(){raf=0;if(!W)return;drawGrid();drawScale();gLines.textContent="";gPins.textContent="";
  var order=routes.map(function(_,i){return i;}).filter(function(i){return i!==sel;});order.push(sel);
  order.forEach(function(i){var p=routes[i];if(p.xs.length<1)return;var on=i===sel,d=pathD(p);
    var g=sv("g",{});g.appendChild(sv("path",{"class":"halo",d:d,"stroke-width":on?10:8}));
    var ln=sv("path",{"class":"line","data-i":i,d:d,stroke:on?"var(--best)":"var(--alt)","stroke-width":on?6:4.5});
    var tt=sv("title",{});tt.textContent=p.r.duration+" \u00b7 "+p.r.distance+" \u00b7 "+p.r.summary;ln.appendChild(tt);
    g.appendChild(ln);gLines.appendChild(g);});
  var p=routes[sel];if(p&&p.xs.length){var n=p.xs.length-1;
    gPins.appendChild(pin([sx(p.xs[0]),sy(p.ys[0])],"var(--start)","A"));
    gPins.appendChild(pin([sx(p.xs[n]),sy(p.ys[n])],"var(--end)","B"));}}
function redraw(){if(!raf)raf=requestAnimationFrame(draw);}

function zoomAt(f,px,py){var nk=Math.max(MINK,Math.min(MAXK,k*f));if(px==null){px=W/2;py=H/2;}
  var wx=cx+(px-W/2)/k,wy=cy+(py-H/2)/k;k=nk;cx=wx-(px-W/2)/k;cy=wy-(py-H/2)/k;redraw();}
function pan(dx,dy){cx-=dx/k;cy-=dy/k;redraw();}

function resize(){var r=mapEl.getBoundingClientRect(),first=!W;W=Math.round(r.width);H=Math.round(r.height);
  svg.setAttribute("viewBox","0 0 "+W+" "+H);if(first)fitAll();else redraw();}

/* ---- sidebar ---- */
function buildTrip(){var t=el("div","trip"),e=el("div","ends");
  e.appendChild(el("span","dot"));e.appendChild(el("span","place",D.origin));
  e.appendChild(el("span","dot b"));e.appendChild(el("span","place",D.destination));t.appendChild(e);
  t.appendChild(el("div","depart","Depart: "+D.depart+" \u00b7 "+D.provider));
  if(D.comparison)t.appendChild(el("div","cmp",D.comparison));side.appendChild(t);}
var cards=[],stepsBox=null;
function buildRoutes(){side.appendChild(el("h2",null,D.routes.length>1?"Routes":"Route"));var box=el("div","routes");
  D.routes.forEach(function(r,i){var b=el("button","card");b.type="button";
    var row=el("div","row");row.appendChild(el("span","dur",r.duration));row.appendChild(el("span","dist",r.distance));
    row.appendChild(el("span","chip",i===0?"Best":"Alt "+i));b.appendChild(row);
    b.appendChild(el("div","via","via "+r.summary));
    var sub=[];if(r.delay)sub.push("+"+r.delay+" traffic");if(r.note)sub.push(r.note);
    if(sub.length)b.appendChild(el("div","sub",sub.join(" \u00b7 ")));
    r.warnings.forEach(function(w){b.appendChild(el("div","warn",w));});
    b.addEventListener("click",function(){select(i);});cards.push(b);box.appendChild(b);});
  if(!D.routes.length)box.appendChild(el("div","empty","No routes."));side.appendChild(box);
  side.appendChild(el("h2",null,"Directions"));stepsBox=el("div");side.appendChild(stepsBox);}
function buildSteps(){stepsBox.textContent="";var r=D.routes[sel];
  if(!r||!r.steps.length){stepsBox.appendChild(el("div","empty","No turn-by-turn steps for this route."));return;}
  var ol=el("ol","steps");r.steps.forEach(function(s){var li=el("li",s.bbox?"zoom":null);
    li.appendChild(el("span","t",s.text));s.notes.forEach(function(n){li.appendChild(el("span","n",n));});
    li.appendChild(el("span","m",s.meta));
    if(s.bbox){li.title="Zoom to this step";li.addEventListener("click",function(){
      fitBox([mx(s.bbox[0]),my(s.bbox[3]),mx(s.bbox[2]),my(s.bbox[1])],80);});}
    ol.appendChild(li);});stepsBox.appendChild(ol);}
function select(i){sel=i;cards.forEach(function(c,j){c.setAttribute("aria-pressed",String(j===i));});buildSteps();redraw();}

/* ---- interaction ---- */
var ptrs={},lastDist=0,down=null;
mapEl.addEventListener("pointerdown",function(e){if(e.target.closest&&e.target.closest(".ctl"))return;
  var hit=e.target.getAttribute&&e.target.getAttribute("data-i");
  down={x:e.clientX,y:e.clientY,i:hit==null?-1:+hit};
  ptrs[e.pointerId]=[e.clientX,e.clientY];mapEl.setPointerCapture(e.pointerId);mapEl.classList.add("drag");lastDist=0;});
mapEl.addEventListener("pointermove",function(e){var r=mapEl.getBoundingClientRect(),px=e.clientX-r.left,py=e.clientY-r.top;
  var c=document.getElementById("coord");c.hidden=false;
  c.textContent=ilat(cy+(py-H/2)/k).toFixed(5)+", "+ilon(cx+(px-W/2)/k).toFixed(5);
  var prev=ptrs[e.pointerId];if(!prev)return;var ids=Object.keys(ptrs);
  if(ids.length===1){pan(e.clientX-prev[0],e.clientY-prev[1]);}
  else if(ids.length===2){ptrs[e.pointerId]=[e.clientX,e.clientY];var a=ptrs[ids[0]],b=ptrs[ids[1]];
    var dist=Math.hypot(a[0]-b[0],a[1]-b[1]);if(lastDist)zoomAt(dist/lastDist,(a[0]+b[0])/2-r.left,(a[1]+b[1])/2-r.top);lastDist=dist;}
  ptrs[e.pointerId]=[e.clientX,e.clientY];});
function up(e){if(e.type==="pointerup"&&down&&down.i>=0&&Math.hypot(e.clientX-down.x,e.clientY-down.y)<5)select(down.i);
  down=null;delete ptrs[e.pointerId];lastDist=0;if(!Object.keys(ptrs).length)mapEl.classList.remove("drag");}
mapEl.addEventListener("pointerup",up);mapEl.addEventListener("pointercancel",up);
mapEl.addEventListener("pointerleave",function(){document.getElementById("coord").hidden=true;});
mapEl.addEventListener("wheel",function(e){e.preventDefault();var r=mapEl.getBoundingClientRect();
  var dy=e.deltaMode===1?e.deltaY*16:e.deltaY;zoomAt(Math.pow(2,-dy/300),e.clientX-r.left,e.clientY-r.top);},{passive:false});
mapEl.addEventListener("dblclick",function(e){var r=mapEl.getBoundingClientRect();zoomAt(e.shiftKey?0.5:2,e.clientX-r.left,e.clientY-r.top);});
mapEl.addEventListener("keydown",function(e){var s=80,h={ArrowLeft:[s,0],ArrowRight:[-s,0],ArrowUp:[0,s],ArrowDown:[0,-s]}[e.key];
  if(h){pan(h[0],h[1]);}else if(e.key==="+"||e.key==="="){zoomAt(2);}else if(e.key==="-"||e.key==="_"){zoomAt(0.5);}
  else if(e.key==="0"){fitAll();}else return;e.preventDefault();});
document.getElementById("zin").addEventListener("click",function(){zoomAt(2);});
document.getElementById("zout").addEventListener("click",function(){zoomAt(0.5);});
document.getElementById("fit").addEventListener("click",fitAll);

document.getElementById("attr").textContent=D.attribution+" \u00b7 Drawn offline by OpenNav";
buildTrip();buildRoutes();
if(!boundsOf(routes)){var m=el("div","nogeo","No route geometry to draw.");mapEl.appendChild(m);}
select(0);
if(window.ResizeObserver)new ResizeObserver(resize).observe(mapEl);else window.addEventListener("resize",resize);
resize();
})();
</script></body></html>
"""
