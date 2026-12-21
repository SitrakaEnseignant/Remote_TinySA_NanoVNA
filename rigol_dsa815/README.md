# Rigol DSA815 Front Panel

![screenshot](docs/dsa815_harmonics.png)

Bench-analyzer style Windows remote panel for the Rigol DSA800 series (DSA815, DSA815-TG, DSA832,
DSA875), over LAN or USB (SCPI through VISA). Same front panel as `../tinysa_panel`, with the
**Meas** and **Meas Setup** keys working: T-Power, ACP, Chan Pwr, OBW, EBW, C/N Ratio, Harmo Dist, TOI.

## Run
1. Install Python 3.10+ from python.org (tick "Add to PATH").
2. Double-click `run.bat` (installs PyQt6, pyqtgraph, numpy, pyvisa, pyvisa-py on first run).
   - `run_simulator.bat` runs it without hardware (built-in DSA815 simulator).
   - `build_exe.bat` makes a standalone `dist\DSA815_Panel.exe`.
   - `run_tests.bat` runs the tests (simulator only).

Command line: `python dsa_panel.py [--sim] [--resource 192.168.1.50 | USB0::0x1AB1::...::INSTR] [--model DSA815|DSA815-TG|...]`

## Connecting
- **LAN (easiest, no driver)**: on the DSA, System -> I/O Setting -> LAN: set or read the IP address.
  Type the IP in the *Instrument* box (bottom left) and press the power key.
  pyvisa-py talks to it directly (`TCPIP0::<ip>::INSTR`).
- **USB**: needs a VISA library that has the USBTMC driver: NI-VISA, Keysight IO Libraries, or
  Rigol UltraSigma (which installs NI-VISA). The DSA then appears as
  `USB0::0x1AB1::0x0960::DSA8A...::INSTR` in the list (⟳ rescans). Without such a VISA, use LAN.
- The model is read from `*IDN?`; a TG unit is recognised from `:SYSTem:OPTions?`. It can be forced
  with the *Model* list or System -> Model.
- While connected the DSA is in remote mode and its keys are locked: press **Esc** on the DSA to
  get back to local. Closing the panel restores continuous sweeping.

## Using it
- **Hard keys** (FREQ, SPAN, AMPT, BW/Det, Sweep, Trace, TG, Marker, Peak, Meas, Meas Setup...)
  open softkey menus on the screen. **Softkeys**: grey keys, on-screen labels, or F1-F7.
- **Knob**: hover + mouse wheel, or click-drag (Up/Down keys). **Arrows**: coarse steps (PgUp/PgDn).
- **Keypad / PC keyboard**: type a value, then a unit softkey or Enter.
- Click the trace to drop the selected marker. **Auto** zooms on the strongest signal.
  **Run/Hold** freezes the sweep, Sweep -> Single takes one sweep.
- **Meas**: choose a measurement; its **Meas Setup** menu opens (Meas Off to stop).
  The channels / limits are drawn on the trace and the results are shown under it;
  Storage -> Save Meas CSV saves them.
- **System -> SCPI Console** sends any SCPI command (a write is followed by `:SYSTem:ERRor?`).
  **Capture -> Device Screen** asks the DSA for its screen (`:PRIVate:SNAP? BMP`, undocumented:
  may not work on every firmware).

### Measurements
They are computed on the PC from the trace (601-3001 points), so they also work on a DSA without
the AMK option. Choosing a measurement sets what it needs (RMS detector for powers, span from the
setup, zero span for T-Power, narrow RBW + 3001 points for Harmo Dist); everything can be changed after.

| Meas | Meas Setup | Result |
|---|---|---|
| Chan Pwr | Integ BW, Chan Span | power in the band, density dBm/Hz |
| ACP | Main CH BW, Adj CH BW, Adj CH Spacing | main power, lower / upper dBm and dBc |
| OBW | Power Ratio (99 %), Span | occupied bandwidth, frequency error, total power |
| EBW | X dB (-10 dB) | bandwidth X dB below the peak |
| C/N Ratio | Carrier BW, Offset Freq, Noise BW | C/N (noise scaled to the carrier BW) |
| Harmo Dist | Fundamental (or = Peak), No. of Harm (2-10) | each harmonic dBm / dBc, THD % |
| TOI | Span, Center Tones | tones, IM3 products, TOI lower / upper |
| T-Power | Power Type (Peak / Average / RMS), Start / Stop Line | power between the time lines (zero span) |

Band powers: each point holds the power through the RBW filter, so a band = sum of
P x point spacing / (RBW x 1.0645) (Gaussian filter noise bandwidth); points cut by a band edge
count in part. Use the RMS detector and Meas Avg for noise-like signals. Warnings are shown when the
points are farther apart than the RBW, when a channel leaves the span, when the noise floor widens
the OBW, or when a harmonic is less than 10 dB above the noise (shown with `<`).

## Protocol notes
- Single sweeps: `:INITiate:CONTinuous OFF`, then for each trace `:INITiate:IMMediate`, `*OPC?`
  polled until it answers 1 (on the DSA800 it does not wait: 0 while sweeping), then
  `:TRACe:DATA? TRACE1` (ASCII, `#9nnnnnnnnn` header + comma-separated dBm values).
  A setting changed during a long sweep is applied at once (the sweep restarts).
- If the firmware sends fewer points than the Points setting (the Programming Guide says
  "up to 601 points"), the panel uses what it gets and says so.
- Sent to the DSA: start/stop (or zero span + centre), points, RBW/VBW (auto or value), detector,
  attenuation (auto or value), preamp, reference level, scale, sweep time, TG output and level.
  Read back after each change: start, stop, RBW, VBW, attenuation, sweep time, detector, points.
- In the app: ref offset, trace modes (max/min hold, power average, view), markers, peak table,
  waterfall, measurements.
- TG (DSA815-TG...): output on/off and level -40..0 dBm. A TG unit is recognised by its answer to
  `:SOURce:POWer:LEVel:IMMediate:AMPLitude?` (a unit without TG answers `N/A`).
- Disconnecting restores continuous sweeping and, with NI-VISA / Keysight VISA, gives the keys
  back (go to local); otherwise press Esc on the DSA.

## Tests
`run_tests.bat` runs them all (or one by one):
- `python tests/test_meas.py`: measurement maths against known answers
- `python tests/test_scpi_sim.py`: SCPI parser, every command the panel sends, the worker thread
- `python tests/test_visa_lan.py`: the real network path (pyvisa, pyvisa-py, VXI-11 portmapper,
  links, chunked reads, binary blocks, timeouts, long sweeps, TG detection) against
  `tests/vxi11_server.py`, a VXI-11 instrument around the simulator
- `python tests/test_panel_offscreen.py [--lan]`: the real panel, offscreen: every softkey of every
  menu, each measurement checked against the simulated signals, long sweeps, 601-point firmware,
  screenshots in the temp folder; `--lan` does it all through the network path, plus typing the
  address + Enter and reconnecting at the next start

`python tests/vxi11_server.py` alone is a fake DSA815 on the network: start it, then connect the
panel to `127.0.0.1` to try the LAN connection without the analyzer.

The simulator has: 100 MHz at -20 dBm with harmonics (-35, -45, -52, -60, -66 dBc), FM stations,
two tones at 433.90 / 434.00 MHz (-25 dBm) with IM3 at -85 dBm (TOI +5 dBm), a 7.6 MHz DVB-T
channel at 650 MHz (-10 dBm, shoulders -40 dBc), a GSM burst at 947.4 MHz (-50 dBm, 577 us / 4.615 ms),
noise -135 dBm/Hz + attenuation (-152 with preamp).

## Files
- `dsa_panel.py` - UI, menus, trace processing, Meas / Meas Setup (built from `tinysa_panel.py`)
- `dsa_device.py` - VISA/SCPI transport, DSA800 simulator, worker thread
- `meas.py` - the measurements (pure numpy functions)
- `widgets.py` - painted knob, power key, connectors (same as the tinySA panel)

---

## Résumé en français
Panneau de commande à distance du **Rigol DSA815** (et DSA815-TG, DSA832, DSA875), même interface
que `tinysa_panel`. **Meas** et **Meas Setup** fonctionnent (T-Power, ACP, Puissance canal, OBW, EBW,
C/N, Distorsion harmonique, TOI) : les calculs sont faits sur le PC à partir de la trace, donc
**sans l'option AMK**.
- Lancer : `run.bat` (ou `run_simulator.bat` pour essayer sans l'appareil).
- Connexion la plus simple : câble réseau, l'adresse IP du DSA (System -> I/O Setting -> LAN) tapée
  dans la case *Instrument* en bas à gauche, puis la touche marche. En USB il faut un VISA
  (NI-VISA, Keysight IO Libraries ou UltraSigma de Rigol).
- Pendant la connexion le DSA est verrouillé (mode remote) : touche **Esc** du DSA pour reprendre la main.
- Choisir une mesure dans **Meas** ouvre son **Meas Setup** ; les canaux sont dessinés sur la trace
  et les résultats s'affichent dessous (Storage -> Save Meas CSV pour les enregistrer).
- Pour essayer la connexion réseau sans l'appareil : `python tests/vxi11_server.py` (un faux DSA815
  sur le réseau), puis `127.0.0.1` dans la case *Instrument*. `run_tests.bat` lance tous les tests.
- La capture de l'écran du DSA (Capture -> Device Screen) utilise une commande non documentée :
  elle peut ne pas marcher selon le firmware. Le générateur suivant (TG) n'a pas été essayé sur un vrai appareil.
