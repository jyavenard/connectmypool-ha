#!/usr/bin/env python3
"""
ConnectMyPool -> JSON bridge (for Home Assistant via a REST sensor).

Runs on a machine with Apache (or any web server), on a cron/systemd timer.
Scrapes ORP and pH from the ConnectMyPool *installer* dashboard and writes a
JSON file into the web root. Home Assistant then polls that file with a `rest`
sensor -- HA never touches the pool site directly, so polls are instant and the
fragile scrape happens on a schedule you control.

Why scraping (not the API):
  * The control API (/api/poolaction, /api/poolstatus, /api/poolconfig) returns
    equipment state only (temperature, heaters, channels, valves, lighting). No
    chemistry endpoint exists (orp/ph/chemistry/setpoints all 404). Confirmed by
    probing. /api/poolstatus is also rate-limited to one call per 30s.
  * The dashboard is ASP.NET WebForms and the pool must be selected via a signed
    redirect token, so a plain GET has nothing -- which is why HA's native rest
    sensor cannot scrape the site itself.

Flow (validated live):
  login (HTTPS + User-Agent) -> GET PoolShop.aspx, whose grid has one row per
  pool with two buttons we use:
    * btnDash    -> 302 to Dashboard.aspx?Data=<signed-token>; following that
                    redirect yields the populated dashboard, which carries the
                    pump state, the warning grid and the ORP chart image.
    * btnControl -> selects the pool for the monitoring pages. Chemistry.aspx
                    then prints pH, the ORP set point and the chlorine set point
                    as text; without this click it answers "Please select a pool
                    first" with every value span empty.
  Values:
    * pH, ORP set point, chlorine set point -> exact, from Chemistry.aspx
    * ORP status ("OK") -> exact; the site never publishes ORP in mV as text
    * ORP in mV -> pixel analysis of the ORP chart image (~+/-3): its distance
                   below the orange set point line, counted in gridlines

Run it on your OWN network. NB: every postback must target the exact form-action
URL (query string included) or ASP.NET rejects it with "viewstate MAC failed".
"""

import io
import json
import os
import re
import sys
import time
import argparse
import statistics
import tempfile

import requests

try:
    from PIL import Image
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False

try:
    import pytesseract          # optional: reads the chart's top y-axis label
    HAVE_TESS = True
except ImportError:
    HAVE_TESS = False


DEFAULT_CONFIG = {
    "base_url": "https://www.connectmypool.com.au",
    "username": "",
    "password": "",
    "pool_name": "JYA Pool",          # picks the right row on the PoolShop list
    "user_agent": "Mozilla/5.0",

    # pH and ORP status are read verbatim from fixed dashboard spans
    # (phMeasureLBL / orpMeasureLBL), so no extraction regexes are configurable.
    # --- ORP chart calibration ----------------------------------------------
    # The chart is anchored on the set point from Chemistry.aspx and scaled by
    # its gridlines; these only matter when that is not enough.
    "tesseract_cmd": None,            # path to tesseract; None => auto-detect
    "orp_units_per_gridline": 10,     # used when the step (10/20) is ambiguous
    "orp_setpoint": 690,              # used when Chemistry.aspx is unreadable

    # --- output --------------------------------------------------------------
    # Write the JSON into your Apache doc root so HA can fetch it over HTTP.
    "json_out": "/var/www/html/pool.json",
    "debug_dir": "/tmp/cmp_debug",
    "retries": 3,                      # retry whole login+scrape on MAC failure
}


def load_config(path):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if path and os.path.exists(path):
        for k, v in json.load(open(path)).items():
            cfg[k] = v
    cfg["username"] = os.environ.get("CMP_USER", cfg["username"])
    cfg["password"] = os.environ.get("CMP_PASS", cfg["password"])
    return cfg


# --------------------------------------------------------------------------- #
# Site interaction
# --------------------------------------------------------------------------- #
def hidden_fields(html):
    """Grab ALL hidden <input> fields (__VIEWSTATE, __EVENTVALIDATION,
    __VIEWSTATEGENERATOR, __VIEWSTATEENCRYPTED, __EVENTTARGET, ...). Sending the
    full set is what a real browser posts back."""
    f = {}
    for m in re.finditer(r'<input[^>]*type="hidden"[^>]*>', html):
        tag = m.group(0)
        n = re.search(r'name="([^"]*)"', tag)
        v = re.search(r'value="([^"]*)"', tag)
        if n:
            f[n.group(1)] = v.group(1) if v else ""
    return f


def login(session, cfg):
    B = cfg["base_url"]
    r = session.get(B + "/Front/Login.aspx", timeout=30)
    r.raise_for_status()
    f = hidden_fields(r.text)
    f.update({
        "ucLogin1$txtUserName": cfg["username"],
        "ucLogin1$txtPassword": cfg["password"],
        "ucLogin1$chkRememberMe": "on",
        "ucLogin1$btnLogin": "Login",
    })
    session.post(B + "/Front/Login.aspx", data=f, timeout=30).raise_for_status()
    if ".ASPXAUTH" not in session.cookies:
        raise RuntimeError("Login failed: no .ASPXAUTH cookie. Check credentials.")


def _pool_row_button(html, pool_name, button):
    """Name of the PoolShop grid button `button` on our pool's row. The rows are
    ctl00$cpPageContent$gvPoolSystem$ctl<NN>$<button>, so pick the one nearest
    the pool name in the markup."""
    idx = html.find(pool_name)
    if idx < 0:
        raise RuntimeError("pool %r not found in the PoolShop list" % pool_name)
    best = None
    pat = r'name="(ctl00\$cpPageContent\$gvPoolSystem\$ctl\d+\$%s)"' % button
    for m in re.finditer(pat, html):
        if best is None or abs(m.start() - idx) < abs(best.start() - idx):
            best = m
    if best is None:
        raise RuntimeError("no %s button found for %r" % (button, pool_name))
    return best.group(1)


def fetch_poolshop(session, cfg):
    """The pool list. Its markup carries the per-pool grid buttons and the
    viewstate that posting them requires; one fetch serves every button, so
    grab it once per run."""
    return session.get(cfg["base_url"] + "/Account/PoolShop.aspx", timeout=30).text


def _click_pool_button(session, cfg, poolshop_html, button):
    """Post one of our pool's PoolShop grid buttons (an <input type="image">, so
    it posts .x/.y) and return the resulting page. The same poolshop_html may
    drive several clicks -- the viewstate stays valid after an intervening
    postback, so it does not have to be re-fetched between them."""
    name = _pool_row_button(poolshop_html, cfg["pool_name"], button)
    f = hidden_fields(poolshop_html)
    f[name + ".x"] = "5"
    f[name + ".y"] = "5"
    return session.post(cfg["base_url"] + "/Account/PoolShop.aspx", data=f,
                        timeout=30, allow_redirects=True).text


def fetch_dashboard(session, cfg, poolshop_html):
    """Click the Dashboard (btnDash) button for our pool. That posts to
    PoolShop.aspx and 302-redirects to Dashboard.aspx?Data=<signed-token>, which
    is what actually selects the pool AND renders the populated dashboard
    (pH/ORP status + charts). requests follows the redirect, so the returned HTML
    is already the populated page -- no further postback needed."""
    return _click_pool_button(session, cfg, poolshop_html, "btnDash")


# Exact, digital chemistry read-out. lblORPMeasure is a status word ("OK"), not
# a number -- the ORP mV figure is not published as text anywhere on the site.
CHEM_LABELS = {
    "ph": "lblPHMeasure",
    "ph_last": "lblPHLast",
    "orp_status": "lblORPMeasure",
    "orp_last": "lblORPLast",
    "orp_setpoint": "lblORPSetPoint",
    "chlorine_setpoint": "lblChlorineSetPoint",
    "system_status": "lblDCConnected",
    "message": "lblMessage",
}


def fetch_chemistry(session, cfg, poolshop_html):
    """Read Chemistry.aspx, which prints the set points and pH as text.

    The page needs the pool selected through the grid's "View / Monitor Pool"
    button (btnControl); the Dashboard's signed token does not select it, and
    without btnControl the page answers "Please select a pool first" with every
    value span left empty."""
    _click_pool_button(session, cfg, poolshop_html, "btnControl")
    html = session.get(cfg["base_url"] + "/Account/Chemistry.aspx", timeout=30).text
    out = {k: parse_span(html, i) for k, i in CHEM_LABELS.items()}
    if out["orp_setpoint"] is None and out["ph"] is None:
        raise RuntimeError("Chemistry.aspx returned no values (%s)"
                           % (out["message"] or "pool not selected?"))
    return out, html


# --------------------------------------------------------------------------- #
# Value parsing
# --------------------------------------------------------------------------- #
def parse_ph(html, cfg):
    # pH is a fixed span in the populated dashboard (read verbatim, like ORP).
    v = parse_label(html, "phMeasureLBL")
    try:
        return float(v) if v else None
    except ValueError:
        return None


def parse_orp_status(html, cfg):
    # Report whatever the ORP status span actually shows ("OK" or an alarm
    # word/value) -- don't collapse everything non-OK to a single label. Empty
    # (pump off / no reading) -> None.
    return parse_label(html, "orpMeasureLBL") or None


def parse_span(html, span_id):
    m = re.search(r'id="%s">([^<]*)<' % re.escape(span_id), html)
    return (m.group(1).strip() or None) if m else None


def parse_label(html, label_id):
    return parse_span(html, "cpPageContent_ucDashboard_" + label_id)


def to_number(text, cast):
    try:
        return cast(text)
    except (TypeError, ValueError):
        return None


def parse_warnings(html, limit=10):
    """Extract the dashboard's Warning/Fault grid (gvWarning) as a list of
    {date, description}, most recent first. Empty when 'No warnings found'."""
    m = re.search(r'<table[^>]*id="cpPageContent_ucDashboard_gvWarning".*?</table>',
                  html, re.S)
    if not m:
        return []
    out = []
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", m.group(0), re.S):
        cells = [re.sub(r"<[^>]+>", "", c).replace("&nbsp;", "").strip()
                 for c in re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)]
        cells = [c for c in cells if c]
        # data rows start with a date like "Aug 7 2026 03:05"; header uses <th>
        if len(cells) >= 2 and re.match(r"[A-Z][a-z]{2}\s+\d", cells[0]):
            out.append({"date": cells[0], "description": cells[1]})
            if len(out) >= limit:
                break
    return out


def find_orp_chart_url(html, base_url):
    # The numeric ORP lives only in the ORP chart image (id ...ORPChart). Its
    # index in the filename varies per render, so key off the element id.
    m = re.search(r'id="cpPageContent_ucDashboard_ORPChart"[^>]*src="([^"]+)"', html)
    if not m:
        return None
    u = m.group(1).replace("&amp;", "&")
    return u if u.startswith("http") else base_url.rstrip("/") + "/" + u.lstrip("/")


# --------------------------------------------------------------------------- #
# Chart pixel analysis
# --------------------------------------------------------------------------- #
# Colour strength of a pixel, independent of the white/grey background behind
# it (both have r == b), so anti-aliased pale pixels count proportionally.
def _orange_weight(r, g, b):
    return max(0, r - b) / 187.0


def _blue_weight(r, g, b):
    return max(0, b - r) / 175.0


def _gridlines(px, W, H):
    """Fit the horizontal gridlines as row = y0 + s*k (k = 0 is the top line).
    Returns (y0, s, k_last), or None if fewer than 4 lines are found.

    Lines are numbered by their gap to the previous one, so a line hidden under
    the set point line just skips an index. The longest evenly spaced chain is
    kept, which discards the image border."""
    x_lo, x_hi = int(W * 0.15), int(W * 0.9)
    need = (x_hi - x_lo) * 0.4
    groups = []
    for y in range(H):
        grey = 0
        for x in range(x_lo, x_hi):
            r, g, b = px[x, y]
            if 190 < r < 235 and abs(r - g) < 12 and abs(g - b) < 12:
                grey += 1
        if grey >= need:
            if groups and y - groups[-1][-1] == 1:
                groups[-1].append(y)
            else:
                groups.append([y])
    ys = [sum(g) / len(g) for g in groups]
    if len(ys) < 4:
        return None
    s0 = statistics.median(b - a for a, b in zip(ys, ys[1:]))

    chains, cur = [], [(ys[0], 0)]
    for a, b in zip(ys, ys[1:]):
        if b - a > 3.5 * s0:
            chains.append(cur)
            cur = [(b, 0)]
        else:
            cur.append((b, cur[-1][1] + max(1, round((b - a) / s0))))
    chains.append(cur)
    best = max(chains, key=len)
    if len(best) < 4:
        return None

    n = len(best)
    mk = sum(k for _, k in best) / n
    my = sum(y for y, _ in best) / n
    s = (sum((k - mk) * (y - my) for y, k in best)
         / sum((k - mk) ** 2 for _, k in best))
    return my - s * mk, s, best[-1][1]


def _line_rows(px, W, y_lo, y_hi, weight, max_span=None):
    """{x: (centroid row, mass)} of a coloured line, per column. Columns taller
    than max_span (the vertical strokes of a step) are skipped."""
    cols = {}
    for x in range(int(W * 0.13), W):
        cells = []
        for y in range(y_lo, y_hi + 1):
            w = weight(*px[x, y])
            if w >= 0.15:
                cells.append((y, w))
        if not cells:
            continue
        if max_span is not None and cells[-1][0] - cells[0][0] > max_span:
            continue
        mass = sum(w for _, w in cells)
        cols[x] = (sum(y * w for y, w in cells) / mass, mass)
    return cols


def _units_per_gridline(setpoint, f_sp, k_last, top_label, cfg):
    """ORP units between gridlines (10 or 20), as (units, how it was decided).

    Gridlines sit on multiples of the step and the axis does not go below 0, so
    usually only one step fits the set point's position. The OCR'd top label
    breaks a tie; failing that, orp_units_per_gridline is used."""
    fits = []
    for c in (10, 20):
        top = setpoint + f_sp * c
        if abs(top / c - round(top / c)) <= 0.2 and top - k_last * c >= -c:
            fits.append(c)
    if len(fits) == 1:
        return fits[0], "geometry"
    if top_label is not None:
        match = [c for c in (fits or (10, 20))
                 if abs(top_label - (setpoint + f_sp * c)) <= c / 2.0]
        if len(match) == 1:
            return match[0], "top_label"
    return int(cfg["orp_units_per_gridline"]), "config"


def _ocr_top_label(im, y_top, cfg):
    """Value of the topmost y-axis label, or None. Labels below the top one
    overlap each other, so this is the only one read."""
    if not HAVE_TESS:
        return None
    cmd = cfg.get("tesseract_cmd") or _which_tesseract()
    if not cmd:
        return None
    pytesseract.pytesseract.tesseract_cmd = cmd
    W, _ = im.size
    crop = im.crop((0, max(0, int(y_top) - 6), int(W * 0.085), int(y_top) + 5))
    crop = crop.resize((crop.width * 6, crop.height * 6), Image.LANCZOS)
    try:
        t = pytesseract.image_to_string(
            crop, config="--psm 7 -c tessedit_char_whitelist=0123456789").strip()
    except Exception:                                         # noqa: BLE001
        return None
    if not t.isdigit() or len(t) not in (2, 3):
        return None
    v = int(t) * (10 if len(t) == 2 else 1)   # OCR often drops the trailing 0
    return v if 100 <= v <= 1200 else None


def _which_tesseract():
    import shutil
    return (shutil.which("tesseract")
            or next((p for p in ("/opt/homebrew/bin/tesseract",
                                 "/usr/local/bin/tesseract",
                                 "/usr/bin/tesseract") if os.path.exists(p)), None))


def orp_from_pixels(png_bytes, cfg):
    """Latest ORP off the chart, as (value, meta).

    Positions are measured in gridlines (fractional), anchored on the set point
    from Chemistry.aspx: ORP = set point - (gridlines below it) * step. Without
    that set point the OCR'd top label anchors gridline 0, then the configured
    orp_setpoint anchors the orange line."""
    if not HAVE_PIL:
        return None, {"error": "Pillow not installed"}
    im = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    W, H = im.size
    px = im.load()

    grid = _gridlines(px, W, H)
    if grid is None:
        return None, {"error": "could not detect gridlines"}
    y0, s, k_last = grid
    # The x-axis replaces the lowest gridline, one step below the last grey one.
    y_lo, y_hi = int(y0) - 1, min(H - 1, int(y0 + s * (k_last + 1)) + 1)

    def index(row):
        return (row - y0) / s

    blue = {x: v for x, v in _line_rows(px, W, y_lo, y_hi, _blue_weight).items()
            if v[1] >= 0.5}
    if not blue:
        return None, {"error": "no blue line pixels found"}
    f_orp = index(statistics.median(blue[x][0] for x in sorted(blue)[-3:]))

    # The set point line is a step function; the current value is at the right.
    orange = _line_rows(px, W, y_lo, y_hi, _orange_weight, max_span=max(4, s))
    f_sp = (index(statistics.median(orange[x][0] for x in sorted(orange)[-12:]))
            if orange else None)

    top_label = _ocr_top_label(im, y0, cfg)
    meta = {"px_per_gridline": round(s, 3)}
    if top_label is not None:
        meta["top_label"] = top_label

    anchor = None
    if f_sp is not None:
        if cfg.get("_orp_setpoint") is not None:
            anchor = ("setpoint_gridlines", cfg["_orp_setpoint"])
        elif top_label is None and cfg.get("orp_setpoint") is not None:
            anchor = ("config_setpoint", cfg["orp_setpoint"])

    if anchor is not None:
        source, sp = anchor
        step, how = _units_per_gridline(sp, f_sp, k_last, top_label, cfg)
        top = sp + f_sp * step
    elif top_label is not None:
        source, top = "top_label", top_label
        step, how = int(cfg["orp_units_per_gridline"]), "config"
        if f_sp is not None:
            meta["setpoint"] = int(round((top - f_sp * step) / 5.0) * 5)
    else:
        return None, dict(meta, error="no calibration anchor (no set point "
                                      "line, set point or readable top label)")

    meta.update(source=source, units_per_gridline=step, step_source=how,
                top=round(top, 1))
    return int(round(top - f_orp * step)), meta


# --------------------------------------------------------------------------- #
# Orchestration
# --------------------------------------------------------------------------- #
def scrape_once(cfg, debug=False):
    s = requests.Session()
    s.headers.update({"User-Agent": cfg["user_agent"]})
    login(s, cfg)
    poolshop = fetch_poolshop(s, cfg)
    populated = fetch_dashboard(s, cfg, poolshop)   # btnDash redirect -> populated page
    if debug:
        os.makedirs(cfg["debug_dir"], exist_ok=True)
        open(os.path.join(cfg["debug_dir"], "dashboard.html"), "w").write(populated)

    # The ORP chart is the only source of the numeric mV, so grab it while the
    # dashboard's pool selection is current.
    png = None
    url = find_orp_chart_url(populated, cfg["base_url"])
    if url:
        png = s.get(url, timeout=30).content
        if debug:
            os.makedirs(cfg["debug_dir"], exist_ok=True)
            open(os.path.join(cfg["debug_dir"], "orp_chart.png"), "wb").write(png)

    # Exact set points and pH, as text.
    chem, chem_error = {}, None
    try:
        chem, chem_html = fetch_chemistry(s, cfg, poolshop)
        if debug:
            open(os.path.join(cfg["debug_dir"], "chemistry.html"), "w").write(chem_html)
    except Exception as e:                           # noqa: BLE001
        chem_error = str(e)

    setpoint = to_number(chem.get("orp_setpoint"), int)
    cfg["_orp_setpoint"] = setpoint

    orp = None
    if png is not None:
        orp, orp_meta = orp_from_pixels(png, cfg)
    else:
        orp_meta = {"error": "no ORP chart on page (pump off / not selected?)"}
    if setpoint is None:
        setpoint = orp_meta.get("setpoint", cfg.get("orp_setpoint"))

    ph = to_number(chem.get("ph"), float)
    if ph is None:
        ph = parse_ph(populated, cfg)

    # No chart AND no pH => the graph is empty (pump off / controller offline).
    # Report it explicitly so HA can hold the last value rather than reading null.
    has_data = (orp is not None) or (ph is not None)
    warnings = parse_warnings(populated)
    return {
        "ph": ph,
        "orp": orp,
        "orp_status": chem.get("orp_status") or parse_orp_status(populated, cfg),
        "orp_setpoint": setpoint,
        "chlorine_setpoint": to_number(chem.get("chlorine_setpoint"), int),
        "system_status": chem.get("system_status"),
        "pump_speed": parse_label(populated, "fpStatusLBL"),
        "pump_state": parse_label(populated, "fpStateLBL"),
        "last_orp": parse_label(populated, "lastORPLBL"),
        "last_ph": parse_label(populated, "lastPHLBL"),
        "warnings": warnings,
        "last_warning": warnings[0]["description"] if warnings else None,
        "orp_meta": orp_meta,
        "chem_error": chem_error,
        "has_data": has_data,
        "ts": int(time.time()),
    }


def write_json_atomic(path, obj):
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)   # don't blow up if the web root isn't there yet
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".pool.", suffix=".json")
    with os.fdopen(fd, "w") as fh:
        json.dump(obj, fh, indent=2)
    os.replace(tmp, path)          # atomic; Apache never serves a half-written file
    os.chmod(path, 0o644)


def run(cfg, debug=False):
    last_err = None
    for attempt in range(1, int(cfg["retries"]) + 1):
        try:
            readings = scrape_once(cfg, debug=debug)
            readings["ok"] = True
            write_json_atomic(cfg["json_out"], readings)
            return readings
        except Exception as e:                       # noqa: BLE001
            last_err = str(e)
            print("attempt %d/%d failed: %s" % (attempt, cfg["retries"], e),
                  file=sys.stderr)
            time.sleep(2)
    # keep last good file in place, but record the failure alongside it. Guard
    # the error write too -- if json_out's dir is unwritable, don't traceback.
    err = {"ok": False, "error": last_err, "ts": int(time.time())}
    try:
        write_json_atomic(cfg["json_out"] + ".err", err)
    except OSError as e:
        print("could not write error file: %s" % e, file=sys.stderr)
    return err


def main():
    ap = argparse.ArgumentParser(description="ConnectMyPool -> JSON for Home Assistant")
    ap.add_argument("-c", "--config", default=os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "config.json"))
    ap.add_argument("--debug", action="store_true",
                    help="save raw dashboard/delta/chart artifacts to debug_dir")
    args = ap.parse_args()
    cfg = load_config(args.config)
    if not cfg["username"] or not cfg["password"]:
        print("ERROR: set username/password in config.json or CMP_USER/CMP_PASS",
              file=sys.stderr)
        sys.exit(2)
    print(json.dumps(run(cfg, debug=args.debug), indent=2))


if __name__ == "__main__":
    main()
