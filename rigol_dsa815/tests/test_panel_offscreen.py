"""The REAL dsa_panel.py with a real Qt (offscreen), connected to the simulator through the real worker.

Every softkey of every menu is pressed (params: knob, arrows, keypad entry; choices: every option),
plus the hard keys, Preset, Auto, Run/Hold; every SCPI command reaching the simulator must be
accepted (:SYSTem:ERRor? stays empty). Then each Meas is run and its result checked against the
simulated signals, with a screenshot per measurement.

usage: python tests/test_panel_offscreen.py [--lan] [screenshot folder]
  --lan: through the real network path (pyvisa-py, VXI-11) to tests/vxi11_server.py instead of
         the in-process simulator; also checks typing the IP + Enter and the remembered address
"""
import argparse
import os
import sys
import tempfile
import time
import traceback

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
sys.path.insert(0, HERE)
LAN = "--lan" in sys.argv
_pos = [a for a in sys.argv[1:] if not a.startswith("--")]
SHOTS = _pos[0] if _pos else os.path.join(tempfile.gettempdir(), "dsa815_shots" + ("_lan" if LAN else ""))
os.makedirs(SHOTS, exist_ok=True)

from PyQt6.QtCore import QSettings  # noqa: E402
from PyQt6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox, QDialog  # noqa: E402

import dsa_device as dd  # noqa: E402
import dsa_panel as dp  # noqa: E402

ok_all = []
exceptions = []


def check(name, cond, detail=""):
    ok_all.append(bool(cond))
    print("%s  %s  %s" % ("PASS" if cond else "FAIL", name, detail))


def hook(t, v, tb):
    exceptions.append("".join(traceback.format_exception(t, v, tb)))


sys.excepthook = hook

# ---- dialogs answer by themselves
TMP = tempfile.mkdtemp()
saved = []


def save_name(parent, caption, name, flt):
    fn = os.path.join(TMP, os.path.basename(name))
    saved.append(fn)
    return fn, flt


QFileDialog.getSaveFileName = staticmethod(save_name)
QFileDialog.getOpenFileName = staticmethod(lambda *a, **k: (saved_csv[0] if saved_csv else "", ""))
QInputDialog.getText = staticmethod(lambda *a, **k: (":SENSe:FREQuency:CENTer?", True))
QMessageBox.information = staticmethod(lambda *a, **k: None)
dialogs = []
QDialog.exec = lambda self: dialogs.append(self.windowTitle()) or 0
saved_csv = []

# ---- spy on the simulator the worker creates
made = []
orig = dd.SimTransport


class Spy(orig):
    def __init__(self, model="DSA815"):
        super().__init__(model)
        self.log = []
        self.errors = []
        made.append(self)

    def write(self, cmd):
        self.log.append(cmd)
        super().write(cmd)
        # check each command at once, so the failing one is named
        e = self.inst.query(":SYSTem:ERRor?")
        if not e.startswith("0,"):
            self.errors.append("%s -> %s" % (cmd, e))


dd.SimTransport = Spy
# the remembered instrument goes to a throw-away settings file
SETTINGS = os.path.join(tempfile.mkdtemp(), "dsa815_panel.ini")
dp.FrontPanel._settings = lambda self: QSettings(SETTINGS, QSettings.Format.IniFormat)
if LAN:
    import vxi11_server as vs
    srv = vs.VXI11Server("DSA815")
    made.append(srv)                     # same .log / .errors as the Spy
    PILL = "Remote"
    print("LAN mode:", srv.resource)
else:
    PILL = "SIM"


def sim_of(t):
    return t.inst.sim if LAN else t.inst


app = QApplication([sys.argv[0]])
app.setStyleSheet(dp.QSS)
args = argparse.Namespace(sim=not LAN, resource=srv.resource if LAN else None, model="auto", screenshot=None)
w = dp.FrontPanel(args)
w.resize(1600, 900)
w.show()


def pump(cond=lambda: False, timeout=0.05):
    t0 = time.time()
    while time.time() - t0 < timeout:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.003)
    return cond()


def sweeps(n=2, timeout=8.0):
    c0 = w.sweep_count
    return pump(lambda: w.sweep_count >= c0 + n, timeout)


check("connects to the simulator", pump(lambda: w.worker is not None and w.trace is not None, 10))
check("model and pill", w.model == "DSA815" and w.pill.text() == PILL, "%s %s" % (w.model, w.pill.text()))
check("brand strip", w.model_lbl.text() == "DSA815" and "1.5 GHz" in w.range_lbl.text(), w.range_lbl.text())
check("full span sweep", abs(w.freqs[0]) < 1 and abs(w.freqs[-1] - 1.5e9) < 1 and len(w.trace) == 601)
check("readback shown", "rbw" in w.act and "Auto" in w.ref_lbl.text(), w.ref_lbl.text())
spy = made[0]


def press_all(menu):
    w.open_menu(menu)
    pages = max(1, -(-len(w.current_items()) // dp.SLOTS))
    labels = []
    for page in range(pages):
        w.menu_page = page
        w.render_menu()
        for i in range(dp.SLOTS):
            items = w.current_items()
            idx = page * dp.SLOTS + i
            if idx >= len(items):
                break
            it = items[idx]
            lab = it.label.replace("\n", " ")
            if lab in ("Connect", "Load Ref CSV") or (menu == "SYSTEM" and lab == "Model"):
                continue                                   # tested separately
            labels.append(lab)
            if it.kind == "param":
                w.softkey(i)
                for step in (lambda: w.knob_turned(1), lambda: w.knob_turned(-1),
                             lambda: w.arrow(True), lambda: w.arrow(False)):
                    step()
                    pump()
                v = w.active.get()
                w.key_digit("1")
                w.key_enter()                              # 1 x default unit
                pump()
                if v is not None:
                    w.active.set(v)                        # back to where it was
                w.key_esc()
            elif it.kind == "toggle":
                opts = it.value()[0]
                for _ in range(len(opts)):
                    w.softkey(i)
                    pump()
                    w.open_menu(menu) if w.menu_stack[-1] != menu else None
                    w.menu_page = page
                    w.render_menu()
            else:
                w.softkey(i)
                pump()
                if w.menu_stack[-1] != menu:
                    w.open_menu(menu)
                    w.menu_page = page
                    w.render_menu()
            pump(timeout=0.08)
    return labels


menus = [m for m in w.menus if m not in ("MEAS", "MEAS_SETUP")]
for m in menus:
    n_err = len(spy.errors)
    n_exc = len(exceptions)
    labels = press_all(m)
    check("menu %-8s %d keys" % (m, len(labels)), len(spy.errors) == n_err and len(exceptions) == n_exc,
          "; ".join(spy.errors[n_err:]) + "".join(exceptions[n_exc:])[-600:])
    w.preset()
    sweeps(1)

check("TG refused on a DSA815 (no TG)", not w.tg_on)
check("trace / peaks CSV and PNGs written", any(f.endswith(".csv") and os.path.exists(f) for f in saved)
      and any(f.endswith(".png") and os.path.exists(f) for f in saved), ", ".join(os.path.basename(f) for f in saved))
saved_csv[:] = [f for f in saved if "trace" in f]
w.load_ref_csv()
check("load reference CSV", w.ref_trace is not None and len(w.ref_trace[0]) > 100)
check("dialogs opened (info, console, capture)", {"Device info", "> :SENSe:FREQuency:CENTer?", "DSA815 screen"} <= set(dialogs),
      str(dialogs))

# Meas: every softkey of Meas, then every Meas Setup page of each measurement
n_err, n_exc = len(spy.errors), len(exceptions)
press_all("MEAS")
for key in dp.MEAS_NAMES:
    w.select_meas(key)
    sweeps(1)
    press_all("MEAS_SETUP")
    sweeps(1)
check("Meas and Meas Setup keys", len(spy.errors) == n_err and len(exceptions) == n_exc,
      "; ".join(spy.errors[n_err:]) + "".join(exceptions[n_exc:])[-800:])
w.preset()
sweeps(2)

# hard keys and front-panel keys
for k, b in w.hard_keys.items():
    b.click()
    pump()
    if w.menu_stack[-1] != k:
        check("hard key %s" % k, False)
check("all %d hard keys open their menu" % len(w.hard_keys), True)
w.toggle_run()
pump(timeout=0.3)
c = w.sweep_count
pump(timeout=0.5)
check("Run/Hold holds", w.sweep_count == c and not w.running)
w.toggle_run()
check("Run/Hold runs again", sweeps(2))
w.auto_tune()
# at full span (RBW 1 MHz) the 7.6 MHz DVB-T channel (-10 dBm) shows at -18.6 dBm, above the 100 MHz CW (-20 dBm)
check("Auto zooms on the strongest signal (DVB-T 650 MHz)", pump(lambda: getattr(w, "_auto_state", 1) == 0, 8)
      and sweeps(2) and abs(w.mk_freq() - 650e6) < 4e6 and w.span() < 50e6,
      "marker %s, span %s" % (dp.fmt_freq(w.mk_freq()), dp.fmt_freq(w.span())))
w.preset()
sweeps(2)


# ---- measurements on the simulated signals (settings like the DEMO in dsa_panel.main)
def run_meas(name, setup, n=6):
    w.preset()
    sweeps(1)
    setup()
    w.open_menu("MEAS_SETUP")
    sweeps(n, 20)
    pump(timeout=0.2)
    w.grab().save(os.path.join(SHOTS, "meas_%s.png" % name))
    return w.meas_res or {}


def val(r, key):
    v = r.get(key)
    return v if v is not None else float("nan")


r = run_meas("chp", lambda: (w.set_center(650e6), w._mp("chp_bw", 7.6e6), w._mp("chp_span", 12e6), w.select_meas("CHP")))
check("Chan Pwr DVB-T = -10 dBm", abs(val(r, "power_dbm") + 10) < 0.5 and w.det == "RMS", "%.2f dBm" % val(r, "power_dbm"))
check("Chan Pwr applies its span", abs(w.span() - 12e6) < 1 and abs(w.center() - 650e6) < 1, dp.fmt_freq(w.span()))

r = run_meas("acp", lambda: (w.set_center(650e6), w._mp("acp_main", 7.6e6), w._mp("acp_adj", 7.6e6),
                             w._mp("acp_spacing", 8e6), w.select_meas("ACP"), w.set_meas_avg(True)), 10)
check("ACP lower / upper about -40 dBc", abs(val(r, "lower_dbc") + 40) < 1.5 and abs(val(r, "upper_dbc") + 40) < 1.5,
      "%.2f / %.2f dBc" % (val(r, "lower_dbc"), val(r, "upper_dbc")))
check("ACP shows 3 channel bands", sum(x.isVisible() for x in w.meas_regions) == 3)

r = run_meas("obw_fm_noisy", lambda: (w.set_center(98.5e6), w.set_span(600e3), w.select_meas("OBW")))
check("OBW of a weak FM station (-58 dBm): noise warning", "Noise floor" in r.get("warn", ""), r.get("warn"))
r = run_meas("obw", lambda: (w.set_center(650e6), w.set_span(10e6), w.select_meas("OBW")))
check("OBW 99 % of the DVB-T channel", 7.5e6 < val(r, "obw") < 7.7e6 and not r.get("warn"),
      "%s %s" % (dp.fmt_freq(val(r, "obw")), r.get("warn")))
check("OBW edge lines", sum(x.isVisible() for x in w.meas_lines) == 2)

r = run_meas("ebw", lambda: (w.set_center(100e6), w.set_span(200e3), w.select_meas("EBW")))
rbw = w.act.get("rbw")
check("EBW -10 dB of a CW = 1.82 x RBW", abs(val(r, "ebw") / (1.8226 * rbw) - 1) < 0.12,
      "%s, RBW %s" % (dp.fmt_freq(val(r, "ebw")), dp.fmt_bw(rbw)))

r = run_meas("cn", lambda: (w.set_center(650e6), w._mp("cn_cbw", 7.6e6), w._mp("cn_nbw", 2e6), w._mp("cn_off", 15e6),
                            w.select_meas("CN")))
exp = -10 - (-135 + w.act.get("att", 10) + 68.81)
check("C/N of the DVB-T channel", abs(val(r, "cn_db") - exp) < 1.5, "%.2f dB (expect %.2f)" % (val(r, "cn_db"), exp))

r = run_meas("harm", lambda: (w.set_harm_f0(100e6), w.select_meas("HARM")))
lv = r.get("levels", {})
check("Harmo Dist: fundamental 100 MHz, H2 -35 dBc", 1 in lv and 2 in lv and abs(lv[2][1] - lv[1][1] + 35) < 1.5,
      " ".join("H%d %.1f" % (k, v[1]) for k, v in lv.items()))

r = run_meas("toi", lambda: (w.set_center(433.95e6), w.set_span(500e3), w.set_rbw(1e3), w.select_meas("TOI")))
check("TOI of the 433.9/434.0 MHz tones = +5 dBm", abs(val(r, "toi") - 5) < 1.5, "%.2f dBm" % val(r, "toi"))

r = run_meas("tpow", lambda: (w.set_center(947.4e6), w.set_rbw(1e6), w.set_swt(10e-3), w.select_meas("TPOW")))
vr = w.plot.getPlotItem().vb.viewRange()[0]
check("T-Power: zero span, x axis in time", w.zero_span and abs(w.freqs[-1] - 0.01) < 1e-9 and abs(vr[1] - 0.01) < 1e-9,
      "trace 0..%s, plot %g..%g s" % (dp.fmt_time(w.freqs[-1]), vr[0], vr[1]))
check("T-Power: the trace shows the GSM bursts", (w.trace > -56).sum() > 20, "%d points above -56 dBm" % (w.trace > -56).sum())
check("T-Power peak of the GSM burst", abs(val(r, "peak_dbm") + 50) < 2, "%.2f dBm" % val(r, "peak_dbm"))
w._mp("tp_start", 0.0)
w._mp("tp_stop", 0.4e-3)
sweeps(3)
check("T-Power gate", w.meas_res["regions"][0] == (0.0, 0.4e-3))

w.save_meas_csv()
check("Meas CSV", os.path.exists(saved[-1]) and "T-Power" in open(saved[-1]).read(), os.path.basename(saved[-1]))
w.select_meas(None)
w.last_span_fn()
vr = w.plot.getPlotItem().vb.viewRange()[0]
check("leave zero span", sweeps(2) and not w.zero_span and w.freqs[-1] > 1e6 and abs(vr[0] - w.start) < 1 and abs(vr[1] - w.stop) < 1,
      "%s, plot %s..%s" % (dp.fmt_freq(w.span()), dp.fmt_freq(vr[0]), dp.fmt_freq(vr[1])))

# disconnect / reconnect from System -> Connect, then the window closes cleanly
w.toggle_connect()
check("disconnect", pump(lambda: w.worker is None, 5) and spy.log[-1] == ":INITiate:CONTinuous ON")
w.toggle_connect()
check("reconnect", pump(lambda: w.worker is not None and w.pill.text() == PILL, 10) and sweeps(2))

# firmware that sends at most 601 points: the display must keep running at 3001 points
spy = made[-1]
sim_of(spy).TRACE_MAX = 601
w.set_points(3001)
check("3001 points asked, 601 sent: sweeps continue", sweeps(3) and len(w.trace) == 601 and w.points == 3001
      and "601 points" in w.msg.text(), w.msg.text())
sim_of(spy).TRACE_MAX = None
w.set_points(601)
sweeps(2)

# a long sweep (0.6 s): the trace comes after the end of it, the knob is not stuck behind it
sim_of(spy).SWT_CAP = 2.0
w.set_swt(0.6)
sweeps(1, 10)                                  # the sweep running before the change
c = w.sweep_count
t0 = time.time()
pump(lambda: w.sweep_count >= c + 2, 10)
check("0.6 s sweeps", w.sweep_count >= c + 2 and time.time() - t0 > 1.15, "%.2f s for 2 sweeps" % (time.time() - t0))
t0 = time.time()
w.set_center(200e6)
check("a change during a long sweep shows at once", pump(lambda: w.trace is not None and abs(w.center() - 200e6) < 1
                                                         and w.sweep_count > c + 2, 3) and time.time() - t0 < 1.5,
      "%.2f s" % (time.time() - t0))
w.set_swt_auto(True)
sim_of(spy).SWT_CAP = 0.15
sweeps(2)
w.grab().save(os.path.join(SHOTS, "panel_fullspan.png"))
if LAN:
    w.toggle_connect()
    pump(lambda: w.worker is None, 5)
    host = srv.resource.split("::")[1]
    w.port_combo.setEditText(host)            # typed by the user, then Enter
    w.port_combo.lineEdit().returnPressed.emit()
    check("typed address + Enter connects", pump(lambda: w.worker is not None and w.pill.text() == PILL, 10)
          and w.worker.resource == dd.resource_from_text(host) and sweeps(2), w.worker.resource if w.worker else "")
w.close()
pump(timeout=0.5)
if LAN:
    check("the address is remembered", QSettings(SETTINGS, QSettings.Format.IniFormat).value("resource") == srv.resource)
    w2 = dp.FrontPanel(argparse.Namespace(sim=False, resource=None, model="auto", screenshot=None))
    w2.show()
    check("next start connects to it by itself", pump(lambda: w2.worker is not None and w2.trace is not None, 15))
    w2.close()
    pump(timeout=0.5)
    srv.close()
check("no SCPI error during the whole run", not any(s.errors for s in made), "; ".join(e for s in made for e in s.errors))
check("no Python exception", not exceptions, "\n".join(exceptions)[-1500:])
print("screenshots in", SHOTS)
print("\n%d/%d checks passed" % (sum(ok_all), len(ok_all)))
sys.exit(0 if all(ok_all) else 1)
