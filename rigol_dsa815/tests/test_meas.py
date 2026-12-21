"""Meas functions against known answers: synthetic traces, then real traces from the simulator.

usage: python tests/test_meas.py        (from the rigol_dsa815 folder, or any folder)
"""
import math
import os
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import meas  # noqa: E402
from dsa_device import SimInstrument, parse_block_values  # noqa: E402

ok_all = []


def check(name, cond, detail=""):
    ok_all.append(bool(cond))
    print("%s  %s  %s" % ("PASS" if cond else "FAIL", name, detail))


def near(a, b, tol):
    return a is not None and abs(a - b) <= tol


# ---------------------------------------------------------------- synthetic traces
# a flat 4 MHz wide channel, -60 dBm/Hz... seen through a 30 kHz RBW: trace level = density + 10log(RBW*ENBW)
f = np.linspace(990e6, 1010e6, 2001)            # 10 kHz spacing
rbw = 30e3
dens = np.where(np.abs(f - 1000e6) <= 2e6, -100.0, -160.0)     # dBm/Hz
trace = dens + 10 * math.log10(rbw * meas.ENBW_FACTOR)
expect = -100 + 10 * math.log10(4e6)                            # -33.98 dBm
r = meas.chan_power(f, trace, rbw, 1000e6, 4e6)
check("CHP flat 4 MHz channel", near(r["power_dbm"], expect, 0.05), "%.3f dBm (expect %.3f)" % (r["power_dbm"], expect))
check("CHP density", near(r["psd_dbm_hz"], -100, 0.05), "%.3f dBm/Hz" % r["psd_dbm_hz"])
r = meas.chan_power(f, trace, rbw, 1000e6, 2e6)
check("CHP half channel", near(r["power_dbm"], expect - 3.01, 0.05), "%.3f dBm" % r["power_dbm"])
r = meas.chan_power(f, trace, 1e6, 1000e6, 4e6)
check("CHP no warning when the point spacing < RBW", r["warn"] == "", r["warn"])
r = meas.chan_power(f[::300], trace[::300], rbw, 1000e6, 4e6)
check("CHP sparse trace warning", "underestimated" in r["warn"], r["warn"])

r = meas.obw(f, trace, rbw, 99.0)
check("OBW 99 % of a 4 MHz flat channel", near(r["obw"], 3.96e6, 15e3), "%.4f MHz" % (r["obw"] / 1e6))
check("OBW centred", near(r["freq_error"], 0, 15e3), "%.1f kHz" % (r["freq_error"] / 1e3))

# ACP: main 4 MHz at -100 dBm/Hz, adjacent 4 MHz channels 5 MHz away at -130 dBm/Hz -> -30 dBc
off = np.abs(f - 1000e6)
dens2 = np.where(off <= 2e6, -100.0, np.where((off >= 3e6) & (off <= 7e6), -130.0, -170.0))
tr2 = dens2 + 10 * math.log10(rbw * meas.ENBW_FACTOR)
r = meas.acp(f, tr2, rbw, 1000e6, 4e6, 4e6, 5e6)
check("ACP lower -30 dBc", near(r["lower_dbc"], -30, 0.05), "%.3f dBc" % r["lower_dbc"])
check("ACP upper -30 dBc", near(r["upper_dbc"], -30, 0.05), "%.3f dBc" % r["upper_dbc"])
r = meas.acp(f, tr2, rbw, 1000e6, 4e6, 4e6, 9e6)
check("ACP adjacent outside the span is reported", r["upper_dbc"] is None and "Widen" in r["warn"], r["warn"])

# C/N: carrier 4 MHz at -100 dBm/Hz, noise -160 dBm/Hz -> C/N = 60 dB (same bandwidths)
r = meas.cn(f, trace, rbw, 1000e6, 4e6, 6e6, 2e6)
check("C/N 60 dB", near(r["cn_db"], 60, 0.1), "%.2f dB" % r["cn_db"])

# EBW of a Gaussian RBW response: -x dB full width = RBW*sqrt(x/3.0103)
g = -20 + 10 * np.log10(np.exp(-4 * math.log(2) * ((f - 1000e6) / 300e3) ** 2) + 1e-12)
r = meas.ebw(f, g, 10)
check("EBW -10 dB of a 300 kHz Gaussian", near(r["ebw"], 300e3 * math.sqrt(10 / 3.0103), 3e3),
      "%.1f kHz (expect %.1f)" % (r["ebw"] / 1e3, 300e3 * math.sqrt(10 / 3.0103) / 1e3))
r = meas.ebw(f, g, 3.0103)
check("EBW -3 dB = RBW", near(r["ebw"], 300e3, 3e3), "%.1f kHz" % (r["ebw"] / 1e3))

# harmonics: lines on a -100 dBm floor
fh = np.linspace(0, 1e9, 10001)
dh = np.full_like(fh, -100.0)
lv = {1: -10, 2: -40, 3: -50, 4: -60}
for k, p in lv.items():
    dh[np.argmin(np.abs(fh - k * 100e6))] = p
r = meas.harmonics(fh, dh, 100e3, 100e6, 4)
thd = 100 * math.sqrt(10 ** -3 + 10 ** -4 + 10 ** -5)
check("Harmonics levels", all(near(r["levels"][k][1], lv[k], 1e-6) for k in lv), str({k: v[1] for k, v in r["levels"].items()}))
check("THD %", near(r["thd_pct"], thd, 1e-3), "%.4f %% (expect %.4f)" % (r["thd_pct"], thd))

# TOI: two -20 dBm tones, IM3 at -80 dBm -> TOI = -20 + 60/2 = +10 dBm
ft = np.linspace(99.0e6, 101.0e6, 2001)
dt_ = np.full_like(ft, -110.0)
for x, p in ((99.9e6, -20), (100.1e6, -20), (99.7e6, -80), (100.3e6, -80)):
    dt_[np.argmin(np.abs(ft - x))] = p
r = meas.toi(ft, dt_, 1e3)
check("TOI +10 dBm", near(r["toi_lower"], 10, 1e-6) and near(r["toi_upper"], 10, 1e-6), "%.2f / %.2f" % (r["toi_lower"], r["toi_upper"]))

# T-Power: 25 % duty burst at -30 dBm on -100 dBm
t = np.linspace(0, 10e-3, 1001)
dp = np.where((t % 4e-3) < 1e-3, -30.0, -100.0)
r = meas.tpower(t, dp, 0, None, "RMS")
duty = float(np.mean((t % 4e-3) < 1e-3))
check("T-Power peak", near(r["peak_dbm"], -30, 1e-9), "%.2f" % r["peak_dbm"])
check("T-Power RMS = peak + 10log(duty)", near(r["rms_dbm"], -30 + 10 * math.log10(duty), 0.01),
      "%.2f dBm (duty %.3f)" % (r["rms_dbm"], duty))
r = meas.tpower(t, dp, 0.0, 0.9e-3, "Average")
check("T-Power gated on the burst", near(r["value"], -30, 1e-9), "%.2f" % r["value"])


# ---------------------------------------------------------------- simulator traces
def sim_trace(inst, **kw):
    for cmd in kw.get("cmds", []):
        inst.write(cmd)
    inst.write(":INITiate:CONTinuous OFF")
    vals = []
    n = kw.get("avg", 1)
    for _ in range(n):
        inst.write(":INITiate:IMMediate")
        inst.query("*OPC?")
        vals.append(10 ** (parse_block_values(inst.query(":TRACe:DATA? TRACE1")) / 10))
    d = 10 * np.log10(np.mean(vals, axis=0))
    s = float(inst.query(":SENSe:FREQuency:STARt?"))
    e = float(inst.query(":SENSe:FREQuency:STOP?"))
    rb = float(inst.query(":SENSe:BANDwidth:RESolution?"))
    return np.linspace(s, e, len(d)), d, rb


inst = SimInstrument("DSA815")
inst.SWT_SLEEP = 0
base = [":DISP:WIN:TRAC:Y:SCAL:RLEV -10", ":SENS:POW:ATT 0", ":SENS:DET RMS"]

f, d, rb = sim_trace(inst, cmds=base + [":SENS:FREQ:CENT 650 MHz", ":SENS:FREQ:SPAN 12 MHz"], avg=8)
r = meas.chan_power(f, d, rb, 650e6, 7.6e6)
check("SIM CHP DVB-T 7.6 MHz = -10 dBm", near(r["power_dbm"], -10, 0.3), "%.2f dBm (RBW %g kHz)" % (r["power_dbm"], rb / 1e3))

f, d, rb = sim_trace(inst, cmds=[":SENS:FREQ:SPAN 26 MHz"], avg=8)
r = meas.acp(f, d, rb, 650e6, 7.6e6, 7.6e6, 8e6)
exp = -40 + 10 * math.log10(7.2 / 7.6)        # the shoulder covers 7.2 MHz of the 8 MHz-spaced channel
check("SIM ACP lower", near(r["lower_dbc"], exp, 0.5), "%.2f dBc (expect %.2f)" % (r["lower_dbc"], exp))
check("SIM ACP upper", near(r["upper_dbc"], exp, 0.5), "%.2f dBc" % r["upper_dbc"])

r = meas.obw(f, d, rb, 99.0)
check("SIM OBW with RBW 300 kHz is widened by the filter", 7.55e6 < r["obw"] < 7.75e6, "%.3f MHz" % (r["obw"] / 1e6))
f, d, rb = sim_trace(inst, cmds=[":SENS:FREQ:SPAN 12 MHz", ":SENS:BAND 30 kHz", ":SENS:SWE:POIN 3001"], avg=4)
r = meas.obw(f, d, rb, 99.0)
check("SIM OBW 99 % = 7.52 MHz (RBW 30 kHz)", near(r["obw"], 0.99 * 7.6e6, 30e3) and not r["warn"],
      "%.3f MHz %s" % (r["obw"] / 1e6, r["warn"]))
inst.write(":SENS:BAND:AUTO ON")
inst.write(":SENS:SWE:POIN 601")

f, d, rb = sim_trace(inst, cmds=[":SENS:FREQ:SPAN 42 MHz"], avg=8)
r = meas.cn(f, d, rb, 650e6, 7.6e6, 15e6, 2e6)
exp = -10 - (-135 + 10 * math.log10(7.6e6))
check("SIM C/N (DANL -135 dBm/Hz at 0 dB att)", near(r["cn_db"], exp, 1.0), "%.2f dB (expect %.2f)" % (r["cn_db"], exp))

# 100 MHz at -20 dBm, harmonics -35, -45, -52, -60, -66 dBc
f, d, rb = sim_trace(inst, cmds=[":SENS:DET POS", ":SENS:FREQ:STAR 50 MHz", ":SENS:FREQ:STOP 650 MHz",
                                 ":SENS:SWE:POIN 3001"])
r = meas.harmonics(f, d, rb, 100e6, 6)
true = {1: -20, 2: -55, 3: -65, 4: -72, 5: -80, 6: -86}
good = [k for k in r["levels"] if k not in r["in_noise"]]
check("SIM harmonics, RBW %g kHz: H4..H6 flagged as noise, the others right" % (rb / 1e3),
      set(r["in_noise"]) == {4, 5, 6} and all(near(r["levels"][k][1], true[k], 1.2) for k in good),
      "levels %s  noise %s" % ({k: round(v[1], 1) for k, v in r["levels"].items()}, r["in_noise"]))
f, d, rb = sim_trace(inst, cmds=[":SENS:BAND 10 kHz"])
r = meas.harmonics(f, d, rb, 100e6, 6)
dbc = {k: r["levels"][k][1] - r["levels"][1][1] for k in r["levels"]}
want = {2: -35, 3: -45, 4: -52, 5: -60}
check("SIM harmonics, RBW 10 kHz: H2..H5", all(near(dbc[k], v, 1.0) for k, v in want.items()),
      " ".join("H%d %.1f" % (k, v) for k, v in dbc.items()) + "  noise: %s" % r["in_noise"])
inst.write(":SENS:BAND:AUTO ON")

f, d, rb = sim_trace(inst, cmds=[":SENS:FREQ:CENT 433.95 MHz", ":SENS:FREQ:SPAN 500 kHz", ":SENS:BAND 1 kHz",
                                 ":SENS:SWE:POIN 601"])
r = meas.toi(f, d, rb)
check("SIM TOI +5 dBm", near(r.get("toi"), 5, 1.0), "%s" % r.get("rows"))

inst.write(":SENS:BAND:AUTO ON")
inst.write(":SENS:FREQ:CENT 947.4 MHz")
inst.write(":SENS:BAND 1 MHz")
inst.write(":SENS:FREQ:SPAN 0")
inst.write(":SENS:SWE:TIME 10 ms")
inst.write(":SENS:DET RMS")
inst.write(":INITiate:IMMediate")
inst.query("*OPC?")
d = parse_block_values(inst.query(":TRACe:DATA? TRACE1"))
t = np.linspace(0, float(inst.query(":SENS:SWE:TIME?")), len(d))
r = meas.tpower(t, d, 0, None, "RMS")
exp = -50 + 10 * math.log10(0.577 / 4.615)
check("SIM T-Power GSM burst peak -50 dBm", near(r["peak_dbm"], -50, 1.5), "%.2f dBm" % r["peak_dbm"])
check("SIM T-Power RMS = burst x duty", near(r["rms_dbm"], exp, 1.5), "%.2f dBm (expect %.2f)" % (r["rms_dbm"], exp))

print("\n%d/%d checks passed" % (sum(ok_all), len(ok_all)))
sys.exit(0 if all(ok_all) else 1)
