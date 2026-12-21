"""
Rigol DSA815 Front Panel - a bench-analyzer style remote control for the Rigol DSA800 series
(DSA815, DSA815-TG, DSA832, DSA875) over USB or LAN (SCPI through VISA).

Same front panel as the tinySA panel. The analyzer does the sweeps (RBW, VBW, detector,
attenuation, preamplifier, sweep time are set on the instrument); the app does the trace modes,
markers, peak table, waterfall and the Meas / Meas Setup measurements (T-Power, ACP, Chan Pwr,
OBW, EBW, C/N, Harmo Dist, TOI), so they also work without the AMK option.

Run:  python dsa_panel.py                      (first Rigol VISA instrument found)
      python dsa_panel.py --sim                (built-in simulator, no hardware)
      python dsa_panel.py --resource 192.168.1.50
      python dsa_panel.py --resource "USB0::0x1AB1::0x0960::DSA8A123456789::INSTR"
"""
import argparse
import csv
import datetime
from html import escape
import math
import os
import sys

import numpy as np
import pyqtgraph as pg
from PyQt6.QtCore import Qt, QTimer, QSettings
from PyQt6.QtGui import QFont, QImage, QPixmap
from PyQt6.QtWidgets import (QApplication, QMainWindow, QWidget, QFrame, QLabel,
                             QHBoxLayout, QVBoxLayout, QGridLayout, QGroupBox,
                             QComboBox, QFileDialog, QMessageBox, QInputDialog,
                             QDialog, QPlainTextEdit, QPushButton, QSizePolicy)

import meas
from dsa_device import (DeviceWorker, list_resources, resource_from_text, MODELS, SIM_PORT,
                        RBW_LIST, VBW_LIST, DETECTORS)
from widgets import PanelButton, Knob, PowerButton, Connector, ClickFrame, SplitHandle

APP_NAME = "Rigol DSA815 Front Panel"
SLOTS = 7          # softkeys per menu page
TRACE_COLOR = "#f2e53d"
MEAS_NAMES = {"TPOW": "T-Power", "ACP": "ACP", "CHP": "Chan Pwr", "OBW": "OBW", "EBW": "EBW",
              "CN": "C/N Ratio", "HARM": "Harmo Dist", "TOI": "TOI"}
DET_ORDER = ["POS", "SAMP", "RMS", "NEG", "NORM", "VAV"]
MEAS_DEFAULTS = dict(chp_bw=2e6, chp_span=3e6, acp_main=2e6, acp_adj=2e6, acp_spacing=2e6,
                     obw_pct=99.0, ebw_x=10.0, cn_cbw=2e6, cn_off=2e6, cn_nbw=2e6,
                     harm_n=10, tp_kind="RMS", tp_start=0.0, tp_stop=None, meas_avg=False)


# ---------------------------------------------------------------- helpers
def fmt_freq(f, digits=6):
    a = abs(f)
    if a >= 1e9:
        return "%.*f GHz" % (digits, f / 1e9)
    if a >= 1e6:
        return "%.*f MHz" % (digits, f / 1e6)
    if a >= 1e3:
        return "%.*f kHz" % (max(digits - 3, 0), f / 1e3)
    return "%.0f Hz" % f


def fmt_bw(hz):
    if hz is None:
        return "Auto"
    if hz >= 1e6:
        return "%g MHz" % (hz / 1e6)
    if hz >= 1e3:
        return "%g kHz" % (hz / 1e3)
    return "%g Hz" % hz


def fmt_time(t, digits=4):
    a = abs(t)
    if a >= 1:
        return "%.*g s" % (digits, t)
    if a >= 1e-3:
        return "%.*g ms" % (digits, t * 1e3)
    return "%.*g us" % (digits, t * 1e6)


def step125(v, up):
    """Next value in a 1-2-5 sequence."""
    v = max(v, 1e-12)
    e = 10 ** math.floor(math.log10(v) + 1e-9)
    m = v / e
    seq = [1, 2, 5, 10]
    if up:
        nxt = next(s for s in seq if s > m * (1 + 1e-9))
        return nxt * e
    prv = [s for s in [0.5, 1, 2, 5] if s < m * (1 - 1e-9)][-1]
    return prv * e


class Param:
    """An editable instrument parameter (knob, arrows, keypad)."""
    FREQ_UNITS = [("GHz", 1e9), ("MHz", 1e6), ("kHz", 1e3), ("Hz", 1)]
    TIME_UNITS = [("s", 1), ("ms", 1e-3), ("us", 1e-6)]

    def __init__(self, name, get, set_, fmt, fine, coarse=None, units=None, default_unit=None):
        self.name = name
        self.get = get
        self.set = set_
        self.fmt = fmt
        self.fine = fine            # fine(steps)
        self.coarse = coarse or (lambda up: fine(10 if up else -10))
        self.units = units or [("Enter", 1)]
        self.default_unit = default_unit if default_unit is not None else self.units[0][1]


class MI:
    """Menu item. kind: action | param | toggle | menu."""

    def __init__(self, label, kind="action", press=None, value=None, param=None, menu=None):
        self.label = label
        self.kind = kind
        self.press = press
        self.value = value
        self.param = param
        self.menu = menu


class Marker:
    def __init__(self):
        self.on = False
        self.idx = 0
        self.delta = False


# ---------------------------------------------------------------- stylesheet
QSS = """
QMainWindow, #bezel { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #f3f4f6, stop:1 #dfe2e6); }
#brand { background:#f5c400; color:#1a1a1a; font: bold 17pt "Segoe UI"; padding:0px 10px; border-radius:3px; }
#model { color:#2b3340; font: 16pt "Segoe UI"; }
#tag   { color:#2b3340; font: 11pt "Segoe UI"; }
#tagi  { color:#2b3340; font: italic bold 13pt "Segoe UI"; }
#screenBezel { background: qlineargradient(x1:0,y1:0,x2:1,y2:1, stop:0 #e8eaee, stop:1 #c9ced5);
               border:1px solid #a7adb6; border-radius:14px; }
#screen { background:#000; border:3px solid #2a2d33; border-radius:4px; }
#screen QLabel { color:#e8e8e8; font: 9pt "Segoe UI"; }
#hdrLogo { color:#f5c400; font: bold italic 12pt "Segoe UI"; }
#pill { color:#4cd964; border:1px solid #4cd964; border-radius:3px; padding:0 4px; font: 8pt "Segoe UI"; }
#statusCol { background:#101010; border-right:1px solid #333; }
#statusItem { color:#7fbf7f; font: 7pt "Segoe UI"; }
#menuCol { background:#151515; border-left:1px solid #333; }
#menuTitle { background:#2c2c2c; color:white; font: bold 10pt "Segoe UI"; border-bottom:1px solid #444; }
#slot { background:#1d1d1d; border-bottom:1px solid #3a3a3a; }
#slot[active="true"] { background:#16457e; }
#slotLabel { color:white; font: bold 9pt "Segoe UI"; }
#slotValue { color:#d8d8d8; font: 9pt "Segoe UI"; }
#pageLbl { color:#bbb; font: 9pt "Segoe UI"; }
#tableHdr { background:#0f3d73; color:white; font: bold 9pt "Segoe UI"; padding-left:60px; }
#bigMarker { color:white; font: 15pt "Segoe UI"; background: transparent; }
#entryBox { color:white; background: rgba(20,60,120,210); border:1px solid #4a8be0; font: 11pt "Segoe UI"; padding:4px 8px; }
#msgBox { color:#ffd166; background: rgba(0,0,0,170); font: 9pt "Segoe UI"; padding:2px 6px; }

#ctrlPanel { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #e3e9f1, stop:1 #d3dce8);
             border:1px solid #a9b9d0; border-radius:16px; }
QGroupBox { border:2px solid #a9bad2; border-radius:10px; margin-top:13px; padding:12px 6px 6px 6px;
            background:#e4eaf2; }
QGroupBox::title { subcontrol-origin: margin; subcontrol-position: top center; padding:0 12px;
                   color:#7189ad; font: 10pt "Segoe UI"; background:#e4eaf2;
                   border:2px solid #a9bad2; border-bottom:none; border-top-left-radius:8px; border-top-right-radius:8px; }

QPushButton#key { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #ffffff, stop:1 #d6dbe2);
    border:1px solid #8995a6; border-radius:13px; color:#1e2530; font: 8.5pt "Segoe UI";
    min-height:36px; min-width:58px; padding:0 3px; }
QPushButton#key:hover, QPushButton#soft:hover, QPushButton#keyDark:hover, QPushButton#arrow:hover { border:2px solid #3b7ddd; }
QPushButton#key:pressed, QPushButton#soft:pressed { background:#bfc7d2; }
QPushButton#key:checked { border:2px solid #2f7de1; background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #ffffff, stop:1 #c9dcf5); }
QPushButton#keyDark { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #78879b, stop:1 #4b586b);
    color:white; font: bold 11pt "Segoe UI"; border:1px solid #3d4757; border-radius:9px; min-height:44px; min-width:78px; }
QPushButton#keyDark:checked { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #5c8fd6, stop:1 #2f5fa3); }
QPushButton#keyDark:pressed { background:#3d4757; }
QPushButton#keyGreen { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #b8f0b8, stop:1 #5cbf5c);
    color:white; font: bold 10pt "Segoe UI"; border:1px solid #4a9a4a; border-radius:10px; min-height:84px; min-width:44px; }
QPushButton#keyGreen:pressed { background:#4a9a4a; }
QPushButton#side { background: qlineargradient(x1:0,y1:0,x2:1,y2:0, stop:0 #ffffff, stop:1 #d6dbe2);
    border:1px solid #8995a6; border-radius:10px; color:#1e2530; font: 9pt "Segoe UI"; min-height:60px; min-width:44px; }
QPushButton#soft { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #f5f7f9, stop:1 #c9d0d9);
    border:1px solid #8a94a3; border-radius:9px; color:#333; font: 13pt "Segoe UI"; min-width:64px; }
QPushButton#arrow { background: qlineargradient(x1:0,y1:0,x2:0,y2:1, stop:0 #7d95b7, stop:1 #4e6a92);
    border:1px solid #3e5577; border-radius:6px; color:white; font: bold 14pt "Segoe UI"; min-height:34px; min-width:62px; }
QPushButton#arrow:pressed { background:#3e5577; }
QComboBox { background:white; border:1px solid #8995a6; border-radius:4px; padding:2px 6px; font: 9pt "Segoe UI"; min-width:120px; }
#portLbl { color:#3c4a5e; font: 8pt "Segoe UI"; }
#hint { color:#5e6f88; font: 8pt "Segoe UI"; }
"""


# ======================================================================
class FrontPanel(QMainWindow):
    def __init__(self, args):
        super().__init__()
        self.args = args
        self.setWindowTitle(APP_NAME)
        self.worker = None
        self.model = args.model if args.model in MODELS else "DSA815"

        # instrument state: what the panel asks for (None = Auto); self.act = read back
        self.start, self.stop, self.points = 0.0, MODELS[self.model]["fmax"], 601
        self.zero_span = False
        self.zs_center = 100e6
        self.last_span = None
        self.ref, self.div, self.ref_offset = 0.0, 10.0, 0.0
        self.rbw = None
        self.vbw = None
        self.att = None
        self.preamp = False
        self.det = "POS"
        self.swt = None
        self.act = {}
        self.trace_mode = "Clear Write"
        self.avg_n = 8
        self.avg_count = 0
        self.running = True
        self.markers = [Marker() for _ in range(4)]
        self.mk = 0
        self.cont_peak = False
        self.peak_table = False
        self.peak_sort = "Freq"
        self.peak_thresh = -90.0
        self.peak_excursion = 6.0
        self.waterfall_on = False
        self.wf_rows = 150
        self.wf = None
        self.ref_trace = None
        self.ref_trace_on = False
        self.tg_on = False
        self.tg_level = -20.0
        self.freqs = None           # x values of the trace: Hz, or seconds in zero span
        self.freqs_is_time = False
        self.trace = None
        self.live = None
        self.swt_loop = 0.0
        self.sweep_count = 0

        # Meas / Meas Setup
        self.meas = None
        self.meas_res = None
        self.harm_f0 = None
        self.mp = dict(MEAS_DEFAULTS)

        # UI state -------------------------------------------------------
        self.menu_stack = ["FREQ"]
        self.menu_page = 0
        self.active = None
        self.entry = None
        self.tokens = {}
        self.next_token = 1

        self.menus = self.build_menus()
        self.build_ui()
        # explicit minimum: the content can no longer force the window to be wider than
        # the screen, so the maximized window always fits it exactly
        self.setMinimumSize(800, 600)
        self.apply_model()
        self.update_axes()
        self.render_menu()
        self.update_info()

        self.clock = QTimer(self)
        self.clock.timeout.connect(self.tick)
        self.clock.start(1000)
        self.tick()

        self.refresh_ports(scan=not args.sim)
        if args.sim:
            self.port_combo.setCurrentText(SIM_PORT)
            QTimer.singleShot(100, self.connect_device)
        elif args.resource:
            res = resource_from_text(args.resource)
            i = self.port_combo.findData(res)
            if i < 0:
                self.port_combo.insertItem(0, res, res)
                i = 0
            self.port_combo.setCurrentIndex(i)
            QTimer.singleShot(100, self.connect_device)
        elif self._found_rigol:
            QTimer.singleShot(300, self.connect_device)
        elif self.last_resource():
            # the instrument used last time (e.g. its IP address): try it again
            res = self.last_resource()
            self.port_combo.insertItem(0, res, res)
            self.port_combo.setCurrentIndex(0)
            QTimer.singleShot(300, self.connect_device)
        else:
            self.flash("No Rigol found - type its IP or VISA address (or choose Simulator) and press the power key")

    # ================================================================ UI
    def build_ui(self):
        root = QWidget()
        root.setObjectName("bezel")
        self.setCentralWidget(root)
        # Two panes side by side, separated by a clickable, camouflaged rail (blue ▶ / ◀ arrow).
        # The cut runs through the screen, between the trace area and the menu column:
        #   left_pane  : brand strip + side keys + trace screen (status, plot, table) + power/port
        #   right_pane : hint + menu column + softkeys + control panel + connectors
        # Margins / spacings reproduce the former single-window layout. The cut costs 16 px
        # (two 3 px screen borders + two 1 px bezel borders + the 8 px rail); they are taken
        # from the menu column (118 -> 102 px), so the trace area keeps its exact width (the
        # window keeps its minimum width) and the softkeys, control panel, tops and bottoms
        # stay exactly where they were.
        outer = QHBoxLayout(root)
        outer.setContentsMargins(18, 10, 18, 10)
        outer.setSpacing(0)

        self.left_pane = QWidget()
        lp = QVBoxLayout(self.left_pane)
        lp.setContentsMargins(0, 0, 0, 0)
        lp.setSpacing(6)                  # old gap brand strip -> screen
        outer.addWidget(self.left_pane, 1)

        # --- brand strip
        self.top_row = QWidget()
        top = QHBoxLayout(self.top_row)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(6)                 # old value (inherited from the old outer layout)
        brand = QLabel("RIGOL")
        brand.setObjectName("brand")
        self.model_lbl = QLabel("DSA815")
        self.model_lbl.setObjectName("model")
        tag = QLabel("   Spectrum Analyzer   ")
        tag.setObjectName("tag")
        self.range_lbl = QLabel("9 kHz - 1.5 GHz")
        self.range_lbl.setObjectName("tagi")
        for w in (brand, self.model_lbl, tag, self.range_lbl):
            top.addWidget(w)
        top.addStretch(1)
        lp.addWidget(self.top_row)

        main = QHBoxLayout()
        main.setSpacing(10)               # side keys <-> screen, unchanged
        lp.addLayout(main, 1)

        # --- left side keys
        left = QVBoxLayout()
        left.addSpacing(70)
        b = PanelButton("P\nr\ne\ns\ne\nt", "keyGreen")
        b.clicked.connect(self.preset)
        left.addWidget(b)
        left.addSpacing(14)
        b = PanelButton("S\nn\na\np", "side")
        b.setToolTip("Save screenshot")
        b.clicked.connect(self.save_window_png)
        left.addWidget(b)
        left.addSpacing(8)
        b = PanelButton("H\ne\nl\np", "side")
        b.clicked.connect(self.show_help)
        left.addWidget(b)
        left.addStretch(1)
        main.addLayout(left)

        # --- trace screen (left half of the bezel) + bottom (power, port)
        mid = QVBoxLayout()
        sb = QFrame()
        sb.setObjectName("screenBezel")
        sbl = QHBoxLayout(sb)
        sbl.setContentsMargins(14, 14, 0, 14)   # 0 on the cut side
        sbl.addWidget(self.build_screen(), 1)
        mid.addWidget(sb, 1)

        bot = QHBoxLayout()
        self._bot_layout = bot
        bot.setContentsMargins(20, 6, 0, 0)
        self.power = PowerButton()
        self.power.clicked.connect(self.toggle_connect)
        bot.addWidget(self.power)
        bot.addSpacing(16)
        col = QVBoxLayout()
        l = QLabel("Instrument: VISA address or IP")
        l.setObjectName("portLbl")
        col.addWidget(l)
        self.port_combo = QComboBox()
        self.port_combo.setEditable(True)            # an IP or a VISA string can be typed
        self.port_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self.port_combo.setMinimumWidth(260)
        self.port_combo.setFocusPolicy(Qt.FocusPolicy.ClickFocus)
        self.port_combo.lineEdit().returnPressed.connect(self.connect_device)   # Enter = connect
        col.addWidget(self.port_combo)
        bot.addLayout(col)
        rb = PanelButton("⟳", "key", w=40)
        rb.setToolTip("Rescan VISA instruments (USB / LAN)")
        rb.clicked.connect(lambda: self.refresh_ports())
        bot.addWidget(rb)
        bot.addSpacing(10)
        col = QVBoxLayout()
        l = QLabel("Model")
        l.setObjectName("portLbl")
        col.addWidget(l)
        self.model_combo = QComboBox()
        self.model_combo.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.model_combo.addItems(["Auto detect"] + list(MODELS))
        col.addWidget(self.model_combo)
        bot.addLayout(col)
        bot.addStretch(1)
        mid.addLayout(bot)
        main.addLayout(mid, 1)

        # --- divider: 8 px rail, black where it touches the screen, with a blue arrow,
        #     click = fold / unfold the right pane
        self.split_handle = SplitHandle(width=8)
        self.split_handle.clicked.connect(self.toggle_control_panel)
        outer.addWidget(self.split_handle)

        # --- right pane: menu column + softkeys (right half of the bezel) + control panel
        self.right_pane = QWidget()
        right = QVBoxLayout(self.right_pane)
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(6)               # hint -> panels = brand strip -> screen
        self.hint_lbl = QLabel("Hover the knob and use the mouse wheel  |  type numbers on the keyboard  |  click the trace to place a marker")
        self.hint_lbl.setObjectName("hint")
        self.hint_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.hint_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)  # never widens the pane
        right.addWidget(self.hint_lbl)

        row = QHBoxLayout()
        row.setSpacing(10)                # bezel <-> control panel, as before
        right.addLayout(row, 1)

        mcol = QVBoxLayout()
        mcol.setSpacing(10)               # same as "mid" on the left: bezel -> bottom row
        sb2 = QFrame()
        sb2.setObjectName("screenBezel")  # same QSS as the left half
        sbl2 = QHBoxLayout(sb2)
        sbl2.setContentsMargins(0, 14, 10, 14)  # 0 on the cut side
        sbl2.setSpacing(12)               # menu column <-> softkeys, as before
        sbl2.addWidget(self.build_menu_screen())
        sbl2.addLayout(self.build_softkeys())
        mcol.addWidget(sb2, 1)
        self.bot_pad = QWidget()          # empty, same height as the power/port row on the left
        mcol.addWidget(self.bot_pad)
        row.addLayout(mcol)

        rc = QVBoxLayout()
        rc.setSpacing(10)                 # old column spacing (inherited from "main"), also used by conns
        rc.addWidget(self.build_control_panel())
        conns = QHBoxLayout()
        conns.addStretch(1)
        conns.addWidget(Connector("GEN OUTPUT 50Ω", "Max 50 V DC  (TG models)"))
        conns.addSpacing(30)
        conns.addWidget(Connector("RF INPUT 50Ω", "Max +20 dBm, 50 V DC"))
        rc.addLayout(conns)
        row.addLayout(rc)
        outer.addWidget(self.right_pane)

        root.ensurePolished()
        self._sync_pane_rows()

    def _sync_pane_rows(self):
        """Keep both panes on the same horizontal lines:
        - header rows get the height of the tallest one (as the old single row did),
        - the empty pad under the right bezel gets the height of the power/port row,
        so both halves of the bezel start and end on the same line."""
        h = max(self.top_row.sizeHint().height(), self.hint_lbl.sizeHint().height())
        self.top_row.setFixedHeight(h)
        self.hint_lbl.setFixedHeight(h)
        self.bot_pad.setFixedHeight(self._bot_layout.sizeHint().height())

    def showEvent(self, e):
        super().showEvent(e)
        self._sync_pane_rows()            # fonts from the stylesheet are applied for sure here

    def toggle_control_panel(self):
        """Click on the divider: fold the right pane (menu column, softkeys, control panel);
        the trace screen then fills the window and the rail goes to the right edge.
        Click again: back to the initial layout."""
        collapse = not self.right_pane.isHidden()
        self.right_pane.setHidden(collapse)
        self.split_handle.set_collapsed(collapse)
        QTimer.singleShot(0, self.keep_full_screen)   # once the new layout is applied

    def keep_full_screen(self):
        """The window always fills the screen: maximized (title bar, close button and
        taskbar stay visible). Called at start-up and after each click on the divider."""
        if not self.isMaximized():
            self.showMaximized()

    # ---------------------------------------------------------------- screen
    def build_screen(self):
        scr = QFrame()
        scr.setObjectName("screen")
        h = QHBoxLayout(scr)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        # status column
        sc = QFrame()
        sc.setObjectName("statusCol")
        sc.setFixedWidth(52)
        scl = QVBoxLayout(sc)
        scl.setContentsMargins(2, 26, 2, 4)
        scl.setSpacing(10)
        self.status_items = {}
        for key in ("TRC", "SWP", "ATT", "RBW", "DET", "PRE", "MEAS"):
            l = QLabel()
            l.setObjectName("statusItem")
            l.setAlignment(Qt.AlignmentFlag.AlignCenter)
            scl.addWidget(l)
            self.status_items[key] = l
        scl.addStretch(1)
        h.addWidget(sc)

        # centre
        cv = QVBoxLayout()
        cv.setContentsMargins(4, 2, 4, 2)
        cv.setSpacing(1)
        hdr = QHBoxLayout()
        lg = QLabel("RIGOL")
        lg.setObjectName("hdrLogo")
        hdr.addWidget(lg)
        hdr.addStretch(1)
        self.clock_lbl = QLabel()
        hdr.addWidget(self.clock_lbl)
        hdr.addStretch(1)
        self.pill = QLabel("Offline")
        self.pill.setObjectName("pill")
        hdr.addWidget(self.pill)
        cv.addLayout(hdr)

        ph = QHBoxLayout()
        self.ref_lbl = QLabel()
        self.mkr_hdr = QLabel()
        ph.addWidget(self.ref_lbl)
        ph.addStretch(1)
        ph.addWidget(self.mkr_hdr)
        cv.addLayout(ph)

        pg.setConfigOptions(antialias=False, foreground="#d0d0d0")
        self.plot = pg.PlotWidget(background="#000000")
        self.plot.setMenuEnabled(False)
        self.plot.setMouseEnabled(False, False)
        self.plot.hideButtons()
        pi = self.plot.getPlotItem()
        pi.hideAxis("bottom")
        ax = pi.getAxis("left")
        ax.setWidth(40)
        ax.setStyle(tickLength=0)
        ax.setTickFont(QFont("Segoe UI", 8))
        gpen = pg.mkPen((95, 95, 95), width=1, style=Qt.PenStyle.DashLine)
        self.vgrid = [pg.InfiniteLine(angle=90, pen=gpen, movable=False) for _ in range(11)]
        self.hgrid = [pg.InfiniteLine(angle=0, pen=gpen, movable=False) for _ in range(11)]
        for ln in self.vgrid + self.hgrid:
            self.plot.addItem(ln)
        self.ref_curve = pg.PlotDataItem(pen=pg.mkPen("#3fc8ff", width=1))
        self.plot.addItem(self.ref_curve)
        self.curve = pg.PlotDataItem(pen=pg.mkPen(TRACE_COLOR, width=1))
        self.plot.addItem(self.curve)
        self.mk_scatter = pg.ScatterPlotItem(symbol="t", size=9, pen=pg.mkPen("w"), brush=pg.mkBrush("w"))
        self.plot.addItem(self.mk_scatter)
        self.mk_text = [pg.TextItem("", color="w", anchor=(0.5, 1.6)) for _ in range(4)]
        for t in self.mk_text:
            self.plot.addItem(t)
        self.pk_text = []
        # Meas overlay: channel bands, edge lines, harmonic / tone diamonds
        self.meas_regions = []
        for _ in range(3):
            r = pg.LinearRegionItem(values=(0, 1), movable=False, brush=pg.mkBrush(60, 140, 255, 70),
                                    pen=pg.mkPen((90, 170, 255), width=1))
            r.setZValue(-5)
            r.hide()
            self.plot.addItem(r)
            self.meas_regions.append(r)
        self.meas_lines = []
        for _ in range(4):
            ln = pg.InfiniteLine(angle=90, movable=False,
                                 pen=pg.mkPen("#ff9f43", width=1, style=Qt.PenStyle.DashLine))
            ln.hide()
            self.plot.addItem(ln)
            self.meas_lines.append(ln)
        self.meas_pts = pg.ScatterPlotItem(symbol="d", size=10, pen=pg.mkPen("#ff9f43"),
                                           brush=pg.mkBrush("#ff9f43"))
        self.plot.addItem(self.meas_pts)
        self.plot.scene().sigMouseClicked.connect(self.plot_clicked)

        self.big_mk = QLabel(self.plot)
        self.big_mk.setObjectName("bigMarker")
        self.big_mk.move(70, 18)
        self.entry_box = QLabel(self.plot)
        self.entry_box.setObjectName("entryBox")
        self.entry_box.move(70, 105)
        self.entry_box.hide()
        self.msg = QLabel(self.plot)
        self.msg.setObjectName("msgBox")
        self.msg.move(46, 2)
        self.msg.hide()
        self.msg_timer = QTimer(self)
        self.msg_timer.setSingleShot(True)
        self.msg_timer.timeout.connect(self.msg.hide)
        cv.addWidget(self.plot, 1)

        # waterfall
        self.wf_plot = pg.PlotWidget(background="#000000")
        self.wf_plot.setMenuEnabled(False)
        self.wf_plot.setMouseEnabled(False, False)
        self.wf_plot.hideButtons()
        self.wf_plot.hideAxis("bottom")
        self.wf_plot.getAxis("left").setWidth(40)
        self.wf_plot.getAxis("left").setStyle(showValues=False, tickLength=0)
        self.wf_img = pg.ImageItem()
        cmap = pg.ColorMap([0, .25, .5, .75, 1],
                           [(0, 0, 0), (0, 0, 140), (0, 180, 220), (250, 230, 40), (255, 40, 20)])
        self.wf_img.setLookupTable(cmap.getLookupTable(0, 1, 256))
        self.wf_plot.addItem(self.wf_img)
        self.wf_plot.setFixedHeight(130)
        self.wf_plot.hide()
        cv.addWidget(self.wf_plot)

        # info lines
        info = QGridLayout()
        info.setContentsMargins(40, 0, 6, 0)
        info.setHorizontalSpacing(10)
        info.setVerticalSpacing(0)
        self.i_center = QLabel()
        self.i_span = QLabel()
        self.i_rbw = QLabel()
        self.i_pts = QLabel()
        self.i_swt = QLabel()
        info.addWidget(self.i_center, 0, 0)
        info.addWidget(self.i_span, 0, 2, Qt.AlignmentFlag.AlignRight)
        info.addWidget(self.i_rbw, 1, 0)
        info.addWidget(self.i_pts, 1, 1)
        info.addWidget(self.i_swt, 1, 2, Qt.AlignmentFlag.AlignRight)
        cv.addLayout(info)

        # peak table
        self.tbl_hdr = QLabel("Peak Table")
        self.tbl_hdr.setObjectName("tableHdr")
        self.tbl = QLabel()
        self.tbl.setTextFormat(Qt.TextFormat.RichText)
        self.tbl.setFixedHeight(118)
        self.tbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        # the peak table follows the screen width (100 % wide, see the table builder)
        # and never imposes its own: showing it must not widen the window
        self.tbl.setWordWrap(True)
        self.tbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.tbl_hdr.hide()
        self.tbl.hide()
        cv.addWidget(self.tbl_hdr)
        cv.addWidget(self.tbl)

        # Meas results (same look as the peak table)
        self.meas_hdr = QLabel("Measurement")
        self.meas_hdr.setObjectName("tableHdr")
        self.meas_tbl = QLabel()
        self.meas_tbl.setTextFormat(Qt.TextFormat.RichText)
        self.meas_tbl.setFixedHeight(118)
        self.meas_tbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.meas_tbl.setWordWrap(True)
        self.meas_tbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.meas_hdr.hide()
        self.meas_tbl.hide()
        cv.addWidget(self.meas_hdr)
        cv.addWidget(self.meas_tbl)
        h.addLayout(cv, 1)
        return scr

    def build_menu_screen(self):
        """On-screen menu column, in its own black #screen frame (same QSS as the
        trace screen) so it can live on the right-hand side of the divider."""
        scr = QFrame()
        scr.setObjectName("screen")
        h = QHBoxLayout(scr)
        h.setContentsMargins(0, 0, 0, 0)
        h.setSpacing(0)

        # on-screen menu column (102 px: it lends 16 px to the divider, see build_ui;
        # the longest value, e.g. "108.000000 MHz", still fits)
        mc = QFrame()
        mc.setObjectName("menuCol")
        mc.setFixedWidth(102)
        ml = QVBoxLayout(mc)
        ml.setContentsMargins(0, 0, 0, 0)
        ml.setSpacing(0)
        self.menu_title = QLabel()
        self.menu_title.setObjectName("menuTitle")
        self.menu_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.menu_title.setWordWrap(True)
        ml.addWidget(self.menu_title, 1)
        self.slots = []
        for i in range(SLOTS):
            f = ClickFrame()
            f.setObjectName("slot")
            f.setCursor(Qt.CursorShape.PointingHandCursor)
            v = QVBoxLayout(f)
            v.setContentsMargins(3, 2, 3, 2)
            v.setSpacing(1)
            a = QLabel()
            a.setObjectName("slotLabel")
            a.setAlignment(Qt.AlignmentFlag.AlignCenter)
            a.setWordWrap(True)
            b = QLabel()
            b.setObjectName("slotValue")
            b.setAlignment(Qt.AlignmentFlag.AlignCenter)
            b.setTextFormat(Qt.TextFormat.RichText)
            v.addStretch(1)
            v.addWidget(a)
            v.addWidget(b)
            v.addStretch(1)
            f.clicked.connect(lambda i=i: self.softkey(i))
            ml.addWidget(f, 1)
            self.slots.append((f, a, b))
        self.page_lbl = QLabel()
        self.page_lbl.setObjectName("pageLbl")
        self.page_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        ml.addWidget(self.page_lbl, 1)
        h.addWidget(mc)
        return scr

    def build_softkeys(self):
        v = QVBoxLayout()
        v.setSpacing(8)
        b = PanelButton("↩", "soft", h=40)
        b.setToolTip("Return to previous menu")
        b.clicked.connect(self.menu_return)
        v.addWidget(b)
        for i in range(SLOTS):
            b = PanelButton("", "soft")
            b.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
            b.clicked.connect(lambda _, i=i: self.softkey(i))
            v.addWidget(b, 1)
        b = PanelButton("▽", "soft", h=40)
        b.setToolTip("Next menu page")
        b.clicked.connect(self.menu_next_page)
        v.addWidget(b)
        return v

    def build_control_panel(self):
        cp = QFrame()
        cp.setObjectName("ctrlPanel")
        cp.setFixedWidth(600)
        g = QGridLayout(cp)
        g.setContentsMargins(12, 8, 12, 12)
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(6)
        self.hard_keys = {}

        def hk(text, menu, style="key"):
            b = PanelButton(text, style)
            b.setCheckable(True)
            b.clicked.connect(lambda: self.open_menu(menu))
            self.hard_keys[menu] = b
            return b

        # FREQ/SPAN/AMPT
        fsa = QVBoxLayout()
        fsa.addSpacing(18)
        for t in ("FREQ", "SPAN", "AMPT"):
            fsa.addWidget(hk(t, t, "keyDark"))
        fsa.addStretch(1)
        g.addLayout(fsa, 0, 0, 3, 1)

        def group(title, rows):
            gb = QGroupBox(title)
            gl = QGridLayout(gb)
            gl.setSpacing(6)
            gl.setContentsMargins(6, 6, 6, 4)
            for r, row in enumerate(rows):
                for c, w in enumerate(row):
                    if w is not None:
                        gl.addWidget(w, r, c)
            return gb

        g.addWidget(group("Control", [[hk("BW/Det", "BW"), hk("Sweep/\nTrig", "SWEEP")],
                                      [hk("Trace/\nP/F", "TRACE"), hk("TG", "TG")]]), 0, 1)
        g.addWidget(group("Marker", [[hk("Marker", "MARKER"), hk("Marker\n→", "MKR_TO")],
                                     [hk("Marker\nFctn", "MKR_FN"), hk("Peak", "PEAK")]]), 0, 2)
        g.addWidget(group("Measure", [[hk("Meas", "MEAS"), hk("Meas\nSetup", "MEAS_SETUP"), hk("Display", "DISPLAY")]]), 1, 1, 1, 2)
        g.addWidget(group("Utility", [[hk("System", "SYSTEM"), hk("Capture", "CAPTURE"), hk("Storage", "STORAGE")]]), 2, 1, 1, 2)

        rk = QVBoxLayout()
        rk.addSpacing(16)
        b = PanelButton("Auto", "key")
        b.clicked.connect(self.auto_tune)
        rk.addWidget(b)
        rk.addSpacing(6)
        b = PanelButton("Run/\nHold", "key")
        b.setToolTip("User key: freeze / resume sweeping")
        b.clicked.connect(self.toggle_run)
        rk.addWidget(b)
        rk.addStretch(1)
        g.addLayout(rk, 0, 3)

        # keypad
        kp = QGroupBox("Edit")
        kl = QGridLayout(kp)
        kl.setSpacing(7)
        keys = ["1", "2", "3", "4", "5", "6", "7", "8", "9", ".", "0", "+/-"]
        for i, k in enumerate(keys):
            b = PanelButton(k, "key")
            b.setStyleSheet("font: 11pt 'Segoe UI'; min-width:54px;")
            b.clicked.connect(lambda _, k=k: self.key_digit(k))
            kl.addWidget(b, i // 3, i % 3)
        for r, (t, fn) in enumerate((("Esc", self.key_esc), ("Back", self.key_back), ("Enter", self.key_enter))):
            b = PanelButton(t, "key")
            b.clicked.connect(fn)
            kl.addWidget(b, r, 3)
        g.addWidget(kp, 3, 0, 1, 3)

        # knob + arrows
        kv = QVBoxLayout()
        kv.addStretch(1)
        self.knob = Knob(size=146)
        self.knob.turned.connect(self.knob_turned)
        kv.addWidget(self.knob, 0, Qt.AlignmentFlag.AlignHCenter)
        kv.addSpacing(18)
        ar = QHBoxLayout()
        b = PanelButton("▼", "arrow")
        b.clicked.connect(lambda: self.arrow(False))
        ar.addWidget(b)
        b = PanelButton("▲", "arrow")
        b.clicked.connect(lambda: self.arrow(True))
        ar.addWidget(b)
        kv.addLayout(ar)
        kv.addStretch(1)
        g.addLayout(kv, 1, 3, 3, 1)
        return cp

    # ============================================================ menus
    def P(self, key):
        return self.params[key]

    def build_menus(self):
        fu = Param.FREQ_UNITS
        tu = Param.TIME_UNITS
        W = self

        def fstep(getter, setter, frac=100):
            return lambda n: setter(getter() + n * max(W.span() / frac, 1))

        def bwparam(name, key, lo=1e3, hi=1.5e9):
            get = lambda: self.mp[key]

            def set_(v):
                self.mp[key] = max(lo, min(v, hi))
                self.reset_trace()
            return Param(name, get, set_, fmt_freq, lambda n: set_(self._steps(get(), n)),
                         lambda up: set_(get() * (10 if up else 0.1)), fu, 1e6)

        self.params = {
            "center": Param("Center Freq", self.center, self.set_center, fmt_freq,
                            fstep(self.center, self.set_center),
                            lambda up: self.set_center(self.center() + (1 if up else -1) * max(self.span(), 1e6) / 10),
                            fu, 1e6),
            "start": Param("Start Freq", lambda: self.start, self.set_start, fmt_freq,
                           fstep(lambda: self.start, self.set_start),
                           lambda up: self.set_start(self.start + (1 if up else -1) * self.span() / 10), fu, 1e6),
            "stop": Param("Stop Freq", lambda: self.stop, self.set_stop, fmt_freq,
                          fstep(lambda: self.stop, self.set_stop),
                          lambda up: self.set_stop(self.stop + (1 if up else -1) * self.span() / 10), fu, 1e6),
            "span": Param("Span", self.span, self.set_span, lambda v: fmt_freq(v) if v > 0 else "Zero Span",
                          lambda n: self.set_span(self._span_steps(n)),
                          lambda up: self.set_span(self._span_steps(1 if up else -1)), fu, 1e6),
            "ref": Param("Ref Level", lambda: self.ref, self.set_ref, lambda v: "%.2f dBm" % v,
                         lambda n: self.set_ref(self.ref + n), lambda up: self.set_ref(self.ref + (self.div if up else -self.div)),
                         [("dBm", 1)]),
            "div": Param("Scale/Div", lambda: self.div, self.set_div, lambda v: "%g dB" % v,
                         lambda n: self.set_div(self._div_step(n)), lambda up: self.set_div(self._div_step(1 if up else -1)),
                         [("dB", 1)]),
            "offset": Param("Ref Offset", lambda: self.ref_offset, self.set_offset, lambda v: "%.2f dB" % v,
                            lambda n: self.set_offset(self.ref_offset + 0.1 * n),
                            lambda up: self.set_offset(self.ref_offset + (1 if up else -1)), [("dB", 1)]),
            "att": Param("Attenuation", lambda: self.att if self.att is not None else self.act.get("att", 10),
                         self.set_att, lambda v: "%d dB" % v, lambda n: self.set_att(self._att_now() + n),
                         lambda up: self.set_att(self._att_now() + (10 if up else -10)), [("dB", 1)]),
            "rbw": Param("RBW", lambda: self.rbw if self.rbw is not None else self.act.get("rbw"), self.set_rbw,
                         lambda v: fmt_bw(v) if v else "Auto", lambda n: self._rbw_step(n),
                         lambda up: self._rbw_step(2 if up else -2), [("MHz", 1e6), ("kHz", 1e3), ("Hz", 1)], 1e3),
            "vbw": Param("VBW", lambda: self.vbw if self.vbw is not None else self.act.get("vbw"), self.set_vbw,
                         lambda v: fmt_bw(v) if v else "Auto", lambda n: self._vbw_step(n),
                         lambda up: self._vbw_step(2 if up else -2), [("MHz", 1e6), ("kHz", 1e3), ("Hz", 1)], 1e3),
            "swt": Param("Sweep Time", lambda: self.swt if self.swt is not None else self.act.get("swt", 0.1),
                         self.set_swt, fmt_time,
                         lambda n: self.set_swt(self._steps(self._swt_now(), n)),
                         lambda up: self.set_swt(self._swt_now() * (10 if up else 0.1)), tu, 1e-3),
            "points": Param("Points", lambda: self.points, self.set_points, lambda v: "%d" % v,
                            lambda n: self.set_points(self.points + 10 * n),
                            lambda up: self.set_points(self.points * 2 if up else self.points // 2), [("Enter", 1)]),
            "avg": Param("Avg Count", lambda: self.avg_n, self.set_avg, lambda v: "%d" % v,
                         lambda n: self.set_avg(self.avg_n + n), lambda up: self.set_avg(self.avg_n * 2 if up else self.avg_n // 2),
                         [("Enter", 1)]),
            "mkfreq": Param("Marker", self.mk_freq, self.set_mk_freq, self.fmt_x,
                            lambda n: self.move_marker(n), lambda up: self.move_marker(10 if up else -10), fu, 1e6),
            "thresh": Param("Pk Threshold", lambda: self.peak_thresh, self.set_thresh, lambda v: "%.1f dBm" % v,
                            lambda n: self.set_thresh(self.peak_thresh + n),
                            lambda up: self.set_thresh(self.peak_thresh + (10 if up else -10)), [("dBm", 1)]),
            "excursion": Param("Pk Excursion", lambda: self.peak_excursion, self.set_excursion, lambda v: "%.1f dB" % v,
                               lambda n: self.set_excursion(self.peak_excursion + 0.5 * n),
                               lambda up: self.set_excursion(self.peak_excursion + (3 if up else -3)), [("dB", 1)]),
            "tgl": Param("TG Level", lambda: self.tg_level, self.set_tg_level, lambda v: "%.1f dBm" % v,
                         lambda n: self.set_tg_level(self.tg_level + n),
                         lambda up: self.set_tg_level(self.tg_level + (10 if up else -10)), [("dBm", 1)]),
            "wfrows": Param("WF Depth", lambda: self.wf_rows, self.set_wf_rows, lambda v: "%d lines" % v,
                            lambda n: self.set_wf_rows(self.wf_rows + 10 * n),
                            lambda up: self.set_wf_rows(self.wf_rows * 2 if up else self.wf_rows // 2), [("Enter", 1)]),
            # Meas Setup
            "chp_bw": bwparam("Integ BW", "chp_bw"),
            "chp_span": bwparam("Chan Span", "chp_span"),
            "acp_main": bwparam("Main CH BW", "acp_main"),
            "acp_adj": bwparam("Adj CH BW", "acp_adj"),
            "acp_spacing": bwparam("Adj Spacing", "acp_spacing"),
            "cn_cbw": bwparam("Carrier BW", "cn_cbw"),
            "cn_off": Param("Offset Freq", lambda: self.mp["cn_off"], lambda v: self._mp("cn_off", v, -1.5e9, 1.5e9),
                            fmt_freq, lambda n: self._mp("cn_off", self.mp["cn_off"] + n * 100e3, -1.5e9, 1.5e9),
                            lambda up: self._mp("cn_off", self.mp["cn_off"] + (1e6 if up else -1e6), -1.5e9, 1.5e9), fu, 1e6),
            "cn_nbw": bwparam("Noise BW", "cn_nbw"),
            "obw_pct": Param("Power Ratio", lambda: self.mp["obw_pct"], lambda v: self._mp("obw_pct", v, 1, 99.99),
                             lambda v: "%.2f %%" % v, lambda n: self._mp("obw_pct", self.mp["obw_pct"] + 0.1 * n, 1, 99.99),
                             lambda up: self._mp("obw_pct", self.mp["obw_pct"] + (1 if up else -1), 1, 99.99), [("%", 1)]),
            "ebw_x": Param("X dB", lambda: self.mp["ebw_x"], lambda v: self._mp("ebw_x", abs(v), 0.1, 100),
                           lambda v: "-%.1f dB" % v, lambda n: self._mp("ebw_x", self.mp["ebw_x"] + 0.5 * n, 0.1, 100),
                           lambda up: self._mp("ebw_x", self.mp["ebw_x"] + (3 if up else -3), 0.1, 100), [("dB", 1)]),
            "harm_f0": Param("Fundamental", lambda: self.harm_f0 or self.center(), self.set_harm_f0, fmt_freq,
                             lambda n: self.set_harm_f0((self.harm_f0 or self.center()) + n * 100e3),
                             lambda up: self.set_harm_f0((self.harm_f0 or self.center()) + (10e6 if up else -10e6)), fu, 1e6),
            "harm_n": Param("No. of Harm", lambda: self.mp["harm_n"], self.set_harm_n, lambda v: "%d" % v,
                            lambda n: self.set_harm_n(self.mp["harm_n"] + n),
                            lambda up: self.set_harm_n(self.mp["harm_n"] + (3 if up else -3)), [("Enter", 1)]),
            "tp_start": Param("Start Line", lambda: self.mp["tp_start"], lambda v: self._mp("tp_start", v, 0, 1500),
                              fmt_time, lambda n: self._mp("tp_start", self.mp["tp_start"] + n * self._swt_now() / 100, 0, 1500),
                              lambda up: self._mp("tp_start", self.mp["tp_start"] + (1 if up else -1) * self._swt_now() / 10, 0, 1500),
                              tu, 1e-3),
            "tp_stop": Param("Stop Line", lambda: self.mp["tp_stop"] if self.mp["tp_stop"] is not None else self._swt_now(),
                             lambda v: self._mp("tp_stop", v, 0, 1500), fmt_time,
                             lambda n: self._mp("tp_stop", self.params["tp_stop"].get() + n * self._swt_now() / 100, 0, 1500),
                             lambda up: self._mp("tp_stop", self.params["tp_stop"].get() + (1 if up else -1) * self._swt_now() / 10, 0, 1500),
                             tu, 1e-3),
        }

        def prm(label, key):
            return MI(label, "param", param=key)

        def tog(label, getter, setter, a="On", b="Off"):
            return MI(label, "toggle", press=lambda: setter(not getter()),
                      value=lambda: ([a, b], 0 if getter() else 1))

        def choice(label, opts, getter, setter):
            def press():
                i = opts.index(getter()) if getter() in opts else -1
                setter(opts[(i + 1) % len(opts)])
            return MI(label, "toggle", press=press, value=lambda: (opts, opts.index(getter()) if getter() in opts else -1))

        def act(label, fn, value=None):
            return MI(label, "action", press=fn, value=value)

        self._prm, self._tog, self._choice, self._act = prm, tog, choice, act

        def meas_item(label, key):
            def press():
                self.select_meas(key)
                if key:                       # like the analyzer: the setup of the chosen measurement
                    self.open_menu("MEAS_SETUP")
            return act(label, press, value=lambda: "●" if self.meas == key else "")

        M = {}
        M["FREQ"] = ("Frequency", [
            prm("Center\nFreq", "center"), prm("Start\nFreq", "start"), prm("Stop\nFreq", "stop"),
            act("Full Span", self.full_span), act("Zero Span", lambda: self.set_span(0)),
        ])
        M["SPAN"] = ("Span", [
            prm("Span", "span"), act("Full Span", self.full_span), act("Zero Span", lambda: self.set_span(0)),
            act("Last Span", self.last_span_fn),
            act("Span x10", lambda: self.set_span(self.span() * 10)), act("Span /10", lambda: self.set_span(self.span() / 10)),
        ])
        M["AMPT"] = ("Amplitude", [
            prm("Ref Level", "ref"), prm("Scale/Div", "div"),
            prm("Atten", "att"), tog("Atten Auto", lambda: self.att is None, self.set_att_auto, "Auto", "Man"),
            prm("Ref Offset", "offset"),
            tog("RF Preamp", lambda: self.preamp, self.set_preamp),
        ])
        M["BW"] = ("BW / Det", [
            prm("RBW", "rbw"), tog("RBW Auto", lambda: self.rbw is None, self.set_rbw_auto, "Auto", "Man"),
            prm("VBW", "vbw"), tog("VBW Auto", lambda: self.vbw is None, self.set_vbw_auto, "Auto", "Man"),
            choice("Detector", [DETECTORS[d] for d in DET_ORDER], lambda: DETECTORS.get(self.det, "Peak"),
                   lambda v: self.set_det(next(k for k, n in DETECTORS.items() if n == v))),
        ])
        M["SWEEP"] = ("Sweep / Trig", [
            tog("Sweep", lambda: self.running, self.set_running, "Cont", "Hold"),
            act("Single", self.single_sweep), prm("Sweep\nTime", "swt"),
            tog("SWT Auto", lambda: self.swt is None, self.set_swt_auto, "Auto", "Man"),
            prm("Points", "points"),
        ])
        M["TRACE"] = ("Trace", [
            choice("Mode", ["Clear Write", "Max Hold", "Min Hold", "Average", "View"],
                   lambda: self.trace_mode, self.set_trace_mode),
            prm("Avg Count", "avg"), act("Clear Trace", self.reset_trace),
            act("Store Ref", self.store_ref), tog("Ref Trace", lambda: self.ref_trace_on, self.set_ref_trace),
            act("Load Ref\nCSV", self.load_ref_csv),
        ])
        M["TG"] = ("Tracking Gen", [
            tog("TG Output", lambda: self.tg_on, self.set_tg), prm("TG Level", "tgl"),
        ])
        M["MARKER"] = ("Marker", [
            choice("Select", ["1", "2", "3", "4"], lambda: str(self.mk + 1), lambda v: self.select_marker(int(v) - 1)),
            tog("State", lambda: self.markers[self.mk].on, self.set_marker_on),
            prm("Marker\nFreq", "mkfreq"),
            tog("Mode", lambda: self.markers[self.mk].delta, self.set_marker_delta, "Delta", "Norm"),
            act("All Off", self.markers_off),
        ])
        M["MKR_TO"] = ("Marker →", [
            act("Mkr→CF", lambda: self.mk_to("cf")), act("Mkr→Ref", lambda: self.mk_to("ref")),
            act("Mkr→Start", lambda: self.mk_to("start")), act("Mkr→Stop", lambda: self.mk_to("stop")),
            act("Mkr→Fund", lambda: self.mk_to("fund")),
        ])
        M["MKR_FN"] = ("Peak Table", [
            tog("State", lambda: self.peak_table, self.set_peak_table),
            choice("Peak Sort", ["Freq", "Ampl"], lambda: self.peak_sort, self.set_peak_sort),
            prm("Pk Threshold", "thresh"), prm("Pk Excursion", "excursion"),
        ])
        M["PEAK"] = ("Peak", [
            act("Peak\nSearch", self.peak_search), act("Next Peak", self.next_peak),
            act("Peak Left", lambda: self.peak_lr(-1)), act("Peak Right", lambda: self.peak_lr(1)),
            tog("Cont Peak", lambda: self.cont_peak, self.set_cont_peak),
            tog("Peak Table", lambda: self.peak_table, self.set_peak_table),
        ])
        M["MEAS"] = ("Measure", [
            meas_item("Meas Off", None), meas_item("T-Power", "TPOW"), meas_item("ACP", "ACP"),
            meas_item("Chan Pwr", "CHP"), meas_item("OBW", "OBW"), meas_item("EBW", "EBW"),
            meas_item("C/N Ratio", "CN"), meas_item("Harmo Dist", "HARM"), meas_item("TOI", "TOI"),
        ])
        M["MEAS_SETUP"] = ("Meas Setup", [])          # built by meas_setup_items()
        M["DISPLAY"] = ("Display", [
            prm("Ref Level", "ref"), prm("Scale/Div", "div"),
            tog("Waterfall", lambda: self.waterfall_on, self.set_waterfall), prm("WF Depth", "wfrows"),
            act("Clear WF", self.clear_wf),
        ])
        M["SYSTEM"] = ("System", [
            act("Connect", self.toggle_connect, value=lambda: "Online" if self.worker else "Offline"),
            act("Device\nInfo", self.device_info), act("SCPI\nConsole…", self.console),
            choice("Model", list(MODELS), lambda: self.model, self.force_model),
            act("Instrument\n*RST", self.instrument_reset),
        ])
        M["CAPTURE"] = ("Capture", [
            act("Device\nScreen", self.device_capture), act("Save\nWindow PNG", self.save_window_png),
            act("Save\nPlot PNG", self.save_plot_png),
        ])
        M["STORAGE"] = ("Storage", [
            act("Save\nTrace CSV", self.save_csv), act("Save\nPeaks CSV", self.save_peaks_csv),
            act("Save\nMeas CSV", self.save_meas_csv),
            act("Load Ref\nCSV", self.load_ref_csv), act("Save\nWindow PNG", self.save_window_png),
        ])
        return M

    def meas_setup_items(self):
        """Meas Setup softkeys of the measurement chosen in Meas (like the instrument)."""
        prm, tog, choice, act = self._prm, self._tog, self._choice, self._act
        avg = tog("Meas Avg", lambda: self.mp["meas_avg"], self.set_meas_avg)
        restart = act("Restart", self.reset_trace)
        m = self.meas
        if m is None:
            return [act("No Meas", lambda: self.flash("Choose a measurement with Meas first"))]
        if m == "CHP":
            return [prm("Integ BW", "chp_bw"), prm("Chan Span", "chp_span"),
                    act("Apply Span", self.apply_meas_span), avg, restart]
        if m == "ACP":
            return [prm("Main CH\nBW", "acp_main"), prm("Adj CH\nBW", "acp_adj"), prm("Adj CH\nSpacing", "acp_spacing"),
                    act("Apply Span", self.apply_meas_span), avg, restart]
        if m == "OBW":
            return [prm("Power\nRatio", "obw_pct"), prm("Span", "span"), avg, restart]
        if m == "EBW":
            return [prm("X dB", "ebw_x"), prm("Span", "span"), avg, restart]
        if m == "CN":
            return [prm("Carrier\nBW", "cn_cbw"), prm("Offset\nFreq", "cn_off"), prm("Noise\nBW", "cn_nbw"),
                    act("Apply Span", self.apply_meas_span), avg, restart]
        if m == "HARM":
            return [prm("Funda-\nmental", "harm_f0"), act("Fund =\nPeak", self.harm_fund_peak),
                    prm("No. of\nHarm", "harm_n"), act("Apply Span", self.apply_meas_span), restart]
        if m == "TOI":
            return [prm("Span", "span"), act("Center\nTones", self.toi_center), avg, restart]
        if m == "TPOW":
            return [choice("Power\nType", ["Peak", "Average", "RMS"], lambda: self.mp["tp_kind"],
                           lambda v: self._mp("tp_kind", v)),
                    prm("Start\nLine", "tp_start"), prm("Stop\nLine", "tp_stop"),
                    prm("Sweep\nTime", "swt"), prm("Center\nFreq", "center"), restart]
        return []

    def open_menu(self, name):
        self.cancel_entry()
        self.menu_stack = [name]
        self.menu_page = 0
        self.render_menu()

    def menu_return(self):
        if self.entry is not None:
            self.cancel_entry()
            return
        if len(self.menu_stack) > 1:
            self.menu_stack.pop()
        self.menu_page = 0
        self.render_menu()

    def menu_next_page(self):
        items = self.current_items()
        pages = max(1, math.ceil(len(items) / SLOTS))
        self.menu_page = (self.menu_page + 1) % pages
        self.render_menu()

    def current_items(self):
        if self.entry is not None and self.active is not None:
            return [MI(u, "action", press=lambda m=m: self.apply_entry(m)) for u, m in self.active.units]
        if self.menu_stack[-1] == "MEAS_SETUP":
            return self.meas_setup_items()
        return self.menus[self.menu_stack[-1]][1]

    def render_menu(self):
        name = self.menu_stack[-1]
        for k, b in self.hard_keys.items():
            b.setChecked(k == name)
        items = self.current_items()
        pages = max(1, math.ceil(len(items) / SLOTS))
        self.menu_page = min(self.menu_page, pages - 1)
        title = "Units" if self.entry is not None else self.menus[name][0]
        if name == "MEAS_SETUP" and self.entry is None and self.meas:
            title = "Meas Setup\n%s" % MEAS_NAMES[self.meas]
        self.menu_title.setText(title)
        page_items = items[self.menu_page * SLOTS:(self.menu_page + 1) * SLOTS]
        for i, (f, a, b) in enumerate(self.slots):
            if i < len(page_items):
                it = page_items[i]
                a.setText(it.label)
                b.setText(self.item_value_html(it))
                act = (it.kind == "param" and self.active is self.params.get(it.param))
                f.setProperty("active", "true" if act else "false")
            else:
                a.setText("")
                b.setText("")
                f.setProperty("active", "false")
            f.style().unpolish(f)
            f.style().polish(f)
        self.page_lbl.setText("%d/%d" % (self.menu_page + 1, pages))

    def item_value_html(self, it):
        if it.kind == "param":
            p = self.params[it.param]
            return p.fmt(p.get())
        if it.kind == "toggle" and it.value:
            opts, sel = it.value()
            if len(opts) > 2:
                return '<span style="color:#7fd0ff">%s</span>' % (opts[sel] if sel >= 0 else "-")
            parts = []
            for i, o in enumerate(opts):
                if i == sel:
                    parts.append('<span style="background-color:#1f6fd1;color:white">&nbsp;%s&nbsp;</span>' % o)
                else:
                    parts.append('<span style="color:#9a9a9a">&nbsp;%s&nbsp;</span>' % o)
            return "".join(parts)
        if it.kind == "action" and it.value:
            return str(it.value())
        if it.kind == "menu":
            return "▸"
        return ""

    def softkey(self, i):
        items = self.current_items()
        idx = self.menu_page * SLOTS + i
        if idx >= len(items):
            return
        it = items[idx]
        if it.kind == "param":
            self.cancel_entry()
            self.active = self.params[it.param]
            self.show_active()
        elif it.kind == "menu":
            self.menu_stack.append(it.menu)
            self.menu_page = 0
        elif it.press:
            it.press()
        self.render_menu()

    # ============================================================ entry / knob
    def show_active(self):
        if self.active is None:
            self.entry_box.hide()
            return
        if self.entry is not None:
            txt = "%s<br><b>%s_</b>" % (self.active.name, self.entry or "")
        else:
            txt = "%s<br><b>%s</b>" % (self.active.name, self.active.fmt(self.active.get()) if self.active.get() is not None else "Auto")
        self.entry_box.setText(txt)
        self.entry_box.adjustSize()
        self.entry_box.show()
        self.entry_box.raise_()

    def key_digit(self, k):
        if self.active is None:
            self.flash("Select a parameter first (e.g. FREQ → Center Freq)")
            return
        if self.entry is None:
            self.entry = ""
            self.menu_page = 0
        if k == "+/-":
            self.entry = self.entry[1:] if self.entry.startswith("-") else "-" + self.entry
        elif k == ".":
            if "." not in self.entry:
                self.entry += "."
        else:
            self.entry += k
        self.show_active()
        self.render_menu()

    def key_back(self):
        if self.entry is not None:
            self.entry = self.entry[:-1]
            self.show_active()
        else:
            self.menu_return()

    def key_enter(self):
        if self.entry is not None and self.active is not None:
            self.apply_entry(self.active.default_unit)

    def key_esc(self):
        if self.entry is not None:
            self.cancel_entry()
        else:
            self.active = None
            self.show_active()
            self.render_menu()

    def cancel_entry(self):
        if self.entry is not None:
            self.entry = None
            self.show_active()
            self.render_menu()

    def apply_entry(self, mult):
        try:
            v = float(self.entry) * mult
        except (TypeError, ValueError):
            self.flash("Invalid number")
            self.entry = None
            self.show_active()
            self.render_menu()
            return
        self.entry = None
        self.active.set(v)
        self.after_change()

    def knob_turned(self, n):
        if self.entry is not None:
            return
        if self.active is not None:
            self.active.fine(n)
        elif self.markers[self.mk].on:
            self.move_marker(n)
        else:
            self.flash("Knob: select a parameter, or turn on a marker")
            return
        self.after_change()

    def arrow(self, up):
        if self.active is not None:
            self.active.coarse(up)
            self.after_change()
        elif self.markers[self.mk].on:
            self.move_marker(10 if up else -10)
            self.after_change()

    def after_change(self):
        self.show_active()
        self.render_menu()
        self.update_info()
        self.redraw()

    def keyPressEvent(self, e):
        k = e.key()
        t = e.text()
        if t and t in "0123456789.":
            self.key_digit(t)
        elif t == "-":
            self.key_digit("+/-")
        elif k in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self.key_enter()
        elif k == Qt.Key.Key_Escape:
            self.key_esc()
        elif k == Qt.Key.Key_Backspace:
            self.key_back()
        elif k == Qt.Key.Key_Up:
            self.knob_turned(1)
        elif k == Qt.Key.Key_Down:
            self.knob_turned(-1)
        elif k == Qt.Key.Key_PageUp:
            self.arrow(True)
        elif k == Qt.Key.Key_PageDown:
            self.arrow(False)
        elif Qt.Key.Key_F1 <= k <= Qt.Key.Key_F7:
            self.softkey(k - Qt.Key.Key_F1)
        else:
            super().keyPressEvent(e)

    def flash(self, text, ms=3500):
        self.msg.setText(text)
        self.msg.adjustSize()
        self.msg.show()
        self.msg.raise_()
        self.msg_timer.start(ms)

    # ============================================================ setters
    def fmax(self):
        return MODELS[self.model]["fmax"]

    def center(self):
        return self.zs_center if self.zero_span else (self.start + self.stop) / 2

    def span(self):
        return 0.0 if self.zero_span else self.stop - self.start

    def sweep_tuple(self):
        """What the worker must sweep: (start, stop, points); start == stop means zero span."""
        if self.zero_span:
            return (self.zs_center, self.zs_center, self.points)
        return (self.start, self.stop, self.points)

    def fmt_x(self, v):
        return fmt_time(v) if self.zero_span else fmt_freq(v)

    def _steps(self, v, n):
        for _ in range(abs(n)):
            v = step125(v, n > 0)
        return v

    def _mp(self, key, v, lo=None, hi=None):
        if lo is not None:
            v = max(lo, min(v, hi))
        self.mp[key] = v
        self.reset_trace()

    def _sync_x_units(self):
        self.params["mkfreq"].units = Param.TIME_UNITS if self.zero_span else Param.FREQ_UNITS
        self.params["mkfreq"].default_unit = 1e-3 if self.zero_span else 1e6

    def set_range(self, start, stop):
        fmax = self.fmax()
        start = max(0.0, min(start, fmax))
        stop = max(0.0, min(stop, fmax))
        if stop - start < 100:                  # 100 Hz minimum span
            c = (start + stop) / 2
            start, stop = max(0, c - 50), max(0, c - 50) + 100
        if self.zero_span or (start, stop) != (self.start, self.stop):
            self.last_span = (self.start, self.stop)
        self.zero_span = False
        self._sync_x_units()
        self.start, self.stop = start, stop
        self.push_sweep()

    def set_center(self, v):
        v = max(0.0, min(v, self.fmax()))
        if self.zero_span:
            self.zs_center = v
            self.push_sweep()
            return
        s = min(self.span(), 2 * min(v, self.fmax() - v))      # the centre is kept exactly
        self.set_range(v - s / 2, v + s / 2)

    def set_span(self, v):
        if v <= 0:                              # zero span at the current centre
            if not self.zero_span:
                self.zs_center = self.center()
                self.last_span = (self.start, self.stop)
                self.zero_span = True
                self._sync_x_units()
                for m in self.markers:
                    m.on = False
                self.push_sweep()
            return
        c = self.center()
        v = max(100.0, min(v, 2 * min(c, self.fmax() - c) if c > 0 else self.fmax()))
        if c - v / 2 < 0:
            c = v / 2
        self.set_range(c - v / 2, c + v / 2)

    def _span_steps(self, n):
        v = self.span() if not self.zero_span else 1e6
        for _ in range(abs(n)):
            v = step125(v, n > 0)
        return v

    def set_start(self, v):
        self.set_range(v, max(self.stop, v + 100))

    def set_stop(self, v):
        self.set_range(min(self.start, v - 100), v)

    def full_span(self):
        self.set_range(0.0, self.fmax())

    def last_span_fn(self):
        if self.last_span:
            self.set_range(*self.last_span)

    def set_ref(self, v):
        self.ref = round(max(-150, min(v, 30)), 2)
        # the instrument's own reference level (without the app-side offset) drives Atten Auto
        self.send(":DISPlay:WINdow:TRACe:Y:SCALe:RLEVel %g" % max(-100, min(self.ref - self.ref_offset, 20)))
        self.update_axes()

    def _div_step(self, n):
        seq = [1, 2, 5, 10, 20]
        i = min(range(len(seq)), key=lambda j: abs(seq[j] - self.div))
        return seq[max(0, min(len(seq) - 1, i + n))]

    def set_div(self, v):
        self.div = max(0.1, min(v, 20))
        self.send(":DISPlay:WINdow:TRACe:Y:SCALe:PDIVision %g" % self.div)
        self.update_axes()

    def set_offset(self, v):
        self.ref_offset = round(v, 2)
        self.reset_trace()

    def _att_now(self):
        return int(self.att if self.att is not None else self.act.get("att", 10))

    def set_att(self, v):
        self.att = int(max(0, min(v, 30)))
        self.send(":SENSe:POWer:RF:ATTenuation %d" % self.att)
        self.update_info()

    def set_att_auto(self, auto):
        if auto:
            self.att = None
            self.send(":SENSe:POWer:RF:ATTenuation:AUTO ON")
            self.update_info()
        else:
            self.set_att(self._att_now())

    def set_preamp(self, on):
        self.preamp = bool(on)
        self.send(":SENSe:POWer:RF:GAIN:STATe %s" % ("ON" if on else "OFF"))
        self.update_info()

    def set_rbw(self, v):
        v = min(RBW_LIST, key=lambda x: abs(math.log(x) - math.log(max(v, 1))))
        self.rbw = v
        self.send(":SENSe:BANDwidth:RESolution %d" % v)
        self.update_info()

    def _rbw_step(self, n):
        cur = self.rbw if self.rbw is not None else self.act.get("rbw", 1e6)
        i = min(range(len(RBW_LIST)), key=lambda j: abs(math.log(RBW_LIST[j]) - math.log(cur)))
        self.set_rbw(RBW_LIST[max(0, min(len(RBW_LIST) - 1, i + n))])

    def set_rbw_auto(self, auto):
        if auto:
            self.rbw = None
            self.send(":SENSe:BANDwidth:RESolution:AUTO ON")
            self.update_info()
        else:
            self.set_rbw(self.act.get("rbw", 1e6))

    def set_vbw(self, v):
        v = min(VBW_LIST, key=lambda x: abs(math.log(x) - math.log(max(v, 1))))
        self.vbw = v
        self.send(":SENSe:BANDwidth:VIDeo %d" % v)
        self.update_info()

    def _vbw_step(self, n):
        cur = self.vbw if self.vbw is not None else self.act.get("vbw", 1e6)
        i = min(range(len(VBW_LIST)), key=lambda j: abs(math.log(VBW_LIST[j]) - math.log(cur)))
        self.set_vbw(VBW_LIST[max(0, min(len(VBW_LIST) - 1, i + n))])

    def set_vbw_auto(self, auto):
        if auto:
            self.vbw = None
            self.send(":SENSe:BANDwidth:VIDeo:AUTO ON")
            self.update_info()
        else:
            self.set_vbw(self.act.get("vbw", 1e6))

    def set_det(self, code):
        self.det = code
        self.send(":SENSe:DETector:FUNCtion %s" % code)
        self.reset_trace()
        self.update_info()

    def _swt_now(self):
        return float(self.swt if self.swt is not None else self.act.get("swt", 0.1))

    def set_swt(self, v):
        self.swt = max(20e-6, min(v, 7500.0))
        self.send(":SENSe:SWEep:TIME %g" % self.swt)
        self.update_info()

    def set_swt_auto(self, auto):
        if auto:
            self.swt = None
            self.send(":SENSe:SWEep:TIME:AUTO ON")
            self.update_info()
        else:
            self.set_swt(self._swt_now())

    def set_points(self, v):
        self.points = int(max(101, min(v, 3001)))
        self.push_sweep()

    def set_avg(self, v):
        self.avg_n = int(max(2, min(v, 1000)))

    def set_running(self, run):
        self.running = run
        if self.worker:
            self.worker.set_running(run)
        self.update_info()

    def toggle_run(self):
        self.set_running(not self.running)
        self.flash("Sweep running" if self.running else "Sweep on hold")
        self.render_menu()

    def single_sweep(self):
        self.set_running(False)
        if self.worker:
            self.worker.single_sweep()

    def set_trace_mode(self, m):
        self.trace_mode = m
        if m != "View":
            self.reset_trace()

    def reset_trace(self):
        self.trace = None
        self.avg_count = 0

    def store_ref(self):
        if self.trace is not None:
            self.ref_trace = (self.freqs.copy(), self.trace.copy(), self.zero_span)
            self.ref_trace_on = True
            self.redraw()

    def set_ref_trace(self, on):
        if on and self.ref_trace is None:
            self.flash("No reference stored (Trace → Store Ref)")
            return
        self.ref_trace_on = on
        self.redraw()

    def set_thresh(self, v):
        self.peak_thresh = max(-150, min(v, 30))

    def set_excursion(self, v):
        self.peak_excursion = max(0.5, min(v, 40))

    def set_wf_rows(self, v):
        self.wf_rows = int(max(20, min(v, 1000)))
        self.wf = None

    def set_tg(self, on):
        if not MODELS[self.model]["tg"]:
            self.flash("%s has no tracking generator (TG models only)" % self.model)
            return
        self.tg_on = bool(on)
        if on:
            self.send(":SOURce:POWer:LEVel:IMMediate:AMPLitude %d" % self.tg_level)
        self.send(":OUTPut:STATe %s" % ("ON" if on else "OFF"))
        self.update_info()

    def set_tg_level(self, v):
        self.tg_level = float(round(max(-40.0, min(v, 0.0))))      # -40..0 dBm, 1 dB steps
        if self.tg_on:
            self.send(":SOURce:POWer:LEVel:IMMediate:AMPLitude %d" % self.tg_level)

    # Meas ----------------------------------------------------------------
    def select_meas(self, key):
        """Meas softkey: like the instrument, a measurement also sets up the sweep for itself."""
        self.meas = key
        self.meas_res = None
        if key is None:
            self.flash("Measurement off")
        elif key == "TPOW":
            if not self.zero_span:
                self.set_span(0)
            self.set_det("RMS")
            if self.mp["tp_stop"] is None or self.mp["tp_stop"] > self._swt_now():
                self.mp["tp_stop"] = None
            self.flash("T-Power: zero span at %s, RMS detector" % fmt_freq(self.center(), 3))
        else:
            if self.zero_span:
                self.last_span_fn() if self.last_span else self.set_span(10e6)
            if key in ("CHP", "ACP", "CN", "OBW"):
                self.set_det("RMS")
                self.set_rbw_auto(True)
            else:
                self.set_det("POS")
            if key == "HARM":
                self.harm_f0 = self.harm_f0 or self._strongest() or self.center()
            if key in ("CHP", "ACP", "CN", "HARM"):
                self.apply_meas_span()
            self.flash("%s on (detector %s)" % (MEAS_NAMES[key], DETECTORS[self.det]))
        self.update_meas_widgets()
        self.reset_trace()
        self.update_info()
        self.redraw()

    def apply_meas_span(self):
        m, p = self.meas, self.mp
        c = self.center()
        if m == "CHP":
            self.set_span(p["chp_span"])
        elif m == "ACP":
            self.set_span((2 * p["acp_spacing"] + p["acp_adj"]) * 1.1)
        elif m == "CN":
            self.set_span(2 * (abs(p["cn_off"]) + max(p["cn_nbw"], p["cn_cbw"]) / 2) * 1.1)
        elif m == "HARM":
            f0 = self.harm_f0 or c
            n = max(1, min(p["harm_n"], int(self.fmax() // f0)))
            self.set_range(max(0.0, f0 * 0.5), min(self.fmax(), f0 * (n + 0.5)))
            # narrow RBW for dynamic range (sweep time kept to a few seconds) and 3001 points so
            # every line is caught: the analyzer's own harmonic measurement also sets these
            sp = self.span()
            want = max(sp / 10000.0, math.sqrt(sp / 2.0))
            self.set_rbw(next((r for r in RBW_LIST if r >= want), RBW_LIST[-1]))
            self.set_points(3001)
            self.flash("Harmo Dist: RBW %s, 3001 points (lower the Atten for weak harmonics)" % fmt_bw(self.rbw))
        self.render_menu()

    def set_meas_avg(self, on):
        self.mp["meas_avg"] = bool(on)
        self.set_trace_mode("Average" if on else "Clear Write")

    def set_harm_f0(self, v):
        self.harm_f0 = max(1e3, min(v, self.fmax()))
        if self.meas == "HARM":
            self.apply_meas_span()

    def set_harm_n(self, v):
        self.mp["harm_n"] = int(max(2, min(v, 10)))
        if self.meas == "HARM":
            self.apply_meas_span()

    def harm_fund_peak(self):
        f = self._strongest()
        if f is None:
            self.flash("No trace yet")
            return
        self.set_harm_f0(f)
        self.flash("Fundamental = %s" % fmt_freq(f, 3))

    def toi_center(self):
        if self.trace is None or self.zero_span:
            return
        r = meas.toi(self.freqs, self.trace, self.act.get("rbw") or 1e3)
        if "toi" not in r:
            self.flash(r["warn"])
            return
        (fl, _), (fu, _) = r["points"][:2]
        sp = fu - fl
        self.set_range((fl + fu) / 2 - 2.5 * sp, (fl + fu) / 2 + 2.5 * sp)

    def _strongest(self):
        """Frequency of the strongest signal (the 0 Hz LO feedthrough excluded)."""
        if self.trace is None or self.zero_span:
            return None
        mask = self.freqs > max(self.freqs[0], 2e6)
        if not mask.any():
            return None
        return float(self.freqs[int(np.argmax(np.where(mask, self.trace, -999)))])

    def compute_meas(self):
        if self.meas is None or self.trace is None or self.freqs is None:
            return None
        f, d, p = self.freqs, self.trace, self.mp
        rbw = self.act.get("rbw") or self.rbw or 1e6
        c = self.center()
        if self.meas == "TPOW":
            if not self.zero_span:
                return dict(rows=[], regions=[], lines=[], points=[], warn="T-Power needs zero span")
            return meas.tpower(f, d, p["tp_start"], p["tp_stop"], p["tp_kind"])
        if self.zero_span:
            return dict(rows=[], regions=[], lines=[], points=[], warn="Leave zero span for this measurement")
        if self.meas == "CHP":
            return meas.chan_power(f, d, rbw, c, p["chp_bw"])
        if self.meas == "ACP":
            return meas.acp(f, d, rbw, c, p["acp_main"], p["acp_adj"], p["acp_spacing"])
        if self.meas == "OBW":
            return meas.obw(f, d, rbw, p["obw_pct"])
        if self.meas == "EBW":
            return meas.ebw(f, d, p["ebw_x"])
        if self.meas == "CN":
            return meas.cn(f, d, rbw, c, p["cn_cbw"], p["cn_off"], p["cn_nbw"])
        if self.meas == "HARM":
            return meas.harmonics(f, d, rbw, self.harm_f0 or c, p["harm_n"])
        if self.meas == "TOI":
            return meas.toi(f, d, rbw)
        return None

    def update_meas_widgets(self):
        on = self.meas is not None
        self.meas_hdr.setVisible(on)
        self.meas_tbl.setVisible(on)
        if on:
            self.meas_hdr.setText("Measurement:  %s" % MEAS_NAMES[self.meas])

    # markers -----------------------------------------------------------
    def mk_freq(self):
        if self.freqs is None:
            return self.center()
        return float(self.freqs[min(self.markers[self.mk].idx, len(self.freqs) - 1)])

    def set_mk_freq(self, f):
        m = self.markers[self.mk]
        m.on = True
        m.idx = self.idx_of(f)

    def idx_of(self, x):
        if self.freqs is not None and len(self.freqs) > 1:
            return int(np.argmin(np.abs(self.freqs - x)))
        return int(round((x - self.start) / max(self.span(), 1) * (self.points - 1)))

    def move_marker(self, n):
        m = self.markers[self.mk]
        m.on = True
        npts = len(self.freqs) if self.freqs is not None else self.points
        m.idx = max(0, min(npts - 1, m.idx + n))

    def select_marker(self, i):
        self.mk = i
        self.active = None
        self.show_active()

    def set_marker_on(self, on):
        m = self.markers[self.mk]
        m.on = on
        if on and self.trace is not None:
            m.idx = int(np.argmax(self.trace))
        self.redraw()

    def set_marker_delta(self, d):
        if self.mk == 0 and d:
            self.flash("Delta is relative to Marker 1 - select marker 2..4")
            return
        self.markers[self.mk].delta = d
        self.markers[0].on = True

    def markers_off(self):
        for m in self.markers:
            m.on = False
            m.delta = False
        self.cont_peak = False
        self.redraw()

    def mk_to(self, what):
        if not self.markers[self.mk].on or self.trace is None:
            self.flash("No active marker")
            return
        if self.zero_span and what != "ref":
            self.flash("Not in zero span (the marker is a time)")
            return
        f = self.mk_freq()
        if what == "cf":
            self.set_center(f)
        elif what == "start":
            self.set_start(f)
        elif what == "stop":
            self.set_stop(f)
        elif what == "fund":
            self.set_harm_f0(f)
            self.flash("Harmo Dist fundamental = %s" % fmt_freq(f, 3))
        elif what == "ref":
            self.set_ref(math.ceil(float(self.trace[self.markers[self.mk].idx])))

    def plot_clicked(self, ev):
        if self.freqs is None:
            return
        vb = self.plot.getPlotItem().vb
        pt = vb.mapSceneToView(ev.scenePos())
        m = self.markers[self.mk]
        m.on = True
        m.idx = max(0, min(len(self.freqs) - 1, self.idx_of(pt.x())))
        self.cont_peak = False
        self.redraw()
        self.render_menu()

    # peaks ----------------------------------------------------------------
    def find_peaks(self, d=None):
        d = self.trace if d is None else d
        if d is None or len(d) < 5:
            return []
        n = len(d)
        w = max(3, n // 80)
        cand = np.where((d[1:-1] >= d[:-2]) & (d[1:-1] > d[2:]) & (d[1:-1] > self.peak_thresh))[0] + 1
        peaks = []
        for i in cand:
            lo = d[max(0, i - w):i].min()
            hi = d[i + 1:min(n, i + w + 1)].min()
            if d[i] - min(lo, hi) >= self.peak_excursion or d[i] - max(lo, hi) >= self.peak_excursion:
                peaks.append(int(i))
        # suppress neighbours within w, keeping the strongest
        peaks.sort(key=lambda i: -d[i])
        kept = []
        for i in peaks:
            if all(abs(i - k) > w for k in kept):
                kept.append(i)
        return kept

    def peak_search(self):
        if self.trace is None:
            return
        m = self.markers[self.mk]
        m.on = True
        m.idx = int(np.argmax(self.trace))
        self.redraw()

    def next_peak(self):
        if self.trace is None:
            return
        m = self.markers[self.mk]
        cur = self.trace[m.idx] if m.on else 1e9
        lower = [i for i in self.find_peaks() if self.trace[i] < cur - 1e-9]
        if lower:
            m.on = True
            m.idx = lower[0]
            self.redraw()
        else:
            self.flash("No more peaks")

    def peak_lr(self, direction):
        if self.trace is None:
            return
        m = self.markers[self.mk]
        pk = sorted(self.find_peaks())
        cand = [i for i in pk if (i - m.idx) * direction > 0]
        if cand:
            m.on = True
            m.idx = cand[0] if direction > 0 else cand[-1]
            self.redraw()
        else:
            self.flash("No peak to the %s" % ("right" if direction > 0 else "left"))

    def set_cont_peak(self, on):
        self.cont_peak = on
        if on:
            self.peak_search()

    def set_peak_table(self, on):
        self.peak_table = on
        self.tbl.setVisible(on)
        self.tbl_hdr.setVisible(on)
        self.redraw()

    def set_peak_sort(self, s):
        self.peak_sort = s
        self.redraw()

    def set_waterfall(self, on):
        self.waterfall_on = on
        self.wf_plot.setVisible(on)
        self.wf = None

    def clear_wf(self):
        self.wf = None

    # ============================================================ auto / preset
    def preset(self):
        self.cancel_entry()
        self.active = None
        self.show_active()
        self.ref, self.div, self.ref_offset = 0.0, 10.0, 0.0
        self.send(":DISPlay:WINdow:TRACe:Y:SCALe:RLEVel 0")
        self.send(":DISPlay:WINdow:TRACe:Y:SCALe:PDIVision 10")
        self.set_rbw_auto(True)
        self.set_vbw_auto(True)
        self.set_att_auto(True)
        self.set_swt_auto(True)
        self.set_preamp(False)
        self.set_det("POS")
        self.points = 601
        self.markers_off()
        self.trace_mode = "Clear Write"
        self.mp = dict(MEAS_DEFAULTS)
        self.harm_f0 = None
        self.reset_trace()
        if self.tg_on:
            self.set_tg(False)
        self.select_meas(None)
        self.set_running(True)
        self.full_span()
        self.update_axes()
        self.open_menu("FREQ")
        self.flash("Preset")

    def auto_tune(self):
        """Full span, then zoom on the strongest signal (ignoring the 0 Hz LO feedthrough)."""
        if not self.worker:
            self.flash("Not connected")
            return
        self._auto_state = 1
        self._auto_skip = 1
        self.full_span()
        self.flash("Auto: searching full span…")

    def _auto_continue(self):
        d = self.live
        f = self.freqs
        mask = f > max(self.start, 2e6 + self.span() * 0.01)
        if not mask.any():
            self._auto_state = 0
            return
        i = int(np.argmax(np.where(mask, d, -999)))
        fpk, apk = float(f[i]), float(d[i])
        self._auto_state = 0
        self.set_ref(10 * math.ceil((apk + 10) / 10))
        self.set_span(max(self.span() / 50, 200e3))
        self.set_center(fpk)
        self.markers[0].on = True
        self.mk = 0
        self.cont_peak = True
        self.flash("Auto: %s  %.1f dBm" % (fmt_freq(fpk, 3), apk))

    # ============================================================ device comms
    def refresh_ports(self, scan=True):
        cur = self.port_combo.currentText()
        self.port_combo.clear()
        best = None
        self._found_rigol = False
        for res, desc, is_r in (list_resources() if scan else []):
            label = res + ("  (Rigol)" if is_r else "")
            self.port_combo.addItem(label, res)
            if is_r and best is None:
                best = label
                self._found_rigol = True
        self.port_combo.addItem(SIM_PORT, SIM_PORT)
        if cur and self.port_combo.findText(cur) >= 0:
            self.port_combo.setCurrentText(cur)
        elif best:
            self.port_combo.setCurrentText(best)
        elif cur:
            self.port_combo.setEditText(cur)

    def toggle_connect(self):
        if self.worker:
            self.disconnect_device()
        else:
            self.connect_device()

    def connect_device(self):
        if self.worker:
            return
        text = self.port_combo.currentText().strip()
        i = self.port_combo.findText(text)
        res = (self.port_combo.itemData(i) if i >= 0 else None) or resource_from_text(text)
        self.setFocus()                  # the keyboard goes back to the keypad / knob
        if not res:
            self.flash("Type the analyzer's IP address or VISA resource first")
            self.power.setChecked(False)
            return
        idx = self.model_combo.currentIndex()
        pref = "auto" if idx <= 0 else self.model_combo.currentText()
        if self.args.model in MODELS and pref == "auto":
            pref = self.args.model
        sim_model = pref if pref in MODELS else "DSA815"
        self.worker = DeviceWorker(res, pref, sim_model=sim_model)
        self.worker.sweep_ready.connect(self.on_sweep)
        self.worker.connected.connect(self.on_connected)
        self.worker.disconnected.connect(self.on_disconnected)
        self.worker.reply.connect(self.on_reply)
        self.worker.settings.connect(self.on_settings)
        self.worker.status.connect(lambda s: self.flash(s))
        self.worker.set_sweep(*self.sweep_tuple())
        self.worker.set_running(self.running)
        self.worker.start()
        self.pill.setText("Connecting…")
        self.power.setChecked(True)

    def disconnect_device(self):
        w = self.worker
        if w:
            self.worker = None
            w.stop()
            w.wait(5000)
            self.power.setChecked(False)
            self.pill.setText("Offline")
            self.render_menu()

    def push_all(self):
        """Send every instrument setting of the panel (after connecting or *RST)."""
        self.send(":INITiate:CONTinuous OFF")
        self.send(":DISPlay:WINdow:TRACe:Y:SCALe:RLEVel %g" % max(-100, min(self.ref - self.ref_offset, 20)))
        self.send(":DISPlay:WINdow:TRACe:Y:SCALe:PDIVision %g" % self.div)
        self.send(":SENSe:POWer:RF:ATTenuation:AUTO ON" if self.att is None else ":SENSe:POWer:RF:ATTenuation %d" % self.att)
        self.send(":SENSe:POWer:RF:GAIN:STATe %s" % ("ON" if self.preamp else "OFF"))
        self.send(":SENSe:BANDwidth:RESolution:AUTO ON" if self.rbw is None else ":SENSe:BANDwidth:RESolution %d" % self.rbw)
        self.send(":SENSe:BANDwidth:VIDeo:AUTO ON" if self.vbw is None else ":SENSe:BANDwidth:VIDeo %d" % self.vbw)
        self.send(":SENSe:DETector:FUNCtion %s" % self.det)
        self.send(":SENSe:SWEep:TIME:AUTO ON" if self.swt is None else ":SENSe:SWEep:TIME %g" % self.swt)
        if MODELS[self.model]["tg"]:
            self.send(":OUTPut:STATe %s" % ("ON" if self.tg_on else "OFF"))
        if self.worker:
            self.worker.set_sweep(*self.sweep_tuple())
            self.worker.resend_sweep()            # the frequency range and points too

    def _settings(self):
        return QSettings("Remote_TinySA_NanoVNA", "DSA815_Panel")

    def last_resource(self):
        return str(self._settings().value("resource", "") or "")

    def on_connected(self, model, idn):
        if self.sender() is not self.worker:
            return
        if self.worker.resource != SIM_PORT:
            self._settings().setValue("resource", self.worker.resource)
        self.model = model
        self.apply_model()
        sim = self.worker and self.worker.resource == SIM_PORT
        self.pill.setText("SIM" if sim else "Remote")
        self.flash("Connected: %s" % (idn or model))
        self.push_all()
        self.render_menu()

    def on_settings(self, d):
        """Values read back from the analyzer (auto RBW/VBW/Att/SWT, coerced range or points)."""
        if self.sender() is not self.worker:
            return
        self.act = d
        changed = False
        asked = d.get("asked")
        # only values read back for the sweep asked *now* may correct the panel; an older readback
        # arriving after a change must not undo it
        current = asked is not None and asked[2] == self.points and all(
            abs(a - b) <= 1 for a, b in zip(asked[:2], self.sweep_tuple()[:2]))
        if current and not self.zero_span and "start" in d and "stop" in d and d["stop"] > d["start"]:
            if abs(d["start"] - self.start) > 1 or abs(d["stop"] - self.stop) > 1:
                self.start, self.stop = float(d["start"]), float(d["stop"])     # coerced by the analyzer
                changed = True
        if current and "points" in d and d["points"] != self.points:
            self.points = int(d["points"])
            changed = True
        if changed and self.worker:
            self.worker.set_sweep(*self.sweep_tuple())
            self.update_axes()
        if self.zero_span:
            self.update_axes()
        self.update_info()
        self.render_menu()

    def on_disconnected(self, reason):
        w = self.sender()
        if w is not None:
            w.deleteLater()
        if w is not self.worker and self.worker is not None:
            return  # an old worker finishing after a reconnect
        self.worker = None
        self.power.setChecked(False)
        self.pill.setText("Offline")
        self.flash(reason, 6000)
        self.render_menu()

    def send(self, cmd, cb=None):
        if not self.worker:
            return
        token = None
        if cb:
            token = self.next_token
            self.next_token += 1
            self.tokens[token] = cb
        self.worker.send(cmd, token)

    def on_reply(self, token, result):
        cb = self.tokens.pop(token, None)
        if cb:
            cb(result)

    def push_sweep(self):
        self.reset_trace()
        self.wf = None
        if self.worker:
            self.worker.set_sweep(*self.sweep_tuple())
        self.update_axes()
        self.update_info()

    def apply_model(self):
        fmax = self.fmax()
        self.model_lbl.setText(self.model)
        self.range_lbl.setText("9 kHz - %g GHz" % (fmax / 1e9))
        if self.stop > fmax:
            self.set_range(self.start, fmax)

    def force_model(self, model):
        self.model = model
        self.apply_model()
        self.update_info()

    def instrument_reset(self):
        if not self.worker:
            self.flash("Not connected")
            return
        self.send("*RST")
        self.preset()
        self.push_all()
        self.flash("Instrument reset (*RST), panel settings sent again")

    def device_info(self):
        if not self.worker:
            self.flash("Not connected")
            return

        def show(idn):
            self.send(":SYSTem:OPTions?", lambda opts: self.text_dialog(
                "Device info", "*IDN?          %s\n:SYSTem:OPTions?  %s\n\nRead back:\n%s" % (
                    idn, opts, "\n".join("  %-8s %s" % kv for kv in sorted(self.act.items())))))
        self.send("*IDN?", show)

    def console(self):
        if not self.worker:
            self.flash("Not connected")
            return
        cmd, ok = QInputDialog.getText(self, "SCPI console",
                                       "SCPI command (a query ends with ?), e.g.  *IDN?   :SENS:FREQ:CENT?   :SYST:ERR?")
        if ok and cmd.strip():
            token = self.next_token
            self.next_token += 1
            self.tokens[token] = lambda r: self.text_dialog("> " + cmd.strip(), str(r) if r else "(no output)")
            self.worker.console(cmd.strip(), token)

    def text_dialog(self, title, text):
        d = QDialog(self)
        d.setWindowTitle(title)
        v = QVBoxLayout(d)
        t = QPlainTextEdit(text)
        t.setReadOnly(True)
        t.setFont(QFont("Consolas", 9))
        v.addWidget(t)
        d.resize(560, 380)
        d.exec()

    def device_capture(self):
        if not self.worker:
            self.flash("Not connected")
            return
        self.flash("Capturing the analyzer screen…")
        token = self.next_token
        self.next_token += 1
        self.tokens[token] = self.show_capture
        self.worker.capture(token)

    def show_capture(self, res):
        img = QImage.fromData(res) if isinstance(res, (bytes, bytearray)) else QImage()
        if img.isNull():
            self.flash("Screen capture not available on this firmware (%s)" % (res if isinstance(res, Exception) else "bad image"))
            return
        d = QDialog(self)
        d.setWindowTitle("%s screen" % self.model)
        v = QVBoxLayout(d)
        lbl = QLabel()
        lbl.setPixmap(QPixmap.fromImage(img))
        v.addWidget(lbl)
        sb = QPushButton("Save PNG…")
        sb.clicked.connect(lambda: self._save_img(img))
        v.addWidget(sb)
        d.exec()

    def _save_img(self, img):
        fn, _ = QFileDialog.getSaveFileName(self, "Save image", self.default_name("dsa815_screen", "png"), "PNG (*.png)")
        if fn:
            img.save(fn)

    # ============================================================ files
    def default_name(self, stem, ext):
        return "%s_%s.%s" % (stem, datetime.datetime.now().strftime("%Y%m%d_%H%M%S"), ext)

    def save_window_png(self):
        fn, _ = QFileDialog.getSaveFileName(self, "Save screenshot", self.default_name("dsa815_panel", "png"), "PNG (*.png)")
        if fn:
            self.grab().save(fn)
            self.flash("Saved " + os.path.basename(fn))

    def save_plot_png(self):
        fn, _ = QFileDialog.getSaveFileName(self, "Save plot", self.default_name("dsa815_plot", "png"), "PNG (*.png)")
        if fn:
            self.plot.grab().save(fn)
            self.flash("Saved " + os.path.basename(fn))

    def save_csv(self):
        if self.trace is None:
            self.flash("No data yet")
            return
        fn, _ = QFileDialog.getSaveFileName(self, "Save trace", self.default_name("dsa815_trace", "csv"), "CSV (*.csv)")
        if not fn:
            return
        with open(fn, "w", newline="") as fh:
            w = csv.writer(fh)
            a = self.act
            w.writerow(["# %s  RBW %s  VBW %s  Det %s  Att %s dB  Preamp %s  mode %s" % (
                self.model, fmt_bw(a.get("rbw")), fmt_bw(a.get("vbw")), DETECTORS.get(self.det, self.det),
                a.get("att", "?"), "On" if self.preamp else "Off", self.trace_mode)])
            w.writerow(["time_s" if self.zero_span else "freq_hz", "trace_dbm", "live_dbm"])
            for f, t, l in zip(self.freqs, self.trace, self.live):
                w.writerow(["%.9g" % f if self.zero_span else "%.0f" % f, "%.2f" % t, "%.2f" % l])
        self.flash("Saved " + os.path.basename(fn))

    def save_peaks_csv(self):
        pk = self.find_peaks()
        if not pk:
            self.flash("No peaks")
            return
        fn, _ = QFileDialog.getSaveFileName(self, "Save peaks", self.default_name("dsa815_peaks", "csv"), "CSV (*.csv)")
        if fn:
            with open(fn, "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["time_s" if self.zero_span else "freq_hz", "dbm"])
                for i in sorted(pk):
                    x = "%.9g" % self.freqs[i] if self.zero_span else "%.0f" % self.freqs[i]
                    w.writerow([x, "%.2f" % self.trace[i]])

    def save_meas_csv(self):
        if not self.meas_res or not self.meas_res.get("rows"):
            self.flash("No measurement result (Meas)")
            return
        fn, _ = QFileDialog.getSaveFileName(self, "Save measurement", self.default_name("dsa815_meas", "csv"), "CSV (*.csv)")
        if fn:
            with open(fn, "w", newline="") as fh:
                w = csv.writer(fh)
                w.writerow(["# %s  %s  center %s  span %s" % (self.model, MEAS_NAMES[self.meas],
                                                              fmt_freq(self.center()), fmt_freq(self.span()))])
                w.writerow(["item", "value"])
                for k, v in self.meas_res["rows"]:
                    w.writerow([k, v])
                if self.meas_res.get("warn"):
                    w.writerow(["warning", self.meas_res["warn"]])
            self.flash("Saved " + os.path.basename(fn))

    def load_ref_csv(self):
        fn, _ = QFileDialog.getOpenFileName(self, "Load reference trace", "", "CSV (*.csv)")
        if not fn:
            return
        fs, ds = [], []
        is_time = False
        with open(fn) as fh:
            for row in csv.reader(fh):
                if row and row[0].strip() == "time_s":     # saved in zero span
                    is_time = True
                try:
                    fs.append(float(row[0]))
                    ds.append(float(row[1]))
                except (ValueError, IndexError):
                    continue
        if fs:
            self.ref_trace = (np.array(fs), np.array(ds), is_time)
            if is_time != self.zero_span:
                self.flash("Reference loaded: shown in %s" % ("zero span" if is_time else "frequency sweeps"))
            self.ref_trace_on = True
            self.redraw()

    # ============================================================ data path
    def on_sweep(self, freqs, vals, dt, asked):
        if self.sender() is not self.worker:
            return
        want = self.sweep_tuple()
        if any(abs(a - b) > 1 for a, b in zip(asked[:2], want[:2])):
            return  # stale sweep from before a settings change
        if asked[2] != self.points:
            return  # stale sweep from before a points change
        if len(vals) != self.points and getattr(self, "_npts_warned", None) != (self.points, len(vals)):
            # e.g. a firmware that sends at most 601 points whatever the Points setting
            self._npts_warned = (self.points, len(vals))
            self.flash("The analyzer sends %d points per trace (Points = %d)" % (len(vals), self.points), 6000)
        d = vals + self.ref_offset
        self.freqs = freqs
        self.freqs_is_time = asked[0] == asked[1]
        self.live = d
        self.swt_loop = dt
        self.sweep_count += 1
        if self.trace is None or len(self.trace) != len(d):
            self.trace = d.copy()
            self.avg_count = 1
        elif self.trace_mode == "Clear Write":
            self.trace = d
        elif self.trace_mode == "Max Hold":
            self.trace = np.maximum(self.trace, d)
        elif self.trace_mode == "Min Hold":
            self.trace = np.minimum(self.trace, d)
        elif self.trace_mode == "Average":
            # average in power (linear), like a real analyzer's power average
            self.avg_count = min(self.avg_count + 1, self.avg_n)
            lin = 10 ** (self.trace / 10)
            lin += (10 ** (d / 10) - lin) / self.avg_count
            self.trace = 10 * np.log10(lin)
        # View: keep trace

        if getattr(self, "_auto_state", 0) == 1 and not self.zero_span:
            self._auto_continue()
            return
        if self.cont_peak:
            m = self.markers[self.mk]
            m.on = True
            m.idx = int(np.argmax(self.trace))

        if self.waterfall_on:
            if self.wf is None or self.wf.shape[1] != len(d) or self.wf.shape[0] != self.wf_rows:
                self.wf = np.full((self.wf_rows, len(d)), -130.0)
            self.wf = np.roll(self.wf, 1, axis=0)
            self.wf[0] = d
            x0, x1 = float(freqs[0]), float(freqs[-1])
            self.wf_img.setImage(self.wf.T, autoLevels=False,
                                 levels=(self.ref - 10 * self.div, self.ref))
            self.wf_img.setRect(pg.QtCore.QRectF(x0, 0, max(x1 - x0, 1e-9), self.wf_rows))
            self.wf_plot.setXRange(x0, x1, padding=0)
            self.wf_plot.setYRange(0, self.wf_rows, padding=0)
            self.wf_plot.getPlotItem().vb.invertY(True)
        try:
            self.meas_res = self.compute_meas()
        except Exception as e:                       # a measurement must never stop the sweep
            self.meas_res = dict(rows=[], regions=[], lines=[], points=[], warn="Measurement error: %s" % e)
        vx0, vx1 = self.plot.getPlotItem().vb.viewRange()[0]
        x0, x1 = self._x_range()
        if abs(vx0 - x0) > 1e-9 * max(1.0, abs(x1)) or abs(vx1 - x1) > 1e-9 * max(1.0, abs(x1)):
            self.update_axes()                        # e.g. zero span: time axis from the real sweep time
        self.redraw()
        self.i_swt.setText("SWT  %s   (%.0f ms)" % (fmt_time(self.act.get("swt", dt)), dt * 1e3))

    def _x_range(self):
        if self.zero_span:
            if self.freqs is not None and self.freqs_is_time and self.freqs[-1] > 0:
                return 0.0, float(self.freqs[-1])
            return 0.0, self._swt_now()
        return self.start, self.stop

    def update_axes(self):
        bot = self.ref - 10 * self.div
        x0, x1 = self._x_range()
        pi = self.plot.getPlotItem()
        pi.setXRange(x0, x1, padding=0)
        pi.setYRange(bot, self.ref, padding=0)
        ticks = [(self.ref - i * self.div, "%g" % (self.ref - i * self.div)) for i in range(11)]
        pi.getAxis("left").setTicks([ticks, []])
        for i in range(11):
            self.vgrid[i].setValue(x0 + i * (x1 - x0) / 10)
            self.hgrid[i].setValue(bot + i * self.div)
        if self.waterfall_on and self.wf is not None:
            self.wf_img.setLevels((bot, self.ref))
        self.update_info()
        self.redraw()

    def redraw(self):
        if self.trace is not None and self.freqs is not None:
            bot = self.ref - 10 * self.div
            self.curve.setData(self.freqs, np.clip(self.trace, bot - 1, self.ref + 1))
        else:
            self.curve.setData([], [])
        rx = self._ref_visible()
        if rx is not None:
            self.ref_curve.setData(*rx)
        else:
            self.ref_curve.setData([], [])

        # markers
        xs, ys = [], []
        for i, (m, t) in enumerate(zip(self.markers, self.mk_text)):
            if m.on and self.trace is not None:
                m.idx = min(m.idx, len(self.trace) - 1)
                x, y = self.freqs[m.idx], min(self.trace[m.idx], self.ref)
                xs.append(x)
                ys.append(y)
                t.setText(("Δ" if m.delta else "") + str(i + 1))
                t.setColor("#7fd0ff" if i == self.mk else "w")
                t.setPos(x, y)
                t.show()
            else:
                t.hide()
        self.mk_scatter.setData(xs, ys)

        # peak labels / table
        for t in self.pk_text:
            self.plot.removeItem(t)
        self.pk_text = []
        if self.peak_table and self.trace is not None:
            pk = self.find_peaks()[:10]
            order = sorted(pk) if self.peak_sort == "Freq" else sorted(pk, key=lambda i: -self.trace[i])
            for n, i in enumerate(order):
                t = pg.TextItem(str(n + 1), color="#ffffff", anchor=(0.5, 1.2))
                t.setPos(self.freqs[i], min(self.trace[i], self.ref))
                self.plot.addItem(t)
                self.pk_text.append(t)
            rows = []
            for n, i in enumerate(order):
                # &nbsp; keeps "106.463252 MHz" / "-56.34 dBm" on one line
                rows.append((n + 1, self.fmt_x(self.freqs[i]).replace(" ", "&nbsp;"),
                             ("%.2f dBm" % self.trace[i]).replace(" ", "&nbsp;")))
            html = ['<table width="100%" cellspacing="0" cellpadding="1" style="color:#e8e8e8;font-size:8.5pt">',
                    '<tr style="font-weight:bold"><td width="8%">&nbsp;&nbsp;Peak</td><td width="25%">X&nbsp;Axis</td><td width="17%">Amp</td>'
                    '<td width="8%">&nbsp;&nbsp;Peak</td><td width="25%">X&nbsp;Axis</td><td width="17%">Amp</td></tr>']
            for r in range(5):
                cells = ""
                for c in (r, r + 5):
                    if c < len(rows):
                        cells += "<td>&nbsp;&nbsp;%d</td><td>%s</td><td>%s</td>" % rows[c]
                    else:
                        cells += "<td></td><td></td><td></td>"
                html.append("<tr>%s</tr>" % cells)
            html.append("</table>")
            self.tbl.setText("".join(html))

        self.draw_meas()

        # big readout
        m = self.markers[self.mk]
        if m.on and self.trace is not None:
            f, a = self.freqs[m.idx], self.trace[m.idx]
            if m.delta and self.markers[0].on:
                m0 = self.markers[0]
                df = f - self.freqs[m0.idx]
                da = a - self.trace[m0.idx]
                txt = "ΔMarker %d<br>%s%s<br>%+.2f dB" % (self.mk + 1, "+" if df >= 0 else "", self.fmt_x(df), da)
                self.mkr_hdr.setText("ΔMkr%d  %s  %+.2f dB" % (self.mk + 1, self.fmt_x(df), da))
            else:
                txt = "Marker %d<br>%s<br>%.2f dBm" % (self.mk + 1, self.fmt_x(f), a)
                self.mkr_hdr.setText("Marker%d  %s  %.2f dBm" % (self.mk + 1, self.fmt_x(f), a))
            self.big_mk.setText(txt)
            self.big_mk.adjustSize()
            self.big_mk.show()
        else:
            self.big_mk.hide()
            self.mkr_hdr.setText("")
        self.update_status()

    def _ref_visible(self):
        """The part of the reference trace inside the plot (same domain only: Hz or seconds).
        Points far outside the view make Qt draw garbage, so they are cut."""
        if not (self.ref_trace_on and self.ref_trace is not None) or self.ref_trace[2] != self.zero_span:
            return None
        x, y = self.ref_trace[0], self.ref_trace[1]
        x0, x1 = self._x_range()
        i0 = max(0, int(np.searchsorted(x, x0)) - 1)
        i1 = min(len(x), int(np.searchsorted(x, x1)) + 1)
        if i1 - i0 < 2:
            return None
        return x[i0:i1], y[i0:i1]

    def draw_meas(self):
        """Channel bands, edge lines and diamonds on the plot + the results table."""
        r = self.meas_res if self.meas else None
        regions = r["regions"] if r else []
        lines = r["lines"] if r else []
        pts = r["points"] if r else []
        for i, item in enumerate(self.meas_regions):
            if i < len(regions):
                item.setRegion(regions[i])
                item.show()
            else:
                item.hide()
        for i, ln in enumerate(self.meas_lines):
            if i < len(lines):
                ln.setValue(lines[i])
                ln.show()
            else:
                ln.hide()
        self.meas_pts.setData([p[0] for p in pts], [min(p[1], self.ref) for p in pts])
        if not self.meas:
            return
        if not r:
            self.meas_tbl.setText('<span style="color:#9a9a9a">&nbsp;&nbsp;waiting for a sweep…</span>')
            return
        rows = r["rows"]
        half = (len(rows) + 1) // 2
        html = ['<table width="100%" cellspacing="0" cellpadding="1" style="color:#e8e8e8;font-size:8.5pt">']
        for i in range(half):
            cells = ""
            for j in (i, i + half):
                if j < len(rows):
                    k, v = rows[j]
                    cells += ('<td width="22%%">&nbsp;&nbsp;%s</td><td width="28%%" style="color:#ffd166">%s</td>'
                              % (escape(k).replace(" ", "&nbsp;"), escape(v).replace(" ", "&nbsp;")))
                else:
                    cells += "<td></td><td></td>"
            html.append("<tr>%s</tr>" % cells)
        html.append("</table>")
        if r.get("warn"):
            html.append('<div style="color:#ff8c69;font-size:8pt">&nbsp;&nbsp;⚠ %s</div>' % escape(r["warn"]))
        self.meas_tbl.setText("".join(html))

    def update_info(self):
        a = self.act
        self.i_center.setText("Center Freq  %s" % fmt_freq(self.center(), 3))
        self.i_span.setText("Span  %s" % ("Zero Span" if self.zero_span else fmt_freq(self.span(), 3)))
        self.i_rbw.setText("<span style='color:%s'>●</span> RBW %s  <span style='color:%s'>●</span> VBW %s" % (
            "#e04040" if self.rbw is not None else "#777", fmt_bw(a.get("rbw", self.rbw)),
            "#e04040" if self.vbw is not None else "#777", fmt_bw(a.get("vbw", self.vbw))))
        self.i_pts.setText("%d pts" % self.points)
        att = ("Auto %s dB" % a["att"] if "att" in a else "Auto") if self.att is None else "%d dB" % self.att
        self.ref_lbl.setText("Ref %.2f dBm   %g dB/div   Att %s   %s%s%s" % (
            self.ref, self.div, att.replace(".0 dB", " dB"), DETECTORS.get(self.det, self.det),
            "   PA On" if self.preamp else "",
            ("   Offset %+.1f dB" % self.ref_offset) if self.ref_offset else ""))
        self.update_status()

    def update_status(self):
        s = self.status_items
        on = "color:#ffd166"
        a = self.act

        def item(k, top, val, hi=False):
            s[k].setText("<div style='%s'>%s<br><b>%s</b></div>" % (on if hi else "", top, val))
        tm = {"Clear Write": "Clr", "Max Hold": "Max", "Min Hold": "Min", "Average": "Avg", "View": "View"}[self.trace_mode]
        item("TRC", "TRACE", tm, self.trace_mode != "Clear Write")
        item("SWP", "SWEEP", "Cont" if self.running else "Hold", not self.running)
        item("ATT", "ATT", ("A%d" % a["att"] if "att" in a else "A") if self.att is None else str(self.att), self.att is not None)
        rbw = a.get("rbw", self.rbw)
        item("RBW", "RBW", "%g k" % (rbw / 1e3) if rbw else "A", self.rbw is not None)
        item("DET", "DET", {"POS": "Pk", "NEG": "-Pk", "SAMP": "Smp", "NORM": "Nor", "RMS": "RMS", "VAV": "VAv"}.get(self.det, self.det),
             self.det != "POS")
        item("PRE", "PREAMP", "On" if self.preamp else "Off", self.preamp)
        item("MEAS", "MEAS", {"TPOW": "TPwr", "ACP": "ACP", "CHP": "ChPw", "OBW": "OBW", "EBW": "EBW",
                              "CN": "C/N", "HARM": "Harm", "TOI": "TOI"}.get(self.meas, "Off"), self.meas is not None)

    def tick(self):
        self.clock_lbl.setText(datetime.datetime.now().strftime("%H:%M:%S  %Y-%m-%d"))

    def show_help(self):
        QMessageBox.information(self, "Help", (
            "<b>Rigol DSA815 Front Panel</b><br><br>"
            "<b>Hard keys</b> (FREQ, SPAN, AMPT, …) open a menu on the right of the screen.<br>"
            "<b>Softkeys</b>: click the grey keys or the on-screen labels (F1–F7 also work).<br>"
            "A parameter softkey makes it the <i>active function</i>:<br>"
            "&nbsp;• <b>Knob</b>: hover and use the mouse wheel, or click-drag (Up/Down keys too)<br>"
            "&nbsp;• <b>Arrows</b>: coarse steps (PgUp/PgDn)<br>"
            "&nbsp;• <b>Keypad</b>: type a number (PC keyboard works), then pick a unit softkey or Enter<br>"
            "&nbsp;• <b>Esc</b> cancels; <b>Back</b> deletes a digit<br><br>"
            "With no active function the knob moves the selected marker.<br>"
            "Click on the plot to drop the selected marker there.<br><br>"
            "<b>Meas</b> picks a measurement (T-Power, ACP, Chan Pwr, OBW, EBW, C/N, Harmo Dist, TOI);<br>"
            "<b>Meas Setup</b> shows its settings. They are computed on the PC from the trace,<br>"
            "so they also work without the AMK option. Use the RMS detector for powers.<br><br>"
            "<b>Auto</b> finds the strongest signal and zooms on it. <b>Run/Hold</b> freezes the trace.<br>"
            "<b>System → SCPI Console</b> sends raw SCPI commands.<br>"
            "While the panel is connected the analyzer is in remote mode; press <b>Esc</b> on it to return to local."))

    def closeEvent(self, e):
        self.disconnect_device()
        super().closeEvent(e)


def main():
    ap = argparse.ArgumentParser(description=APP_NAME)
    ap.add_argument("--sim", action="store_true", help="use the built-in simulator")
    ap.add_argument("--resource", help="VISA resource or IP address, e.g. 192.168.1.50")
    ap.add_argument("--model", default="auto", choices=["auto"] + list(MODELS))
    ap.add_argument("--screenshot", help=argparse.SUPPRESS)
    args = ap.parse_args()

    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setStyleSheet(QSS)
    w = FrontPanel(args)
    w.resize(1500, 800)          # size used if the window is ever restored
    if args.screenshot:
        w.resize(int(os.environ.get("SNAP_W", "1500")), int(os.environ.get("SNAP_H", "860")))
        w.show()
    else:
        w.showMaximized()        # full screen at start-up (see keep_full_screen)
    demo = os.environ.get("DEMO")
    if demo:
        def run_demo():
            setups = {
                "acp": lambda: (w.set_center(650e6), w._mp("acp_main", 7.6e6), w._mp("acp_adj", 7.6e6),
                                w._mp("acp_spacing", 8e6), w.select_meas("ACP"), w.set_meas_avg(True)),
                "chp": lambda: (w.set_center(650e6), w._mp("chp_bw", 7.6e6), w._mp("chp_span", 12e6),
                                w.select_meas("CHP")),
                "obw": lambda: (w.set_center(650e6), w.set_span(10e6), w.select_meas("OBW")),
                "ebw": lambda: (w.set_center(100e6), w.set_span(200e3), w.select_meas("EBW")),
                "cn": lambda: (w.set_center(650e6), w._mp("cn_cbw", 7.6e6), w._mp("cn_nbw", 2e6),
                               w._mp("cn_off", 15e6), w.select_meas("CN")),
                "harm": lambda: (w.set_harm_f0(100e6), w.select_meas("HARM")),
                "toi": lambda: (w.set_center(433.95e6), w.set_span(500e3), w.set_rbw(1e3), w.select_meas("TOI")),
                "tpow": lambda: (w.set_center(947.4e6), w.set_rbw(1e6), w.set_swt(10e-3), w.select_meas("TPOW")),
                "fm": lambda: (w.set_center(98e6), w.set_span(20e6), w.set_peak_table(True)),
            }
            if demo in setups:
                setups[demo]()
                w.open_menu("MEAS_SETUP" if demo != "fm" else "MKR_FN")
        QTimer.singleShot(800, run_demo)
    if args.screenshot:
        def snap():
            w.grab().save(args.screenshot)
            app.quit()
        QTimer.singleShot(int(os.environ.get("SNAP_MS", "4000")), snap)
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
