"""A VXI-11 LAN instrument (what the DSA800 speaks on its LAN port) around the DSA800 simulator.

With it the panel goes through the real network path - pyvisa, pyvisa-py, portmapper, RPC
create_link / device_write / device_read in chunks, termination characters, IEEE blocks,
timeouts - exactly as with an analyzer on the network, but without one.
Written from the VXI-11 / ONC RPC specifications, independently of the pyvisa-py client.

Standalone:  python tests/vxi11_server.py [--model DSA815] [--max-recv 4096]
then connect the panel to 127.0.0.1 (or to the address printed if port 111 is not free).
"""
import argparse
import os
import socket
import socketserver
import struct
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import dsa_device as dd  # noqa: E402

PMAP_PROG, PMAP_VERS, PMAP_PORT = 100000, 2, 111
CORE_PROG, CORE_VERS = 0x0607AF, 1
# Device_ErrorCode
ERR_NONE, ERR_INVALID_LINK, ERR_NOT_SUPPORTED, ERR_IO_TIMEOUT = 0, 4, 8, 15
# read reasons and flags
RX_REQCNT, RX_CHR, RX_END = 1, 2, 4
FLAG_TERMCHR = 128


# ---------------------------------------------------------------- XDR helpers
class Reader:
    def __init__(self, data):
        self.d, self.i = data, 0

    def u32(self):
        v = struct.unpack_from(">I", self.d, self.i)[0]
        self.i += 4
        return v

    def i32(self):
        v = struct.unpack_from(">i", self.d, self.i)[0]
        self.i += 4
        return v

    def opaque(self):
        n = self.u32()
        v = self.d[self.i:self.i + n]
        self.i += (n + 3) & ~3
        return bytes(v)


def u32(v):
    return struct.pack(">I", v & 0xFFFFFFFF)


def opaque(b):
    return u32(len(b)) + b + b"\0" * ((4 - len(b) % 4) % 4)


def recv_record(sock):
    """One RPC record (record marking: 4-byte header, top bit = last fragment)."""
    out = b""
    while True:
        hdr = _recv_n(sock, 4)
        if hdr is None:
            return None
        (x,) = struct.unpack(">I", hdr)
        frag = _recv_n(sock, x & 0x7FFFFFFF)
        if frag is None:
            return None
        out += frag
        if x & 0x80000000:
            return out


def _recv_n(sock, n):
    buf = b""
    while len(buf) < n:
        c = sock.recv(n - len(buf))
        if not c:
            return None
        buf += c
    return buf


def send_record(sock, data):
    sock.sendall(u32(0x80000000 | len(data)) + data)


def reply(xid, body=b"", accept_stat=0):
    # xid, REPLY, MSG_ACCEPTED, verifier AUTH_NONE, accept_stat
    return u32(xid) + u32(1) + u32(0) + u32(0) + u32(0) + u32(accept_stat) + body


# ---------------------------------------------------------------- the instrument
class Instrument:
    """Message layer: lines in, responses out, like the analyzer's SCPI parser."""

    def __init__(self, model="DSA815"):
        self.sim = dd.SimInstrument(model)
        self.lock = threading.Lock()
        self.inbuf = b""
        self.out = b""
        self.log = []            # every command line received
        self.errors = []         # commands that left an error in :SYSTem:ERRor?
        self.stale_reads = 0     # :TRACe:DATA? while a single sweep was still running
        self.opc_polls = 0

    def write(self, data):
        with self.lock:
            self.inbuf += data
            while b"\n" in self.inbuf:
                line, self.inbuf = self.inbuf.split(b"\n", 1)
                cmd = line.decode("ascii", "replace").strip()
                if cmd:
                    self._command(cmd)

    def _command(self, cmd):
        self.log.append(cmd)
        up = cmd.upper()
        if up.startswith(":PRIV") and "SNAP" in up:
            img = self.sim.read_raw_block(cmd)
            self.out += b"#9%09d" % len(img) + img + b"\n"
            return
        if up.startswith(":TRAC") and "DATA?" in up and self.sim.pending is not None and \
                time.monotonic() < self.sim.busy_until:
            self.stale_reads += 1
        if up == "*OPC?":
            self.opc_polls += 1
        n0 = len(self.sim.errors)
        if "?" in cmd:
            self.out += self.sim.query(cmd).encode() + b"\n"
        else:
            self.sim.write(cmd)
        if len(self.sim.errors) > n0:
            self.errors.append("%s -> %s" % (cmd, self.sim.errors[-1]))

    def read(self, size, timeout_ms, termchar):
        t_end = time.monotonic() + timeout_ms / 1000.0
        while True:
            with self.lock:
                if self.out:
                    n = min(size, len(self.out))
                    reason = 0
                    if termchar is not None:
                        k = self.out.find(bytes([termchar]), 0, n)
                        if k >= 0:
                            n, reason = k + 1, RX_CHR
                    chunk, self.out = self.out[:n], self.out[n:]
                    if not self.out:
                        reason |= RX_END
                    elif not reason and n == size:
                        reason = RX_REQCNT
                    return ERR_NONE, reason, chunk
            if time.monotonic() >= t_end:
                return ERR_IO_TIMEOUT, 0, b""
            time.sleep(0.001)

    def clear(self):
        with self.lock:
            self.inbuf = self.out = b""


# ---------------------------------------------------------------- RPC servers
class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        while True:
            rec = recv_record(sock)
            if rec is None:
                return
            r = Reader(rec)
            xid = r.u32()
            r.u32()                      # CALL
            r.u32()                      # rpc version 2
            prog, vers, proc = r.u32(), r.u32(), r.u32()
            r.u32(), r.opaque()          # credentials
            r.u32(), r.opaque()          # verifier
            send_record(sock, self.server.owner.dispatch(xid, prog, vers, proc, r))


class _TCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class VXI11Server:
    def __init__(self, model="DSA815", max_recv=4096, use_portmapper=True):
        self.inst = Instrument(model)
        self.max_recv = max_recv
        self.links = set()
        self.next_link = 1
        self.core = _TCPServer(("127.0.0.1", 0), _Handler)
        self.core.owner = self
        self.core_port = self.core.server_address[1]
        self.pmap = None
        if use_portmapper:
            try:
                self.pmap = _TCPServer(("127.0.0.1", PMAP_PORT), _Handler)
                self.pmap.owner = self
            except OSError:
                self.pmap = None         # port 111 busy or not allowed: give the port in the address
        for srv in (self.core, self.pmap):
            if srv:
                threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.resource = ("TCPIP0::127.0.0.1::INSTR" if self.pmap else
                         "TCPIP0::127.0.0.1,%d::INSTR" % self.core_port)

    # the same names as the Spy of the panel test
    @property
    def log(self):
        return self.inst.log

    @property
    def errors(self):
        return self.inst.errors

    def close(self):
        for srv in (self.core, self.pmap):
            if srv:
                srv.shutdown()
                srv.server_close()

    def dispatch(self, xid, prog, vers, proc, r):
        if prog == PMAP_PROG:
            if proc == 0:
                return reply(xid)
            if proc == 3:                                    # GETPORT(prog, vers, prot, port)
                p, v = r.u32(), r.u32()
                return reply(xid, u32(self.core_port if (p, v) == (CORE_PROG, CORE_VERS) else 0))
            return reply(xid, accept_stat=3)                 # PROC_UNAVAIL
        if prog != CORE_PROG:
            return reply(xid, accept_stat=1)                 # PROG_UNAVAIL
        if proc == 10:                                       # create_link
            r.i32(), r.u32(), r.u32()
            r.opaque()                                       # device name, e.g. inst0
            lid = self.next_link
            self.next_link += 1
            self.links.add(lid)
            return reply(xid, u32(ERR_NONE) + u32(lid) + u32(0) + u32(self.max_recv))
        lid = r.i32()
        if lid not in self.links:
            return reply(xid, u32(ERR_INVALID_LINK) + (u32(0) + opaque(b"") if proc == 12 else u32(0)))
        if proc == 11:                                       # device_write
            r.u32(), r.u32(), r.i32()
            data = r.opaque()
            self.inst.write(data)
            return reply(xid, u32(ERR_NONE) + u32(len(data)))
        if proc == 12:                                       # device_read
            size, io_timeout = r.u32(), r.u32()
            r.u32()                                          # lock timeout
            flags, term = r.i32(), r.i32()
            err, reason, data = self.inst.read(size, io_timeout, term & 0xFF if flags & FLAG_TERMCHR else None)
            return reply(xid, u32(err) + u32(reason) + opaque(data))
        if proc == 13:                                       # device_readstb
            return reply(xid, u32(ERR_NONE) + u32(0))
        if proc == 15:                                       # device_clear
            self.inst.clear()
            return reply(xid, u32(ERR_NONE))
        if proc == 23:                                       # destroy_link
            self.links.discard(lid)
            return reply(xid, u32(ERR_NONE))
        if proc in (14, 16, 17, 18, 19, 20, 25, 26):         # trigger, remote, local, lock...
            return reply(xid, u32(ERR_NONE))
        return reply(xid, u32(ERR_NOT_SUPPORTED))


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("--model", default="DSA815", choices=list(dd.MODELS))
    ap.add_argument("--max-recv", type=int, default=4096)
    a = ap.parse_args()
    s = VXI11Server(a.model, a.max_recv)
    print("VXI-11 %s simulator ready: %s   (Ctrl+C to stop)" % (a.model, s.resource))
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        s.close()
