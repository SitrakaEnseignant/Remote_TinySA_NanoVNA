"""SCPI layer: the simulator's parser, every command the panel and the worker send, and the real
DeviceWorker thread talking to the simulator (sweeps, zero span, console, screen capture).

usage: python tests/test_scpi_sim.py
"""
import os
import re
import sys
import time

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QCoreApplication  # noqa: E402

import dsa_device as dd  # noqa: E402

ok_all = []


def check(name, cond, detail=""):
    ok_all.append(bool(cond))
    print("%s  %s  %s" % ("PASS" if cond else "FAIL", name, detail))


def no_error(inst):
    e = inst.query(":SYSTem:ERRor?")
    return e.startswith("0,"), e


# ---------------------------------------------------------------- parser
inst = dd.SimInstrument("DSA815")
inst.SWT_SLEEP = 0
idn = inst.query("*IDN?")
check("*IDN?", idn.startswith("Rigol Technologies,DSA815,"), idn)
check("*OPC?", inst.query("*OPC?") == "1")

pairs = [  # (long form write, short form query, expected reply)
    (":SENSe:FREQuency:CENTer 100000000", ":FREQ:CENT?", 100e6),
    (":SENSe:FREQuency:SPAN 2 MHz", ":SENS:FREQ:SPAN?", 2e6),
    (":SENSe:BANDwidth:RESolution 30000", ":BAND?", 30e3),
    (":SENSe:BANDwidth:VIDeo 3000", ":BAND:VID?", 3e3),
    (":SENSe:POWer:RF:ATTenuation 20", ":POW:ATT?", 20),
    (":DISPlay:WINdow:TRACe:Y:SCALe:RLEVel -12.5", ":DISP:WIN:TRAC:Y:RLEV?", -12.5),
    (":DISPlay:WINdow:TRACe:Y:SCALe:PDIVision 5", ":DISP:WIN:TRAC:Y:PDIV?", 5),
    (":SENSe:SWEep:POINts 1001", ":SWE:POIN?", 1001),
    (":SENSe:SWEep:TIME 0.5", ":SWE:TIME?", 0.5),
]
for w, q, exp in pairs:
    inst.write(w)
    got = float(inst.query(q))
    good, err = no_error(inst)
    check("%s -> %s" % (w, q), abs(got - exp) < 1e-6 * max(1, abs(exp)) and good, "%g %s" % (got, err))

for code in ("NEG", "NORM", "POS", "RMS", "SAMP", "VAV"):
    inst.write(":SENSe:DETector:FUNCtion %s" % code)
    check("detector %s" % code, inst.query(":DET?") == code)
inst.write(":DETector NEGative")
check("detector long form NEGative", inst.query(":SENS:DET:FUNC?") == "NEG")

inst.write(":SENSe:BANDwidth:RESolution:AUTO ON")
inst.write(":SENSe:FREQuency:SPAN 10 MHz")
check("RBW auto follows the span", float(inst.query(":BAND?")) == 100e3, inst.query(":BAND?"))
check("RBW:AUTO? = 1", inst.query(":BAND:AUTO?") == "1")
inst.write(":SENSe:SWEep:POINts 50")
check("points clamped to 101", inst.query(":SWE:POIN?") == "101")
inst.write(":SENSe:SWEep:POINts 601")

inst.write(":FOOBar 1")
e = inst.query(":SYSTem:ERRor?")
check("unknown header -> -113", e.startswith("-113"), e)
check("error queue then empty", inst.query(":SYST:ERR?").startswith("0,"))
inst.write(":SENSe:DETector:FUNCtion BANANA")
e = inst.query(":SYST:ERR?")
check("bad parameter -> -224", e.startswith("-224"), e)
inst.write(":OUTPut:STATe ON")
check("TG command refused on a DSA815 without TG", not no_error(inst)[0])

inst.write(":INITiate:CONTinuous OFF")
inst.write(":INITiate:IMMediate")
inst.query("*OPC?")
raw = inst.query(":TRACe:DATA? TRACE1")
m = re.match(r"#(\d)(\d+)", raw)
nd = int(m.group(1))
blen = int(raw[2:2 + nd])
vals = dd.parse_block_values(raw)
check("trace block header", len(raw) - 2 - nd == blen, "#%d%s, %d bytes" % (nd, raw[2:2 + nd], blen))
check("trace has 601 values in dBm", len(vals) == 601 and -160 < np.median(vals) < 0, "median %.1f" % np.median(vals))
check("parse_block_values without header", len(dd.parse_block_values("-1.0, -2.5,-3")) == 3)
bmp = inst.read_raw_block(":PRIVate:SNAP? BMP")
check("simulated screen capture is a BMP", bmp[:2] == b"BM" and len(bmp) > 800 * 480 * 3, "%d bytes" % len(bmp))
check("resource_from_text IP", dd.resource_from_text("192.168.1.50") == "TCPIP0::192.168.1.50::INSTR")
check("resource_from_text VISA kept", dd.resource_from_text("USB0::0x1AB1::0x0960::X::INSTR") == "USB0::0x1AB1::0x0960::X::INSTR")

# ---------------------------------------------------------------- every command string in the sources
SAMPLE = {"DETector": "RMS", "GAIN": "ON", "OUTPut": "OFF", "AUTO": "ON"}
tg = dd.SimInstrument("DSA815-TG")
tg.SWT_SLEEP = 0
cmds = set()
for fn in ("dsa_panel.py", "dsa_device.py"):
    src = open(os.path.join(ROOT, fn), encoding="utf-8").read()
    cmds |= set(re.findall(r'"((?::[A-Z][A-Za-z]+)+(?: [^"]*)?|\*[A-Z]{3}\??)"', src))
bad = []
for c in sorted(cmds):
    if c.startswith(":PRIV") or c.startswith(":FOO"):
        continue
    word = next((k for k in SAMPLE if k in c), None)
    filled = c.replace("%s", SAMPLE.get(word, "ON")).replace("%d", "10").replace("%g", "-10")
    try:
        if "?" in filled:
            tg.query(filled)
        else:
            tg.write(filled)
    except Exception as ex:
        bad.append("%s (%s)" % (filled, ex))
        continue
    good, err = no_error(tg)
    if not good:
        bad.append("%s -> %s" % (filled, err))
check("all %d SCPI strings of the panel/worker accepted" % len(cmds), not bad, "; ".join(bad))

# ---------------------------------------------------------------- the real worker thread
app = QCoreApplication(sys.argv)
made = []
orig = dd.SimTransport


class SpyTransport(orig):
    def __init__(self, model="DSA815"):
        super().__init__(model)
        self.log = []
        made.append(self)

    def write(self, cmd):
        self.log.append(cmd)
        super().write(cmd)


dd.SimTransport = SpyTransport
w = dd.DeviceWorker(dd.SIM_PORT, "auto", sim_model="DSA815")
got = dict(sweeps=[], settings=[], replies={}, conn=None, disc=None)
w.connected.connect(lambda m, i: got.__setitem__("conn", (m, i)))
w.disconnected.connect(lambda r: got.__setitem__("disc", r))
w.sweep_ready.connect(lambda x, y, dt, asked: got["sweeps"].append((x, y, asked)))
w.settings.connect(lambda d: got["settings"].append(d))
w.reply.connect(lambda t, r: got["replies"].__setitem__(t, r))


def pump(cond, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return False


w.set_sweep(88e6, 108e6, 601)
w.start()
check("worker connects", pump(lambda: got["conn"] is not None), str(got["conn"]))
check("sweeps arrive", pump(lambda: len(got["sweeps"]) >= 3), "%d sweeps" % len(got["sweeps"]))
x, y, asked = got["sweeps"][-1]
check("x axis = requested range", abs(x[0] - 88e6) < 1 and abs(x[-1] - 108e6) < 1 and len(y) == 601, "%g..%g" % (x[0], x[-1]))
st = got["settings"][-1]
check("settings read back", {"rbw", "vbw", "att", "swt", "det", "points"} <= set(st), str(st))
check("FM stations visible", np.max(y) > -70, "max %.1f dBm" % np.max(y))
tr = made[0]
check("single sweeps (:INITiate:CONTinuous OFF)", ":INITiate:CONTinuous OFF" in tr.log)

w.send(":SENSe:FREQuency:CENTer?", 1)
w.console(":SENSe:BANDwidth:RESolution 3000", 2)
w.capture(3)
check("query reply", pump(lambda: 1 in got["replies"]), str(got["replies"].get(1)))
check("console write reports :SYSTem:ERRor?", pump(lambda: 2 in got["replies"]) and "No error" in got["replies"][2],
      str(got["replies"].get(2)))
check("capture bytes", pump(lambda: 3 in got["replies"]) and bytes(got["replies"][3][:2]) == b"BM")
n0 = len(got["settings"])
check("RBW change read back", pump(lambda: any(d.get("rbw") == 3000 for d in got["settings"][n0 - 1:])))

w.set_sweep(947.4e6, 947.4e6, 601)               # zero span
w.send(":SENSe:SWEep:TIME 0.01")
ok = pump(lambda: got["sweeps"][-1][2][0] == got["sweeps"][-1][2][1])
x, y, asked = got["sweeps"][-1]
check("zero span: x axis in seconds", ok and x[0] == 0 and abs(x[-1] - 0.01) < 1e-9, "0..%g s" % x[-1])
check("zero span: commands", ":SENSe:FREQuency:SPAN 0" in tr.log and ":SENSe:FREQuency:CENTer 947400000" in tr.log)

w.set_sweep(400e6, 500e6, 401)                    # leave zero span, other point count
ok = pump(lambda: len(got["sweeps"][-1][1]) == 401 and got["sweeps"][-1][2][0] == 400e6)
x, y, asked = got["sweeps"][-1]
check("leave zero span + 401 points", ok and abs(x[0] - 400e6) < 1 and abs(x[-1] - 500e6) < 1, "%g..%g, %d" % (x[0], x[-1], len(y)))

w.set_running(False)
time.sleep(0.3)
pump(lambda: False, 0.3)
n = len(got["sweeps"])
pump(lambda: False, 0.5)
check("hold stops the sweeps", len(got["sweeps"]) == n)
w.single_sweep()
check("single sweep", pump(lambda: len(got["sweeps"]) == n + 1) and not pump(lambda: len(got["sweeps"]) > n + 1, 0.5))

w.stop()
check("worker stops", pump(lambda: got["disc"] is not None) and w.wait(3000))
check("continuous sweep restored on exit", tr.log[-1] == ":INITiate:CONTinuous ON", tr.log[-1])
dd.SimTransport = orig

w3 = dd.DeviceWorker(dd.SIM_PORT, "auto", sim_model="DSA815-TG")
got3 = {}
w3.connected.connect(lambda m, i: got3.__setitem__("m", m))
w3.start()
check("TG unit detected from :SYSTem:OPTions?", pump(lambda: "m" in got3) and got3["m"] == "DSA815-TG", str(got3))
w3.stop()
w3.wait(3000)

w2 = dd.DeviceWorker("TCPIP0::10.255.255.1::INSTR", "auto")
got2 = {}
w2.disconnected.connect(lambda r: got2.__setitem__("r", r))
w2.start()
check("unreachable instrument -> clean 'Connect failed'", pump(lambda: "r" in got2, 30) and got2["r"].startswith("Connect failed"),
      got2.get("r", "")[:120])
w2.wait(3000)

print("\n%d/%d checks passed" % (sum(ok_all), len(ok_all)))
sys.exit(0 if all(ok_all) else 1)
