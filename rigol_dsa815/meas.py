"""
Meas / Meas Setup measurements of the Rigol DSA800 "Advanced Measurement Kit", computed on the PC
from the trace read over SCPI, so they work on an analyzer without the AMK option.

Every function takes the trace as x (Hz, or seconds in zero span) and level (dBm) arrays and returns
a dict:
    rows     [(label, text), ...]   what the results table shows
    regions  [(x0, x1), ...]        shaded bands on the plot (channels)
    lines    [x, ...]               dashed vertical lines (OBW / EBW edges, T-Power gate)
    points   [(x, dBm), ...]        diamonds (harmonics, tones, IM3 products)
    warn     str or ""              shown under the table
plus the numeric results under their own keys, so tests and CSV export can use them.

Channel powers integrate the trace: each point holds the power seen through the RBW filter, so the
power density is P / ENBW and the band power is the sum of P * df / ENBW (df = point spacing).
A point whose df-wide slot straddles a band edge counts only for the part inside the band.
Use the RMS detector (and trace averaging) for power measurements; Peak overestimates noise-like
signals.
"""
import math

import numpy as np

ENBW_FACTOR = math.sqrt(math.pi / (4 * math.log(2)))    # 1.0645, Gaussian RBW filter


def lin(dbm):
    return 10.0 ** (np.asarray(dbm, dtype=np.float64) / 10.0)


def to_dbm(mw):
    return 10.0 * math.log10(max(mw, 1e-30))


def fmt_hz(f):
    a = abs(f)
    if a >= 1e9:
        return "%.6f GHz" % (f / 1e9)
    if a >= 1e6:
        return "%.6f MHz" % (f / 1e6)
    if a >= 1e3:
        return "%.3f kHz" % (f / 1e3)
    return "%.1f Hz" % f


def fmt_hz_short(f):
    a = abs(f)
    if a >= 1e9:
        return "%.4f GHz" % (f / 1e9)
    if a >= 1e6:
        return "%.3f MHz" % (f / 1e6)
    return "%.3f kHz" % (f / 1e3)


def fmt_s(t):
    a = abs(t)
    if a >= 1:
        return "%.4g s" % t
    if a >= 1e-3:
        return "%.4g ms" % (t * 1e3)
    return "%.4g us" % (t * 1e6)


def _empty(warn):
    return dict(rows=[], regions=[], lines=[], points=[], warn=warn)


def band_power(f, dbm, f_lo, f_hi, rbw, enbw=ENBW_FACTOR):
    """(power mW, coverage 0..1) of the band [f_lo, f_hi]; coverage < 1 if it leaves the trace."""
    f = np.asarray(f, dtype=np.float64)
    if len(f) < 2 or f_hi <= f_lo:
        return None, 0.0
    df = (f[-1] - f[0]) / (len(f) - 1)
    overlap = np.minimum(f + df / 2, f_hi) - np.maximum(f - df / 2, f_lo)
    w = np.clip(overlap, 0.0, df) / df
    if not np.any(w > 0):
        return None, 0.0
    p = float(np.sum(w * lin(dbm)) * df / (rbw * enbw))
    covered = min(f_hi, f[-1] + df / 2) - max(f_lo, f[0] - df / 2)
    return p, max(0.0, covered) / (f_hi - f_lo)


def _check_sampling(f, rbw):
    df = (f[-1] - f[0]) / (len(f) - 1)
    if df > rbw * 1.01:
        return "Point spacing %s > RBW: power is underestimated (reduce span or raise points/RBW)" % fmt_hz(df)
    return ""


# ------------------------------------------------------------------ channel power
def chan_power(f, dbm, rbw, fc, integ_bw):
    p, cov = band_power(f, dbm, fc - integ_bw / 2, fc + integ_bw / 2, rbw)
    if p is None:
        return _empty("Channel outside the span")
    pw = to_dbm(p)
    psd = pw - 10 * math.log10(integ_bw)
    warn = _check_sampling(f, rbw) or ("" if cov > 0.999 else "Channel partly outside the span")
    return dict(power_dbm=pw, psd_dbm_hz=psd,
                rows=[("Channel Power", "%.2f dBm" % pw), ("Power Spectral Density", "%.2f dBm/Hz" % psd),
                      ("Integ BW", fmt_hz(integ_bw)), ("Center", fmt_hz(fc))],
                regions=[(fc - integ_bw / 2, fc + integ_bw / 2)], lines=[], points=[], warn=warn)


# ------------------------------------------------------------------ adjacent channel power
def acp(f, dbm, rbw, fc, main_bw, adj_bw, spacing):
    pm, cov = band_power(f, dbm, fc - main_bw / 2, fc + main_bw / 2, rbw)
    if pm is None:
        return _empty("Main channel outside the span")
    out = dict(main_dbm=to_dbm(pm), rows=[("Main CH Power", "%.2f dBm" % to_dbm(pm))],
               regions=[(fc - main_bw / 2, fc + main_bw / 2)], lines=[], points=[], warn="")
    missing = []
    for name, sgn in (("lower", -1), ("upper", 1)):
        c = fc + sgn * spacing
        pa, cova = band_power(f, dbm, c - adj_bw / 2, c + adj_bw / 2, rbw)
        if pa is None or cova < 0.999:
            out[name + "_dbm"] = out[name + "_dbc"] = None
            out["rows"].append(("%s Adj" % name.title(), "outside span"))
            missing.append(name)
            continue
        out[name + "_dbm"] = to_dbm(pa)
        out[name + "_dbc"] = to_dbm(pa) - to_dbm(pm)
        out["rows"].append(("%s Adj" % name.title(), "%.2f dBm   %.2f dBc" % (to_dbm(pa), out[name + "_dbc"])))
        out["regions"].append((c - adj_bw / 2, c + adj_bw / 2))
    out["warn"] = _check_sampling(f, rbw) or ("Widen the span to see both adjacent channels" if missing else "")
    return out


# ------------------------------------------------------------------ occupied bandwidth
def _cross(x, cum, target):
    i = int(np.searchsorted(cum, target))
    i = min(max(i, 1), len(x) - 1)
    c0, c1 = cum[i - 1], cum[i]
    t = 0.0 if c1 == c0 else (target - c0) / (c1 - c0)
    return float(x[i - 1] + t * (x[i] - x[i - 1]))


def obw(f, dbm, rbw, pct):
    f = np.asarray(f, dtype=np.float64)
    p = lin(dbm)
    cum = np.cumsum(p)
    tot = cum[-1]
    lo = _cross(f, cum, tot * (1 - pct / 100.0) / 2)
    hi = _cross(f, cum, tot * (1 + pct / 100.0) / 2)
    total_dbm = to_dbm(float(tot) * ((f[-1] - f[0]) / (len(f) - 1)) / (rbw * ENBW_FACTOR))
    centre = (f[0] + f[-1]) / 2
    err = (lo + hi) / 2 - centre
    # the noise floor across the span counts as occupied power: if it holds more than a fifth of
    # the power left outside (100 - pct) %, the OBW is widened by the noise
    noise_frac = float(np.percentile(p, 10)) * len(p) / float(tot)     # needs >= 10 % of the span free
    warn = _check_sampling(f, rbw)
    if not warn and noise_frac > 0.2 * (1 - pct / 100.0):
        warn = "Noise floor = %.2g %% of the power: OBW widened (lower RBW/Atten, narrower span)" % (100 * noise_frac)
    return dict(obw=hi - lo, f_lo=lo, f_hi=hi, freq_error=err, total_dbm=total_dbm, noise_frac=noise_frac,
                rows=[("Occupied Bandwidth", fmt_hz(hi - lo)), ("Transmit Freq Error", fmt_hz(err)),
                      ("Power Ratio", "%.1f %%" % pct), ("Total Power", "%.2f dBm" % total_dbm)],
                regions=[], lines=[lo, hi], points=[], warn=warn)


# ------------------------------------------------------------------ emission bandwidth
def ebw(f, dbm, xdb):
    f = np.asarray(f, dtype=np.float64)
    d = np.asarray(dbm, dtype=np.float64)
    ip = int(np.argmax(d))
    thr = d[ip] - abs(xdb)

    def walk(step):
        i = ip
        while 0 < i < len(d) - 1 and d[i + step] >= thr:
            i += step
        j = i + step
        if j < 0 or j >= len(d):
            return float(f[i]), False
        t = (d[i] - thr) / (d[i] - d[j]) if d[i] != d[j] else 0.0
        return float(f[i] + t * (f[j] - f[i])), True

    lo, ok1 = walk(-1)
    hi, ok2 = walk(1)
    return dict(ebw=hi - lo, f_lo=lo, f_hi=hi, peak_f=float(f[ip]), peak_dbm=float(d[ip]),
                rows=[("Emission Bandwidth", fmt_hz(hi - lo)), ("X dB", "-%.1f dB" % abs(xdb)),
                      ("Peak", "%.2f dBm @ %s" % (d[ip], fmt_hz(f[ip])))],
                regions=[], lines=[lo, hi], points=[(float(f[ip]), float(d[ip]))],
                warn="" if ok1 and ok2 else "Edge of the span reached: widen the span")


# ------------------------------------------------------------------ carrier to noise
def cn(f, dbm, rbw, fc, carrier_bw, offset, noise_bw):
    pc, covc = band_power(f, dbm, fc - carrier_bw / 2, fc + carrier_bw / 2, rbw)
    fn = fc + offset
    pn, covn = band_power(f, dbm, fn - noise_bw / 2, fn + noise_bw / 2, rbw)
    if pc is None or pn is None or covn < 0.999:
        return _empty("Noise band outside the span: widen the span (Meas Setup -> Apply Span)")
    c, n = to_dbm(pc), to_dbm(pn)
    n_norm = n + 10 * math.log10(carrier_bw / noise_bw)      # noise in the carrier bandwidth
    return dict(carrier_dbm=c, noise_dbm=n, cn_db=c - n_norm,
                rows=[("Carrier Power", "%.2f dBm" % c), ("Noise Power", "%.2f dBm" % n),
                      ("C/N Ratio", "%.2f dB" % (c - n_norm)),
                      ("Noise in Carrier BW", "%.2f dBm" % n_norm)],
                regions=[(fc - carrier_bw / 2, fc + carrier_bw / 2), (fn - noise_bw / 2, fn + noise_bw / 2)],
                lines=[], points=[], warn=_check_sampling(f, rbw))


# ------------------------------------------------------------------ harmonic distortion
def harmonics(f, dbm, rbw, f0, n_max=10):
    f = np.asarray(f, dtype=np.float64)
    d = np.asarray(dbm, dtype=np.float64)
    df = (f[-1] - f[0]) / (len(f) - 1)
    win = max(2.5 * df, 2 * rbw, abs(f0) * 2e-4)
    rows, pts, levels = [], [], {}
    for k in range(1, n_max + 1):
        fk = k * f0
        sel = (f >= fk - win) & (f <= fk + win)
        if fk > f[-1] + df / 2 or not np.any(sel):
            break
        i = int(np.flatnonzero(sel)[np.argmax(d[sel])])
        levels[k] = (float(f[i]), float(d[i]))
    if 1 not in levels:
        return _empty("Fundamental outside the span")
    p1 = levels[1][1]
    floor = float(np.median(d))                 # noise floor estimate: most points are noise
    harm_mw = 0.0
    in_noise = []
    for k, (fk, pk) in levels.items():
        dbc = pk - p1
        noisy = k >= 2 and pk < floor + 10        # closer than 10 dB: reading > 0.4 dB high
        if noisy:
            in_noise.append(k)
        txt = "%.2f dBm" % pk if k == 1 else "%s%.2f dBm %.2f dBc" % ("<" if noisy else "", pk, dbc)
        rows.append(("H%d %s" % (k, fmt_hz_short(fk)), txt))
        pts.append((fk, pk))
        if k >= 2:
            harm_mw += 10 ** (dbc / 10)
    thd_pct = 100 * math.sqrt(harm_mw) if harm_mw > 0 else 0.0
    thd_db = 10 * math.log10(harm_mw) if harm_mw > 0 else float("-inf")
    rows.insert(0, ("THD", "%s%.3f %%   (%.2f dB)" % ("< " if in_noise else "", thd_pct, thd_db)))
    warn = ""
    if p1 < -50:
        warn = "Fundamental below -50 dBm: result not valid"
    elif in_noise:
        hs = "H%d" % in_noise[0] if len(in_noise) == 1 else "H%d..H%d" % (in_noise[0], in_noise[-1])
        warn = "%s near the noise (< floor + 10 dB, shown as <): lower RBW or Atten" % hs
    elif len(levels) < n_max:
        warn = "Only %d harmonics inside the span / frequency range" % len(levels)
    return dict(levels=levels, in_noise=in_noise, floor_dbm=floor, thd_pct=thd_pct, thd_db=thd_db, rows=rows,
                regions=[], lines=[], points=pts, warn=warn)


# ------------------------------------------------------------------ third-order intercept
def toi(f, dbm, rbw):
    f = np.asarray(f, dtype=np.float64)
    d = np.asarray(dbm, dtype=np.float64)
    df = (f[-1] - f[0]) / (len(f) - 1)
    guard = max(3 * df, 3 * rbw)
    i1 = int(np.argmax(d))
    rest = np.where(np.abs(f - f[i1]) > guard, d, -np.inf)
    i2 = int(np.argmax(rest))
    if not np.isfinite(rest[i2]):
        return _empty("Two tones needed in the span")
    if f[i2] < f[i1]:
        i1, i2 = i2, i1
    fl, fu, pl, pu = float(f[i1]), float(f[i2]), float(d[i1]), float(d[i2])
    sp = fu - fl
    win = max(2.5 * df, 1.5 * rbw)

    def level_at(x):
        sel = (f >= x - win) & (f <= x + win)
        if x < f[0] - df or x > f[-1] + df or not np.any(sel):
            return None, None
        j = int(np.flatnonzero(sel)[np.argmax(d[sel])])
        return float(f[j]), float(d[j])

    fil, pil = level_at(fl - sp)
    fiu, piu = level_at(fu + sp)
    if pil is None or piu is None:
        return _empty("IM3 products outside the span: widen the span to > 3 x tone spacing")
    toi_l = (2 * pl + pu - pil) / 2
    toi_u = (2 * pu + pl - piu) / 2
    warn = ""
    if abs(pl - pu) > 3:
        warn = "Tones differ by %.1f dB: use equal-level tones" % abs(pl - pu)
    return dict(toi_lower=toi_l, toi_upper=toi_u, toi=min(toi_l, toi_u),
                rows=[("Lower Tone", "%.2f dBm @ %s" % (pl, fmt_hz(fl))),
                      ("Upper Tone", "%.2f dBm @ %s" % (pu, fmt_hz(fu))),
                      ("Lower IM3", "%.2f dBm @ %s" % (pil, fmt_hz(fil))),
                      ("Upper IM3", "%.2f dBm @ %s" % (piu, fmt_hz(fiu))),
                      ("TOI Lower", "%.2f dBm" % toi_l), ("TOI Upper", "%.2f dBm" % toi_u),
                      ("TOI (min)", "%.2f dBm" % min(toi_l, toi_u))],
                regions=[], lines=[], points=[(fl, pl), (fu, pu), (fil, pil), (fiu, piu)], warn=warn)


# ------------------------------------------------------------------ time-domain power (zero span)
def tpower(t, dbm, t_start, t_stop, kind="RMS"):
    t = np.asarray(t, dtype=np.float64)
    d = np.asarray(dbm, dtype=np.float64)
    if t_stop is None or t_stop <= t_start:
        t_stop = float(t[-1])
    sel = (t >= t_start) & (t <= t_stop)
    if not np.any(sel):
        return _empty("Empty time gate: check Start / Stop Line")
    peak = float(np.max(d[sel]))
    avg = float(np.mean(d[sel]))                                  # average of the dB values
    rms = to_dbm(float(np.mean(lin(d[sel]))))                     # mean power
    val = {"Peak": peak, "Average": avg, "RMS": rms}[kind]
    return dict(peak_dbm=peak, avg_dbm=avg, rms_dbm=rms, value=val,
                rows=[("T-Power (%s)" % kind, "%.2f dBm" % val), ("Peak", "%.2f dBm" % peak),
                      ("Average (log)", "%.2f dBm" % avg), ("RMS", "%.2f dBm" % rms),
                      ("Gate", "%s .. %s" % (fmt_s(t_start), fmt_s(t_stop)))],
                regions=[(t_start, t_stop)], lines=[t_start, t_stop], points=[], warn="")
