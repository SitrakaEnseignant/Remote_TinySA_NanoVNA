"""
Rigol DSA815 device layer: SCPI over VISA (USB-TMC or LAN), a SCPI-level simulator,
and a worker thread.

Protocol notes (DSA800 Programming Guide):
  * Commands are SCPI, terminated by "\\n". The instrument is reached through VISA:
      USB : USB0::0x1AB1::<pid>::<serial>::INSTR   (Rigol USB vendor id 0x1AB1)
      LAN : TCPIP0::<ip address>::INSTR            (VXI-11)
  * :TRACe:DATA? TRACE1 -> "#9000009014 -1.390530e+01, -7.108871e+01, ..." (ASCii format):
    an IEEE block header (#, digit count, byte count) then comma separated values in the
    Y-axis unit (dBm after :UNIT:POWer DBM).
  * Frequencies are returned as integers in Hz, RBW/VBW as integers in Hz, the reference
    level in scientific notation, the attenuation as an integer in dB, booleans as 0/1.
  * The panel drives the analyzer in single-sweep mode (:INITiate:CONTinuous OFF), then for
    each trace: :INITiate:IMMediate, *OPC? (waits for the end of the sweep), :TRACe:DATA?
    That keeps every trace complete and lets the app do max hold, averaging and measurements.
    Continuous sweeping is restored on disconnect.
"""
import math
import os
import queue
import re
import sys
import threading
import time
import warnings

import numpy as np
from PyQt6.QtCore import QThread, pyqtSignal

try:
    import pyvisa
except ImportError:  # pragma: no cover
    pyvisa = None

SIM_PORT = "Simulator"
RIGOL_VID = "0x1AB1"

MODELS = {
    "DSA815":    dict(fmax=1.5e9, tg=False),
    "DSA815-TG": dict(fmax=1.5e9, tg=True),
    "DSA832":    dict(fmax=3.2e9, tg=False),
    "DSA832-TG": dict(fmax=3.2e9, tg=True),
    "DSA832E":   dict(fmax=3.2e9, tg=False),
    "DSA875":    dict(fmax=7.5e9, tg=False),
    "DSA875-TG": dict(fmax=7.5e9, tg=True),
}
RBW_LIST = [10, 30, 100, 300, 1e3, 3e3, 10e3, 30e3, 100e3, 300e3, 1e6]          # Hz, 1-3-10
VBW_LIST = [1, 3, 10, 30, 100, 300, 1e3, 3e3, 10e3, 30e3, 100e3, 300e3, 1e6, 3e6]
DETECTORS = {"POS": "Peak", "NEG": "Neg Peak", "SAMP": "Sample", "NORM": "Normal",
             "RMS": "RMS", "VAV": "Voltage Avg"}
ENBW_FACTOR = math.sqrt(math.pi / (4 * math.log(2)))    # 1.0645: Gaussian RBW filter


# ============================================================== helpers
def parse_block_values(text):
    """'#9000009014 -1.39e+01, -7.1e+01, ...' (or plain CSV) -> np.array of floats."""
    s = text.strip()
    if s.startswith("#"):
        n = int(s[1])
        s = s[2 + n:]
    vals = [float(x) for x in s.replace("\n", "").split(",") if x.strip()]
    return np.array(vals, dtype=np.float64)


def parse_ieee_block(raw):
    """Binary IEEE 488.2 definite block -> payload bytes."""
    i = raw.find(b"#")
    if i < 0:
        raise ValueError("no IEEE block header")
    n = int(raw[i + 1:i + 2])
    size = int(raw[i + 2:i + 2 + n])
    return raw[i + 2 + n:i + 2 + n + size]


def resource_from_text(text):
    """'192.168.1.50' -> 'TCPIP0::192.168.1.50::INSTR'; VISA strings pass through."""
    t = text.strip().split()[0] if text.strip() else ""
    if "::" in t or t == SIM_PORT:
        return t
    if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.\-]*", t):      # IP address or host name
        return "TCPIP0::%s::INSTR" % t
    return t


def _prepare_libusb():
    """On Windows, let pyusb (used by pyvisa-py) find the libusb DLL of the libusb-package wheel."""
    if sys.platform != "win32":
        return
    try:
        import libusb_package
        path = libusb_package.get_library_path()
        if path:
            d = os.path.dirname(str(path))
            os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
            if hasattr(os, "add_dll_directory"):
                os.add_dll_directory(d)
    except Exception:
        pass


def resource_managers():
    """The system VISA (NI-VISA, Keysight, Rigol UltraSigma...) if installed, then pyvisa-py."""
    out = []
    if pyvisa is None:
        return out
    _prepare_libusb()
    for backend in ("", "@py"):
        try:
            out.append(pyvisa.ResourceManager(backend) if backend else pyvisa.ResourceManager())
        except Exception:
            pass
    return out


def list_resources():
    """Return list of (resource, description, is_rigol)."""
    seen, out = set(), []
    for rm in resource_managers():
        try:
            with warnings.catch_warnings():          # pyvisa-py: "install zeroconf / psutil" notes
                warnings.simplefilter("ignore")
                found = rm.list_resources("?*::INSTR")
        except Exception:
            found = ()
        for r in found:
            if r in seen or r.startswith("ASRL"):
                continue
            seen.add(r)
            is_r = RIGOL_VID.lower() in r.lower() or "6833" in r or "DSA8" in r.upper()
            out.append((r, "Rigol" if is_r else "", is_r))
    out.sort(key=lambda x: (not x[2], x[0]))
    return out


# ============================================================== real instrument
class ScpiTransport:
    """SCPI over a VISA session."""

    def __init__(self, resource, timeout_ms=5000):
        if pyvisa is None:
            raise RuntimeError("pyvisa is not installed (pip install pyvisa pyvisa-py)")
        last = None
        self.inst = None
        for rm in resource_managers():
            try:
                self.inst = rm.open_resource(resource)
                break
            except Exception as e:      # this VISA library cannot open it: try the next one
                last = e
        if self.inst is None:
            raise RuntimeError("cannot open %s (%s)" % (resource, last))
        self.inst.timeout = timeout_ms
        self.inst.read_termination = "\n"
        self.inst.write_termination = "\n"
        try:
            self.inst.chunk_size = 1024 * 1024
        except Exception:
            pass
        try:
            self.inst.clear()
        except Exception:
            pass

    def set_timeout(self, ms):
        self.inst.timeout = int(ms)

    def write(self, cmd):
        self.inst.write(cmd)

    def query(self, cmd):
        return self.inst.query(cmd).strip()

    def read_raw_block(self, cmd):
        """Query that returns an IEEE 488.2 binary block (e.g. a screen image): '#', n digits,
        the length, the bytes, then maybe a newline (read with a short timeout, so a device that
        sends none does not block and one that does leaves nothing behind for the next query)."""
        self.inst.write(cmd)
        # binary data is full of 0x0A: with the "\n" termination on, the device would end each
        # read at every one of them (VXI-11 / USBTMC TermChar), i.e. thousands of tiny reads
        term = self.inst.read_termination
        self.inst.read_termination = None
        try:
            head = self.inst.read_bytes(2)
            if head[:1] != b"#" or not head[1:2].isdigit() or head[1:2] == b"0":
                raise ValueError("not an IEEE block: %r" % head)
            n = int(self.inst.read_bytes(int(head[1:2])))
            data = self.inst.read_bytes(n)
            old = self.inst.timeout
            try:
                self.inst.timeout = 300
                self.inst.read_bytes(1)
            except Exception:
                pass
            finally:
                self.inst.timeout = old
        finally:
            self.inst.read_termination = term
        return bytes(data)

    def close(self):
        try:
            # give the front panel back (go to local) where the VISA library can (NI-VISA...)
            self.inst.control_ren(pyvisa.constants.RENLineOperation.address_gtl)
        except Exception:
            pass
        try:
            self.inst.close()
        except Exception:
            pass


# ============================================================== simulator
def _erf(x):
    """Vectorised erf (Abramowitz & Stegun 7.1.26, |error| < 1.5e-7)."""
    x = np.asarray(x, dtype=np.float64)
    s = np.sign(x)
    a = np.abs(x)
    t = 1.0 / (1.0 + 0.3275911 * a)
    y = 1.0 - (((((1.061405429 * t - 1.453152027) * t) + 1.421413741) * t - 0.284496736) * t
               + 0.254829592) * t * np.exp(-a * a)
    return s * y


def _snap(v, lst):
    return min(lst, key=lambda x: abs(math.log(x) - math.log(max(v, 1e-9))))


class SimInstrument:
    """A SCPI-level DSA815: parses the same commands as the real instrument and answers in the
    same formats, so the whole panel (worker, readback, measurements) runs without hardware.

    Input signals (levels at the RF input, dBm):
      100 MHz CW -20 dBm with harmonics 200/300/400/500/600 MHz at -55/-65/-72/-80/-86 dBm
      FM broadcast band: 5 stations, 200 kHz wide
      Two-tone 433.90 / 434.00 MHz, -25 dBm each, input TOI +5 dBm (IM3 at -85 dBm)
      650 MHz digital channel (DVB-T like): 7.6 MHz wide, -10 dBm, shoulders at -40 dBc
      947.4 MHz GSM-like burst carrier: -50 dBm, 200 kHz, 577 us bursts every 4.615 ms
      1.2 GHz weak CW at -95 dBm (needs the preamplifier)
    """

    SIGNALS_CW = [(100e6, -20.0), (200e6, -55.0), (300e6, -65.0), (400e6, -72.0), (500e6, -80.0),
                  (600e6, -86.0), (433.90e6, -25.0), (434.00e6, -25.0), (433.80e6, -85.0),
                  (434.10e6, -85.0), (1.2e9, -95.0)]
    FM = [(89.3e6, -52.0), (94.1e6, -47.0), (98.5e6, -58.0), (101.7e6, -49.0), (106.2e6, -61.0)]
    DTV = dict(fc=650e6, bw=7.6e6, p=-10.0, shoulder_dbc=-40.0, shoulder_bw=7.6e6)
    GSM = dict(fc=947.4e6, bw=200e3, p=-50.0, period=4.615e-3, burst=0.577e-3)

    def __init__(self, model="DSA815"):
        self.model = model if model in MODELS else "DSA815"
        self.fmax = MODELS[self.model]["fmax"]
        self.errors = []
        self.rng = np.random.default_rng(1)
        self.t0 = time.monotonic()
        self.last_trace = None
        self.pending = None             # trace of the single sweep in progress
        self.busy_until = 0.0
        self.sweeps = 0
        self.preset()

    # ---------------------------------------------------------------- state
    def preset(self):
        self.s = dict(start=0.0, stop=self.fmax, points=601, rbw=1e6, rbw_auto=True,
                      vbw=1e6, vbw_auto=True, att=10, att_auto=True, preamp=False,
                      ref=0.0, pdiv=10.0, ref_offset=0.0, det="POS", swt=0.1, swt_auto=True,
                      cont=True, trace_mode="WRIT", avg=100, unit="DBM", fmt="ASC",
                      tg=False, tg_level=-20.0, klock=False)
        self._couple()

    def _couple(self):
        s = self.s
        span = s["stop"] - s["start"]
        if s["rbw_auto"]:
            s["rbw"] = _snap(max(span / 106.0, 100.0), RBW_LIST[2:]) if span > 0 else 1e6
        if s["vbw_auto"]:
            s["vbw"] = s["rbw"]
        if s["att_auto"]:
            s["att"] = int(max(0, min(30, math.ceil(s["ref"] + 10))))
        if s["swt_auto"]:
            if span > 0:
                s["swt"] = max(0.01, 2.5 * span / s["rbw"] ** 2 * max(1.0, s["rbw"] / s["vbw"]))
            else:
                s["swt"] = 0.01
            s["swt"] = min(s["swt"], 7500.0)

    def close(self):
        pass

    # ---------------------------------------------------------------- SCPI parsing
    @staticmethod
    def _node(n):
        n = n.upper()
        suffix = ""
        m = re.fullmatch(r"([A-Z*]+?)(\d+)", n)
        if m:
            n, suffix = m.group(1), m.group(2)
        special = {"WINDOW": "WIN", "WIND": "WIN", "PDIVISION": "PDIV", "PDI": "PDIV"}
        if n in special:
            return special[n], suffix
        if len(n) > 4 and not n.startswith("*"):
            n = n[:3] if n[3] in "AEIOU" else n[:4]
        return n, suffix

    def _key(self, header):
        nodes, suffixes = [], []
        for part in header.strip().lstrip(":").split(":"):
            if not part:
                continue
            n, suf = self._node(part)
            nodes.append(n)
            suffixes.append(suf)
        # drop the optional nodes
        if nodes and nodes[0] == "SENS":
            nodes, suffixes = nodes[1:], suffixes[1:]
        drop = []
        for i, n in enumerate(nodes):
            prev = nodes[i - 1] if i else ""
            if n == "IMM" or n == "SCAL":
                drop.append(i)
            elif n == "RES" and prev == "BAND":
                drop.append(i)
            elif n == "FUNC" and prev == "DET":
                drop.append(i)
            elif n == "RF" and prev == "POW":
                drop.append(i)
            elif n == "STAT" and prev in ("GAIN", "OUTP"):
                drop.append(i)
            elif n in ("TRAC", "DATA") and nodes[0] == "FORM":
                drop.append(i)
            elif n in ("LEV", "AMPL") and nodes[0] == "SOUR":
                drop.append(i)
            elif n == "NEXT" and prev == "ERR":
                drop.append(i)
        nodes = [n for i, n in enumerate(nodes) if i not in drop]
        suf = next((s for s in suffixes if s), "")
        return ":".join(nodes), suf

    def _err(self, code, text):
        self.errors.append('%d,"%s"' % (code, text))

    @staticmethod
    def _bool(a):
        return a.strip().upper() in ("ON", "1")

    @staticmethod
    def _num(a):
        """'100 MHz', '1e6', '-10 dBm', '2ms' -> float in base units."""
        m = re.fullmatch(r"\s*([-+]?[\d.]+(?:[eE][-+]?\d+)?)\s*([A-Za-z]*)\s*", a)
        if not m:
            raise ValueError(a)
        v = float(m.group(1))
        u = m.group(2).upper()
        mult = {"": 1, "HZ": 1, "KHZ": 1e3, "MHZ": 1e6, "GHZ": 1e9, "DB": 1, "DBM": 1,
                "S": 1, "MS": 1e-3, "US": 1e-6, "NS": 1e-9, "KS": 1e3}
        if u not in mult:
            raise ValueError(a)
        return v * mult[u]

    def write(self, line):
        for cmd in line.split(";"):
            if cmd.strip():
                self._execute(cmd.strip(), query=False)

    def query(self, line):
        out = None
        for cmd in line.split(";"):
            if cmd.strip():
                r = self._execute(cmd.strip(), query=cmd.strip().split()[0].endswith("?"))
                if r is not None:
                    out = r
        return "" if out is None else out

    def _execute(self, cmd, query):
        parts = cmd.split(None, 1)
        header = parts[0].rstrip("?")
        arg = parts[1] if len(parts) > 1 else ""
        key, suf = self._key(header)
        s = self.s
        try:
            if key == "*IDN":
                # the TG variant answers with the plain model name; :SYSTem:OPTions? tells the TG
                return "Rigol Technologies,%s,DSA8A000000001,00.01.19.00.02" % self.model.replace("-TG", "")
            if key == "*OPC":
                # like the DSA800 (Programming Guide): *OPC? does not wait, it answers 0 while
                # the sweep started by :INITiate is running and 1 once it is finished
                if query:
                    return "1" if self._sweep_done() else "0"
                return None
            if key == "*RST":
                self.preset()
                return None
            if key in ("*CLS",):
                self.errors.clear()
                return None
            if key == "*WAI":
                return None
            if key == "SYST:ERR":
                return self.errors.pop(0) if self.errors else '0,"No error"'
            if key == "SYST:OPT":
                return "TG-DSA800" if MODELS[self.model]["tg"] else "0"
            if key == "SYST:PRES":
                self.preset()
                return None
            if key == "SYST:KLOC":
                if query:
                    return "1" if s["klock"] else "0"
                s["klock"] = self._bool(arg)
                return None

            # frequency
            if key in ("FREQ:STAR", "FREQ:STOP", "FREQ:CENT", "FREQ:SPAN"):
                if query:
                    c, sp = (s["start"] + s["stop"]) / 2, s["stop"] - s["start"]
                    v = {"FREQ:STAR": s["start"], "FREQ:STOP": s["stop"], "FREQ:CENT": c, "FREQ:SPAN": sp}[key]
                    return "%d" % round(v)
                v = self._num(arg)
                c, sp = (s["start"] + s["stop"]) / 2, s["stop"] - s["start"]
                if key == "FREQ:STAR":
                    s["start"] = max(0.0, min(v, self.fmax))
                    s["stop"] = max(s["stop"], s["start"])
                elif key == "FREQ:STOP":
                    s["stop"] = max(0.0, min(v, self.fmax))
                    s["start"] = min(s["start"], s["stop"])
                elif key == "FREQ:CENT":
                    # the centre is kept exactly; the span shrinks if it no longer fits
                    c = max(0.0, min(v, self.fmax))
                    sp = min(sp, 2 * min(c, self.fmax - c))
                    s["start"], s["stop"] = c - sp / 2, c + sp / 2
                else:
                    sp = max(0.0, min(v, 2 * min(c, self.fmax - c)))
                    s["start"], s["stop"] = c - sp / 2, c + sp / 2
                self._couple()
                return None

            # bandwidths
            if key == "BAND":
                if query:
                    return "%d" % round(s["rbw"])
                s["rbw"] = _snap(self._num(arg), RBW_LIST)
                s["rbw_auto"] = False
                self._couple()
                return None
            if key == "BAND:AUTO":
                if query:
                    return "1" if s["rbw_auto"] else "0"
                s["rbw_auto"] = self._bool(arg)
                self._couple()
                return None
            if key == "BAND:VID":
                if query:
                    return "%d" % round(s["vbw"])
                s["vbw"] = _snap(self._num(arg), VBW_LIST)
                s["vbw_auto"] = False
                self._couple()
                return None
            if key == "BAND:VID:AUTO":
                if query:
                    return "1" if s["vbw_auto"] else "0"
                s["vbw_auto"] = self._bool(arg)
                self._couple()
                return None
            if key == "DET":
                if query:
                    return {"QPE": "QPEAK"}.get(s["det"], s["det"])
                d = arg.strip().upper()
                d = {"NEGATIVE": "NEG", "NORMAL": "NORM", "POSITIVE": "POS", "SAMPLE": "SAMP",
                     "VAVERAGE": "VAV", "QPEAK": "QPE", "QPEA": "QPE"}.get(d, d)
                if d not in ("NEG", "NORM", "POS", "RMS", "SAMP", "VAV", "QPE"):
                    raise ValueError(arg)
                s["det"] = d
                return None

            # amplitude
            if key == "POW:ATT":
                if query:
                    return "%d" % s["att"]
                s["att"] = int(max(0, min(30, round(self._num(arg)))))
                s["att_auto"] = False
                return None
            if key == "POW:ATT:AUTO":
                if query:
                    return "1" if s["att_auto"] else "0"
                s["att_auto"] = self._bool(arg)
                self._couple()
                return None
            if key == "POW:GAIN":
                if query:
                    return "1" if s["preamp"] else "0"
                s["preamp"] = self._bool(arg)
                return None
            if key == "DISP:WIN:TRAC:Y:RLEV":
                if query:
                    return "%.6E" % s["ref"]
                s["ref"] = max(-100.0, min(20.0, self._num(arg)))
                self._couple()
                return None
            if key == "DISP:WIN:TRAC:Y:PDIV":
                if query:
                    return "%.6E" % s["pdiv"]
                s["pdiv"] = max(0.1, min(20.0, self._num(arg)))
                return None
            if key == "DISP:WIN:TRAC:Y:RLEV:OFFS":
                if query:
                    return "%.6E" % s["ref_offset"]
                s["ref_offset"] = self._num(arg)
                return None
            if key == "UNIT:POW":
                if query:
                    return s["unit"]
                u = arg.strip().upper()
                if u not in ("DBM", "DBMV", "DBUV", "V", "W"):
                    raise ValueError(arg)
                s["unit"] = u
                return None

            # sweep
            if key == "SWE:POIN":
                if query:
                    return "%d" % s["points"]
                s["points"] = int(max(101, min(3001, round(self._num(arg)))))
                return None
            if key == "SWE:TIME":
                if query:
                    return "%.6E" % s["swt"]
                s["swt"] = max(20e-6, min(7500.0, self._num(arg)))
                s["swt_auto"] = False
                return None
            if key == "SWE:TIME:AUTO":
                if query:
                    return "1" if s["swt_auto"] else "0"
                s["swt_auto"] = self._bool(arg)
                self._couple()
                return None
            if key == "INIT:CONT":
                if query:
                    return "1" if s["cont"] else "0"
                s["cont"] = self._bool(arg)
                return None
            if key == "INIT":
                # ignored in continuous sweep (Programming Guide); the new trace is ready after swt
                if not s["cont"]:
                    self.pending = self._compute_trace()
                    self.busy_until = time.monotonic() + self.SWT_SLEEP * (min(s["swt"], self.SWT_CAP) + 0.003)
                return None

            # trace
            if key == "FORM":
                if query:
                    return "ASCII" if s["fmt"] == "ASC" else "REAL,32"
                s["fmt"] = "ASC" if arg.strip().upper().startswith("ASC") else "REAL"
                return None
            if key == "TRAC:MODE":
                if query:
                    return s["trace_mode"]
                m = arg.strip().upper()
                s["trace_mode"] = {"WRITE": "WRIT", "MAXHOLD": "MAXH", "MINHOLD": "MINH", "BLANK": "BLANK",
                                   "VIDEOAVG": "VID", "POWERAVG": "POW"}.get(m, m[:4])
                return None
            if key == "TRAC:AVER:COUN":
                if query:
                    return "%d" % s["avg"]
                s["avg"] = int(max(1, min(1000, self._num(arg))))
                return None
            if key in ("TRAC:DATA", "TRAC") and query:
                tr = (arg.strip().upper() or "TRACE1")
                if tr not in ("TRACE1", "TRACE2", "TRACE3", "TRACE4"):
                    raise ValueError(arg)
                self._sweep_done()
                if s["cont"] or self.last_trace is None:
                    self.last_trace = self._compute_trace()
                tr = self.last_trace            # while a single sweep runs: still the previous trace
                if self.TRACE_MAX and len(tr) > self.TRACE_MAX:
                    # some firmware sends at most 601 points ("Up to 601 points can be sent")
                    idx = np.linspace(0, len(tr), self.TRACE_MAX + 1).astype(int)
                    tr = np.array([tr[a:b].max() for a, b in zip(idx[:-1], idx[1:])])
                data = ", ".join("%.6e" % v for v in tr)
                return "#9%09d%s" % (len(data), data)

            # tracking generator
            if key in ("OUTP", "SOUR:POW") and not MODELS[self.model]["tg"]:
                if query:
                    return "N/A"                # "a query returns N/A if the option isn't installed"
                raise KeyError(key)
            if key == "OUTP":
                if query:
                    return "1" if s["tg"] else "0"
                s["tg"] = self._bool(arg)
                return None
            if key == "SOUR:POW":
                if query:
                    return "%d" % s["tg_level"]
                s["tg_level"] = int(round(max(-40.0, min(0.0, self._num(arg)))))    # -40..0 dBm, integer
                return None
        except (ValueError, IndexError):
            self._err(-224, "Illegal parameter value")
            return "" if query else None
        except KeyError:
            pass
        self._err(-113, "Undefined header")
        return "" if query else None

    def read_raw_block(self, cmd):
        """Screen capture (:PRIVate:SNAP? BMP style): a synthetic 800x480 BMP of the trace."""
        if not cmd.upper().startswith(":PRIV"):
            raise RuntimeError("unsupported")
        w, h = 800, 480
        img = np.full((h, w, 3), 10, dtype=np.uint8)     # 10 = 0x0A: a real image is full of them
        img[:, :] = (10, 16, 16)                          # 0x0A bytes, as in a real image
        img[::48, :] = (70, 70, 70)
        img[:, ::80] = (70, 70, 70)
        tr = self.last_trace if self.last_trace is not None else self._compute_trace()
        ys = np.clip((self.s["ref"] - tr) / (10 * self.s["pdiv"]), 0, 1) * (h - 1)
        xs = np.linspace(0, w - 1, len(tr)).astype(int)
        img[ys.astype(int), xs] = (255, 255, 0)
        return _bmp(img)

    # ---------------------------------------------------------------- physics
    SWT_SLEEP = 1.0     # fraction of the (capped) sweep time really waited; tests set 0
    SWT_CAP = 0.15      # a simulated sweep lasts at most this long (s)
    TRACE_MAX = None    # set to 601 to send at most 601 points per trace

    def _sweep_done(self):
        """True when no single sweep is running; a finished one becomes the current trace."""
        if self.pending is not None and time.monotonic() >= self.busy_until:
            self.last_trace, self.pending = self.pending, None
        return self.pending is None

    def _psd_rects(self):
        """(f_lo, f_hi, density mW/Hz) for the wideband signals."""
        out = []
        t = time.monotonic() - self.t0
        for fc, p in self.FM:
            p2 = p + 1.5 * math.sin(t * 0.8 + fc / 3e6)
            out.append((fc - 100e3, fc + 100e3, 10 ** (p2 / 10) / 200e3))
        d = self.DTV
        s0 = 10 ** (d["p"] / 10) / d["bw"]
        s1 = s0 * 10 ** (d["shoulder_dbc"] / 10)
        out.append((d["fc"] - d["bw"] / 2, d["fc"] + d["bw"] / 2, s0))
        out.append((d["fc"] - d["bw"] / 2 - d["shoulder_bw"], d["fc"] - d["bw"] / 2, s1))
        out.append((d["fc"] + d["bw"] / 2, d["fc"] + d["bw"] / 2 + d["shoulder_bw"], s1))
        return out

    def _gsm_on(self, tt):
        g = self.GSM
        return (np.mod(tt, g["period"]) < g["burst"]).astype(np.float64)

    def _power_at(self, f, rbw, gsm_gate):
        """Power (mW) seen through a Gaussian RBW filter centred on each f (no noise)."""
        p = np.zeros_like(f)
        k = 4 * math.log(2) / rbw ** 2
        for fc, lvl in self.SIGNALS_CW:
            if abs(fc) < self.fmax * 1.2:
                p += 10 ** (lvl / 10) * np.exp(-k * (f - fc) ** 2)
        a = 2 * math.sqrt(math.log(2)) / rbw
        half = rbw * ENBW_FACTOR / 2
        for f1, f2, dens in self._psd_rects():
            sel = (f > f1 - 5 * rbw) & (f < f2 + 5 * rbw)
            if np.any(sel):
                p[sel] += dens * half * (_erf(a * (f2 - f[sel])) - _erf(a * (f1 - f[sel])))
        g = self.GSM
        dens = 10 ** (g["p"] / 10) / g["bw"]
        f1, f2 = g["fc"] - g["bw"] / 2, g["fc"] + g["bw"] / 2
        sel = (f > f1 - 5 * rbw) & (f < f2 + 5 * rbw)
        if np.any(sel):
            gate = gsm_gate[sel] if np.ndim(gsm_gate) else gsm_gate
            p[sel] += gate * dens * half * (_erf(a * (f2 - f[sel])) - _erf(a * (f1 - f[sel])))
        # local oscillator feedthrough at 0 Hz
        p += 10 ** (-25 / 10) * np.exp(-0.5 * (f / max(rbw, 50e3)) ** 2)
        return p

    def _compute_trace(self):
        s = self.s
        n = s["points"]
        rbw, vbw = s["rbw"], s["vbw"]
        dens_dbm_hz = (-152.0 if s["preamp"] else -135.0) + s["att"]
        noise_mw = 10 ** (dens_dbm_hz / 10) * rbw * ENBW_FACTOR
        k_vid = max(1.0, min(1000.0, rbw / vbw))
        if s["det"] in ("RMS", "VAV"):
            # an averaging detector sees about (dwell time per point x RBW) independent noise samples
            k_vid *= max(1.0, min(256.0, s["swt"] / n * rbw / 4))
        span = s["stop"] - s["start"]
        self.sweeps += 1
        if span <= 0:                                      # zero span: power vs time
            t = np.linspace(0, s["swt"], n) + (time.monotonic() - self.t0)
            f = np.full(n, s["start"])
            sig = self._power_at(f, rbw, self._gsm_on(t))
            sub = 4
            noise = noise_mw * self.rng.gamma(k_vid, 1 / k_vid, (sub, n))
            lin = sig[None, :] + noise
        else:
            binw = span / max(n - 1, 1)
            sub = int(max(1, min(32, math.ceil(binw / (rbw / 2)))))
            off = (np.arange(sub) + 0.5) / sub - 0.5
            f = np.linspace(s["start"], s["stop"], n)[None, :] + off[:, None] * binw
            gate = 1.0 if self.rng.random() < 0.7 else 0.0
            sig = self._power_at(f.ravel(), rbw, gate).reshape(f.shape)
            noise = noise_mw * self.rng.gamma(k_vid, 1 / k_vid, f.shape)
            lin = sig + noise
        det = s["det"]
        if det in ("POS", "NORM", "QPE"):
            out = lin.max(axis=0)
        elif det == "NEG":
            out = lin.min(axis=0)
        elif det == "SAMP":
            out = lin[sub // 2]
        elif det == "RMS":
            out = lin.mean(axis=0)
        else:                                              # VAV: average of the log values
            out = 10 ** (np.log10(lin).mean(axis=0))
        dbm = 10 * np.log10(out)
        return self._to_unit(dbm)

    def _to_unit(self, dbm):
        u = self.s["unit"]
        if u == "DBM":
            return dbm
        if u == "DBMV":
            return dbm + 46.9897
        if u == "DBUV":
            return dbm + 106.9897
        if u == "W":
            return 10 ** (dbm / 10) / 1000
        return np.sqrt(10 ** (dbm / 10) / 1000 * 50)


def _bmp(img):
    """Minimal 24-bit BMP writer (top-down rows)."""
    h, w, _ = img.shape
    row = w * 3
    pad = (4 - row % 4) % 4
    data = b"".join(img[y, :, ::-1].tobytes() + b"\0" * pad for y in range(h - 1, -1, -1))
    hdr = b"BM" + (54 + len(data)).to_bytes(4, "little") + b"\0\0\0\0" + (54).to_bytes(4, "little")
    dib = ((40).to_bytes(4, "little") + w.to_bytes(4, "little") + h.to_bytes(4, "little") +
           (1).to_bytes(2, "little") + (24).to_bytes(2, "little") + b"\0" * 24)
    return hdr + dib + data


class SimTransport:
    """Simulator behind the same interface as ScpiTransport."""

    def __init__(self, model="DSA815"):
        self.inst = SimInstrument(model)

    def set_timeout(self, ms):
        pass

    def write(self, cmd):
        self.inst.write(cmd)

    def query(self, cmd):
        return self.inst.query(cmd)

    def read_raw_block(self, cmd):
        return self.inst.read_raw_block(cmd)

    def close(self):
        pass


# ============================================================== worker
READBACK = [("start", ":SENSe:FREQuency:STARt?", float), ("stop", ":SENSe:FREQuency:STOP?", float),
            ("rbw", ":SENSe:BANDwidth:RESolution?", float), ("vbw", ":SENSe:BANDwidth:VIDeo?", float),
            ("att", ":SENSe:POWer:RF:ATTenuation?", float), ("swt", ":SENSe:SWEep:TIME?", float),
            ("det", ":SENSe:DETector:FUNCtion?", str), ("points", ":SENSe:SWEep:POINts?", int),
            ("preamp", ":SENSe:POWer:RF:GAIN:STATe?", int)]


class DeviceWorker(QThread):
    sweep_ready = pyqtSignal(object, object, float, object)  # x (Hz, or s in zero span), dBm, seconds, (start, stop, points) asked
    connected = pyqtSignal(str, str)                    # model, *IDN? reply
    disconnected = pyqtSignal(str)                      # reason
    reply = pyqtSignal(int, object)                     # token, result
    status = pyqtSignal(str)
    settings = pyqtSignal(object)                       # dict read back from the instrument

    def __init__(self, resource, model_pref="auto", sim_model="DSA815"):
        super().__init__()
        self.resource = resource
        self.model_pref = model_pref
        self.sim_model = sim_model
        self.q = queue.Queue()
        self.lock = threading.Lock()
        self.sweep = (0.0, 1.5e9, 601)          # start, stop, points (start == stop: zero span)
        self.applied = None
        self.running = True
        self.single = False
        self._stop = False
        self.model = "DSA815"
        self.actual = {}
        self.dirty = True
        self.resend = False

    # GUI thread ----------------------------------------------------------------------------
    def set_sweep(self, start, stop, points):
        with self.lock:
            self.sweep = (float(start), float(stop), int(points))

    def set_running(self, run):
        self.running = bool(run)

    def single_sweep(self):
        self.single = True

    def resend_sweep(self):
        """Send the frequency range and points again (after *RST or a new connection)."""
        self.resend = True

    def send(self, cmd, token=None):
        """Write a command (no reply), or a query when it contains '?' (reply = text)."""
        self.q.put(("cmd", cmd, token))

    def console(self, cmd, token):
        self.q.put(("console", cmd, token))

    def capture(self, token):
        self.q.put(("capture", None, token))

    def stop(self):
        self._stop = True

    # thread -------------------------------------------------------------------------------------
    def _apply_sweep(self, tr):
        with self.lock:
            s, e, n = self.sweep
        if (s, e, n) == self.applied and not self.resend:
            return self.applied
        if self.resend:
            self.resend = False
            self.applied = None
        if e - s <= 0:
            tr.write(":SENSe:FREQuency:SPAN 0")
            tr.write(":SENSe:FREQuency:CENTer %d" % round(s))
        else:
            if self.applied and self.applied[1] - self.applied[0] <= 0:
                tr.write(":SENSe:FREQuency:SPAN %d" % round(e - s))
            # order matters when the new range does not overlap the old one
            if self.applied and s > self.applied[1]:
                tr.write(":SENSe:FREQuency:STOP %d" % round(e))
                tr.write(":SENSe:FREQuency:STARt %d" % round(s))
            else:
                tr.write(":SENSe:FREQuency:STARt %d" % round(s))
                tr.write(":SENSe:FREQuency:STOP %d" % round(e))
        tr.write(":SENSe:SWEep:POINts %d" % n)
        self.applied = (s, e, n)
        self.dirty = True
        return self.applied

    @staticmethod
    def _has_tg(tr):
        try:
            float(tr.query(":SOURce:POWer:LEVel:IMMediate:AMPLitude?"))
            return True
        except Exception:
            pass
        try:
            tr.query(":SYSTem:ERRor?")          # clear a possible error of the query above
        except Exception:
            pass
        return False

    def _wait_sweep(self, tr, asked, t0):
        """Wait for the end of the sweep started by :INITiate:IMMediate.
        On the DSA800 *OPC? does not block: it answers 0 while the sweep runs, 1 when done.
        Returns False when waiting is pointless (new setting, hold, stop): the sweep is
        restarted by the next :INITiate anyway."""
        swt = float(self.actual.get("swt") or 0.1)
        deadline = t0 + 1.5 * swt + 10.0
        poll = min(0.05, max(0.005, swt / 20.0))
        while True:
            if tr.query("*OPC?").strip().startswith("1"):
                return True
            now = time.perf_counter()
            if self._stop:
                return False
            if now - t0 > 0.2:
                with self.lock:
                    changed = self.sweep != asked
                if changed or not self.q.empty() or not (self.running or self.single):
                    return False
            if now > deadline:
                raise TimeoutError("sweep not finished after %.1f s (sweep time %.3g s)" % (now - t0, swt))
            time.sleep(poll)

    def _readback(self, tr):
        out = {}
        for key, cmd, conv in READBACK:
            try:
                txt = tr.query(cmd)
                out[key] = conv(float(txt)) if conv in (int, float) else txt.strip().upper()
            except Exception:
                pass
        self.actual = out
        out = dict(out, asked=self.applied)       # which requested sweep these values belong to
        swt = out.get("swt", 1.0)
        tr.set_timeout(5000 + 1000 * min(swt, 60))   # *OPC? is polled, so no query waits a whole sweep
        self.dirty = False
        self.settings.emit(dict(out))

    def run(self):
        tr = None
        try:
            if self.resource == SIM_PORT:
                tr = SimTransport(self.sim_model if self.model_pref == "auto" else self.model_pref)
            else:
                tr = ScpiTransport(self.resource)
            idn = tr.query("*IDN?")
            parts = [p.strip() for p in idn.split(",")]
            model = parts[1].upper() if len(parts) > 1 else ""
            if self.model_pref in MODELS:
                self.model = self.model_pref
            elif model in MODELS:
                self.model = model
                # a "-TG" unit may answer *IDN? with the plain model name: ask the generator its
                # level; without TG the query answers "N/A" (Programming Guide)
                if model + "-TG" in MODELS and not model.endswith("-TG") and self._has_tg(tr):
                    self.model = model + "-TG"
            else:
                self.model = "DSA815"
            for c in ("*CLS", ":FORMat:TRACe:DATA ASCii", ":UNIT:POWer DBM", ":TRACe1:MODE WRITe",
                      ":INITiate:CONTinuous OFF"):
                tr.write(c)
            self.connected.emit(self.model, idn)
        except Exception as e:
            if tr:
                tr.close()
            self.disconnected.emit("Connect failed: %s" % e)
            return

        reason = "Disconnected"
        errors = 0
        try:
            while not self._stop:
                try:
                    while True:
                        kind, arg, token = self.q.get_nowait()
                        r = None
                        try:
                            if kind == "cmd":
                                if "?" in arg:
                                    r = tr.query(arg)
                                else:
                                    tr.write(arg)
                                    self.dirty = True
                            elif kind == "console":
                                if "?" in arg:
                                    r = tr.query(arg)
                                else:
                                    tr.write(arg)
                                    self.dirty = True
                                    r = "OK   (:SYSTem:ERRor? -> %s)" % tr.query(":SYSTem:ERRor?")
                            elif kind == "capture":
                                r = tr.read_raw_block(":PRIVate:SNAP? BMP")
                        except Exception as ex:
                            r = ex if kind == "capture" else "Error: %s" % ex
                        if token is not None:
                            self.reply.emit(token, r)
                except queue.Empty:
                    pass

                if self.running or self.single:
                    asked = self._apply_sweep(tr)
                    if self.dirty:
                        self._readback(tr)
                    t0 = time.perf_counter()
                    try:
                        tr.write(":INITiate:IMMediate")
                        if not self._wait_sweep(tr, asked, t0):
                            continue
                        vals = parse_block_values(tr.query(":TRACe:DATA? TRACE1"))
                        if len(vals) < 2:
                            raise ValueError("empty trace")
                        errors = 0
                    except Exception as ex:
                        errors += 1
                        self.status.emit("Sweep error: %s" % ex)
                        if errors > 5:
                            raise
                        time.sleep(0.2)
                        self.dirty = True
                        continue
                    dt = time.perf_counter() - t0
                    self.single = False
                    s, e, n = asked
                    a = self.actual
                    if e - s <= 0:
                        xs = np.linspace(0.0, a.get("swt", 0.1), len(vals))
                    else:
                        xs = np.linspace(a.get("start", s), a.get("stop", e), len(vals))
                    self.sweep_ready.emit(xs, vals, dt, (s, e, n))
                else:
                    time.sleep(0.02)
        except Exception as e:
            reason = "Connection lost: %s" % e
        finally:
            try:
                tr.write(":INITiate:CONTinuous ON")
            except Exception:
                pass
            tr.close()
        self.disconnected.emit(reason)
