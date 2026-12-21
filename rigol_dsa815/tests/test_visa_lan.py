"""The real network path: ScpiTransport + DeviceWorker -> pyvisa -> pyvisa-py -> VXI-11 (portmapper,
links, chunked reads, termination characters) -> tests/vxi11_server.py -> DSA800 simulator.

usage: python tests/test_visa_lan.py
"""
import os
import sys
import time


HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
sys.path.insert(0, HERE)
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtCore import QCoreApplication  # noqa: E402

import dsa_device as dd  # noqa: E402
import vxi11_server as vs  # noqa: E402

ok_all = []


def check(name, cond, detail=""):
    ok_all.append(bool(cond))
    print("%s  %s  %s" % ("PASS" if cond else "FAIL", name, detail))


srv = vs.VXI11Server("DSA815", max_recv=4096)
check("VXI-11 server (portmapper on 111: %s)" % ("yes" if srv.pmap else "no, port in the address"), True, srv.resource)

# ---------------------------------------------------------------- transport
t = dd.ScpiTransport(srv.resource)
idn = t.query("*IDN?")
check("*IDN? over VXI-11", idn.startswith("Rigol Technologies,DSA815"), idn)
t.write(":SENSe:FREQuency:CENTer 100000000")
check("write + query", t.query(":SENSe:FREQuency:CENTer?") == "100000000")
t.write(":INITiate:CONTinuous OFF")
t.write(":SENSe:SWEep:POINts 3001")
t.write(":INITiate:IMMediate")
while t.query("*OPC?") != "1":
    time.sleep(0.01)
raw = t.query(":TRACe:DATA? TRACE1")
v = dd.parse_block_values(raw)
check("3001-point ASCII trace in 4 kB chunks", len(v) == 3001 and len(raw) > 40000, "%d bytes" % len(raw))
t0 = time.time()
img = t.read_raw_block(":PRIVate:SNAP? BMP")
check("binary screen block holding 0x0A bytes, read in one go", img[:2] == b"BM" and b"\n" in img
      and time.time() - t0 < 2, "%d bytes in %.2f s" % (len(img), time.time() - t0))
check("next query still aligned after the block", t.query("*IDN?") == idn)
t.write(":SENSe:FREQuency:SPAN 1 MHz")
check("units in a command", t.query(":SENSe:FREQuency:SPAN?") == "1000000")
t.set_timeout(400)
t0 = time.time()
try:
    t.inst.read()
    check("read with nothing to read times out", False)
except Exception as e:
    check("read with nothing to read times out", 0.3 < time.time() - t0 < 2, type(e).__name__)
t.set_timeout(5000)
check("still usable after a timeout", t.query("*IDN?") == idn)
t.close()
check("no SCPI error", not srv.errors, "; ".join(srv.errors))

# ---------------------------------------------------------------- worker over the network
app = QCoreApplication(sys.argv)


def pump(cond, timeout=10.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.005)
    return cond()


def run_worker(resource, model_pref="auto"):
    w = dd.DeviceWorker(resource, model_pref)
    got = dict(sweeps=[], settings=[], replies={}, conn=None, disc=None)
    w.connected.connect(lambda m, i: got.__setitem__("conn", (m, i)))
    w.disconnected.connect(lambda r: got.__setitem__("disc", r))
    w.sweep_ready.connect(lambda x, y, dt, asked: got["sweeps"].append((x, y, dt, asked)))
    w.settings.connect(lambda d: got["settings"].append(d))
    w.reply.connect(lambda tk, r: got["replies"].__setitem__(tk, r))
    return w, got


srv.inst.stale_reads = 0
w, got = run_worker(srv.resource)
w.set_sweep(88e6, 108e6, 601)
w.start()
check("worker connects over LAN", pump(lambda: got["conn"] is not None), str(got["conn"]))
check("sweeps over LAN", pump(lambda: len(got["sweeps"]) >= 5), "%d sweeps" % len(got["sweeps"]))
x, y, dt, asked = got["sweeps"][-1]
check("trace and x axis", len(y) == 601 and abs(x[0] - 88e6) < 1 and abs(x[-1] - 108e6) < 1)
check("every trace read after the end of its sweep", srv.inst.stale_reads == 0, "%d stale reads" % srv.inst.stale_reads)

# a long sweep: *OPC? must be polled until it answers 1
srv.inst.sim.SWT_CAP = 2.0
w.send(":SENSe:SWEep:TIME 0.8")
n0, p0 = len(got["sweeps"]), srv.inst.opc_polls
check("0.8 s sweep", pump(lambda: len(got["sweeps"]) >= n0 + 2, 15))
dts = [s[2] for s in got["sweeps"][n0 + 1:n0 + 2]]
check("the worker waited for the whole sweep", dts and dts[0] >= 0.75, "%.2f s" % (dts[0] if dts else 0))
check("*OPC? polled (it answers 0 during the sweep)", srv.inst.opc_polls - p0 > 10, "%d polls" % (srv.inst.opc_polls - p0))
check("still no stale trace", srv.inst.stale_reads == 0)

# a new setting during a long sweep is applied without waiting for the end of it
w.send(":SENSe:SWEep:TIME 2")
pump(lambda: any(d.get("swt") == 2.0 for d in got["settings"]), 5)
pump(lambda: False, 0.4)                       # the 2 s sweep is running
t1 = time.time()
w.set_sweep(400e6, 500e6, 601)
w.send(":SENSe:SWEep:TIME 0.05")
ok = pump(lambda: any(s[3][0] == 400e6 for s in got["sweeps"]), 5)
check("a change during a 2 s sweep is not stuck behind it", ok and time.time() - t1 < 1.5, "%.2f s" % (time.time() - t1))
srv.inst.sim.SWT_CAP = 0.15

# firmware sending at most 601 points whatever the Points setting
srv.inst.sim.TRACE_MAX = 601
w.set_sweep(400e6, 500e6, 3001)
ok = pump(lambda: got["sweeps"][-1][3][2] == 3001, 5)
x, y, dt, asked = got["sweeps"][-1]
check("3001 points asked, 601 sent: traces keep coming", ok and len(y) == 601 and abs(x[-1] - 500e6) < 1, "%d values" % len(y))
srv.inst.sim.TRACE_MAX = None

w.set_sweep(947.4e6, 947.4e6, 601)
w.send(":SENSe:SWEep:TIME 0.01")
ok = pump(lambda: got["sweeps"][-1][3][0] == got["sweeps"][-1][3][1] and abs(got["sweeps"][-1][0][-1] - 0.01) < 1e-9)
check("zero span over LAN", ok)
w.console(":SENSe:BANDwidth:RESolution 3000", 1)
w.capture(2)
check("console", pump(lambda: 1 in got["replies"]) and "No error" in got["replies"][1], str(got["replies"].get(1)))
check("screen capture through the worker", pump(lambda: 2 in got["replies"], 10) and bytes(got["replies"][2][:2]) == b"BM")
w.stop()
check("worker stops, continuous sweep restored", pump(lambda: got["disc"] is not None) and w.wait(3000)
      and srv.inst.sim.s["cont"] and srv.log[-1] == ":INITiate:CONTinuous ON")
check("no SCPI error with the worker", not srv.errors, "; ".join(srv.errors))
srv.close()

# TG detection over the network
srv2 = vs.VXI11Server("DSA815-TG", use_portmapper=False)
w, got = run_worker(srv2.resource)
w.start()
check("DSA815-TG detected (IDN says DSA815)", pump(lambda: got["conn"] is not None) and got["conn"][0] == "DSA815-TG",
      str(got["conn"]))
w.stop()
w.wait(3000)
srv2.close()
srv3 = vs.VXI11Server("DSA815", use_portmapper=False)
w, got = run_worker(srv3.resource)
w.start()
check("plain DSA815 not taken for a TG model", pump(lambda: got["conn"] is not None) and got["conn"][0] == "DSA815")
check("the TG probe leaves no error behind", not srv3.errors, "; ".join(srv3.errors))
w.stop()
w.wait(3000)
srv3.close()

print("\n%d/%d checks passed" % (sum(ok_all), len(ok_all)))
sys.exit(0 if all(ok_all) else 1)
