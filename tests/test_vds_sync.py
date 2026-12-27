# Run: python3 -m unittest discover -s tests   (no Klipper or hardware needed)
import os, select, struct, sys, tempfile, threading, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))
import vds_sync
from fake_vds import FakeVds

TABLE = """# comment
PLA=45,480,55
PETG=65,480,75
ABS=80,720,85
PVA-LOW=50,720,85
TPU=70,720,80
ASA-CF=85,720,85
PAHT-CF=80,720,85
BROKEN=80,720
Other=50,480,85
"""
DEVICE = """[DEVICE]
serial_num=TEST

[WORK_MINUTES]
total_a=12

[FILAMENT]
A=PLA
B=PLA
"""


PRO_202 = 'd78e3568072367128e1c3d1048d52c64'


def write_stock_config(d):
    for name, text in ((vds_sync.TABLE_FILE, TABLE),
                       (vds_sync.DEVICE_FILE, DEVICE)):
        with open(os.path.join(d, name), 'w') as f:
            f.write(text)


def device_materials(d):
    text = open(os.path.join(d, vds_sync.DEVICE_FILE)).read()
    section = text.split('[FILAMENT]')[1]
    return dict(l.split('=') for l in section.split() if '=' in l)


class ProtocolTest(unittest.TestCase):
    def test_start_limits(self):
        self.assertEqual(vds_sync.cmd_start(0, 50, 60), "M10 C0 L50 S60")
        for temp, minutes in ((44, 60), (86, 60), (50, 59), (50, 2881)):
            with self.assertRaises(ValueError):
                vds_sync.cmd_start(0, temp, minutes)

    def test_parse_captured_m14(self):
        line = "M14 ok. 0 A:2 2 34 24 60 1 0 0 0 0 0 B:0 0 33 26 0 1 0 0 0 0 0 "
        a, b = vds_sync.parse_m14(line)
        self.assertEqual((a['state'], a['mode'], a['humidity'],
                          a['temperature'], a['minutes_left']),
                         ('running', 'timed', 34, 24, 60))
        self.assertEqual(b['state'], 'idle')
        self.assertIsNone(vds_sync.parse_m14("M14 ok. 0 A:0 0 B:0 0"))
        self.assertIsNone(vds_sync.parse_m14("garbage"))

    def test_table_and_choose_material(self):
        d = tempfile.mkdtemp()
        write_stock_config(d)
        table = vds_sync.load_table(os.path.join(d, vds_sync.TABLE_FILE))
        # clamped as firmwareExe does at boot; bad lines skipped
        self.assertEqual(table['PLA'], (50, 480))
        self.assertNotIn('BROKEN', table)
        self.assertEqual(table['Other'], (50, 480))
        choose = vds_sync.choose_material
        self.assertEqual(choose(['ABS'], table), ('ABS', []))
        self.assertEqual(choose(['ABS', 'PETG'], table), ('PETG', []))
        # equal temperature: the longer time; names ignore case
        self.assertEqual(choose(['pla', 'PVA-LOW'], table), ('PVA-LOW', []))
        self.assertEqual(choose(['other'], table), ('Other', []))
        self.assertEqual(choose(['TPU-95A', 'ASA-CF'], table), ('TPU', []))
        # one unknown spool: no choice for the chamber
        self.assertEqual(choose(['ABS', 'X'], table), (None, ['X']))
        self.assertEqual(choose([], table), (None, []))

    def test_write_device_config(self):
        d = tempfile.mkdtemp()
        write_stock_config(d)
        path = os.path.join(d, vds_sync.DEVICE_FILE)
        vds_sync.write_device_config(path, {'B': 'ABS'})
        with open(path) as f:
            text = f.read()
        self.assertIn('[FILAMENT]\nA=PLA\nB=ABS\n', text)
        self.assertIn('serial_num=TEST\n', text)
        self.assertIn('total_a=12\n', text)
        self.assertEqual(sorted(os.listdir(d)), sorted(
            [vds_sync.TABLE_FILE, vds_sync.DEVICE_FILE]))  # no tmp left
        with open(path, 'w') as f:      # no B, a duplicate A, then a section
            f.write('[FILAMENT]\nA=PLA\nA=SILK\n[X]\ny=1\n')
        vds_sync.write_device_config(path, {'A': 'PETG', 'B': 'ABS'})
        with open(path) as f:
            self.assertEqual(f.read(), '[FILAMENT]\nA=PETG\nB=ABS\n[X]\ny=1\n')
        with open(path, 'w') as f:                    # no [FILAMENT] yet
            f.write('[DEVICE]\nserial_num=TEST\n')
        vds_sync.write_device_config(path, {'A': 'PETG'})
        with open(path) as f:
            self.assertEqual(f.read(),
                             '[DEVICE]\nserial_num=TEST\n\n[FILAMENT]\nA=PETG\n')

    def test_write_screen_material(self):
        # a sparse file stands in for /proc/<pid>/mem
        path = os.path.join(tempfile.mkdtemp(), 'mem')
        with open(path, 'wb') as f:
            for addr in (0x1422230, 0x1422248):
                f.seek(addr)
                f.write(struct.pack('<II', addr + 8, 3) + b'PLA\0' + b'\xaa' * 12)
        def text(chamber):
            addr = 0x1422230 + vds_sync.CHAMBER_OFFSET[chamber]
            with open(path, 'rb') as f:
                f.seek(addr)
                data = f.read(24)
            self.assertEqual(data[0:4], struct.pack('<I', addr + 8))
            length = struct.unpack('<I', data[4:8])[0]
            self.assertEqual(data[8 + length], 0)
            return data[8:8 + length].decode()
        vds_sync.write_screen_materials(path, 0x1422230, {'B': 'PETG-CF', 'A': 'ABS'})
        self.assertEqual((text('A'), text('B')), ('ABS', 'PETG-CF'))
        with self.assertRaises(ValueError):            # longer than inline
            vds_sync.write_screen_materials(path, 0x1422230, {'A': 'PLA', 'B': 'X' * 16})
        with open(path, 'r+b') as f:                   # B's text on the heap
            f.seek(0x1422248)
            f.write(struct.pack('<I', 0x2a00000))
        with self.assertRaises(ValueError):
            vds_sync.write_screen_materials(path, 0x1422230, {'A': 'PLA', 'B': 'ABS'})
        with open(path, 'r+b') as f:
            f.seek(0x1422248)
            f.write(struct.pack('<I', 0x1422248 + 8))
        self.assertEqual((text('A'), text('B')), ('ABS', 'PETG-CF'))  # untouched

    def test_allowlist(self):
        link = vds_sync.VdsLink('/dev/null', 1., lambda s: None)
        for line in ('M17', 'M18 C1', 'M20', 'M15', 'M21 A50', 'M22'):
            with self.assertRaises(ValueError):
                link.request(line, lambda r: None)


class LinkTest(unittest.TestCase):
    def setUp(self):
        self.vds = FakeVds()
        self.status = []
        self.link = vds_sync.VdsLink(self.vds.port, 0.2, self.status.append)
        self.link.start()

    def tearDown(self):
        self.link.stop()
        self.vds.close()

    def call(self, line):
        ev, out = threading.Event(), []
        self.link.request(line, lambda r: (out.append(r), ev.set()))
        self.assertTrue(ev.wait(3.))
        return out[0]

    def wait_status(self, pred):
        deadline = time.time() + 3.
        while time.time() < deadline:
            if self.status and self.status[-1] and pred(self.status[-1]):
                return self.status[-1]
            time.sleep(0.05)
        self.fail("status not reached: %r" % (self.status[-1:],))

    def test_poll_version_start_stop(self):
        self.wait_status(lambda s: s[0]['state'] == 'idle')
        self.assertEqual(self.link.version, 'V1.0.5_2026.10.22_Alpha')
        self.assertEqual(self.call("M10 C1 L45 S60"), "M10 ok.")
        st = self.wait_status(lambda s: s[1]['state'] == 'running')
        self.assertEqual(st[1]['minutes_left'], 60)
        self.assertEqual(self.call("M11 C1"), "M11 ok.")
        self.wait_status(lambda s: s[1]['state'] == 'idle')
        # every frame on the wire was a single allowed command
        for frame in self.vds.received:
            self.assertEqual(frame.count('M'), 1, frame)
            self.assertIn(frame.split()[0], vds_sync.ALLOWED)

    def test_cancelled_request_is_never_sent(self):
        self.wait_status(lambda s: True)
        hold = threading.Event()
        self.link.request_frozen(lambda pid: hold.wait(3.), lambda r: None)
        done = []
        ticket = self.link.request("M10 C0 L50 S60", done.append)
        self.assertTrue(ticket.cancel())              # still queued
        hold.set()
        time.sleep(0.5)
        self.assertEqual(done, [])
        self.assertFalse(any(f.startswith('M10') for f in self.vds.received))
        self.assertEqual(self.vds.ch[0]['state'], 0)

    def test_stop_still_sends_a_queued_stop(self):
        # klippy shutdown queues M11 C2; a restart right after must not drop it
        self.wait_status(lambda s: True)
        self.link.request_frozen(lambda pid: time.sleep(1.), lambda r: None)
        self.link.request("M11 C2", lambda r: None)
        self.link.stop()
        self.assertIn("M11 C2", [f.strip() for f in self.vds.received])
        self.assertFalse(self.link.thread.is_alive())

    def test_started_request_cannot_be_cancelled(self):
        self.wait_status(lambda s: True)
        real, cancelled, box = self.vds._handle, [], []
        def handle(text):
            if text.startswith('M11'):                # on the wire already
                cancelled.append(box[0].cancel())
            return real(text)
        self.vds._handle = handle
        ev, out = threading.Event(), []
        box.append(self.link.request("M11 C0", lambda r: (out.append(r), ev.set())))
        self.assertTrue(ev.wait(3.))
        self.assertEqual((cancelled, out), ([False], ["M11 ok."]))

    def test_silence_is_none(self):
        self.vds._handle = lambda text: None
        self.assertIsNone(self.call("M11 C0"))

    def test_recovers_from_termios_error(self):
        self.wait_status(lambda s: True)
        real, fired = vds_sync.termios.tcflush, []
        def flaky(fd, how):
            if not fired:
                fired.append(1)
                raise vds_sync.termios.error(5, 'EIO')
            return real(fd, how)
        vds_sync.termios.tcflush = flaky
        try:
            self.assertIsNone(self.call("M11 C0"))      # failed exactly once
        finally:
            vds_sync.termios.tcflush = real
        self.status.clear()
        time.sleep(5.5)                                  # reopen after 5 s
        self.wait_status(lambda s: s[0]['state'] == 'idle')
        self.assertEqual(self.call("M11 C0"), "M11 ok.")



class FakeGuard:
    """Stands in for the resume guard process (no real kill -CONT)."""
    def __init__(self):
        self.alive = True
        self.stdin = self
    def poll(self):
        return None if self.alive else 0
    def close(self):
        self.alive = False
    def wait(self, timeout=None):
        return 0


def fake_guard(link):
    def start(owner):
        link.guard = FakeGuard()
    return start


class SharedLinkTest(unittest.TestCase):
    """Port shared with firmwareExe: freeze it around every exchange."""
    PID = 4242

    def setUp(self):
        self.vds = FakeVds()
        self.status, self.signals = [], []
        self.owner, self.freeze_ok, self.on_stop = self.PID, True, None
        self.link = vds_sync.VdsLink(self.vds.port, 0.2, self.status.append,
                                     lambda: self.owner, shared_interval=0.3,
                                     may_freeze=lambda: self.freeze_ok)
        self.link.signal = self.fake_signal
        self.link.wait_stopped = self.fake_wait_stopped
        self.link._start_guard = fake_guard(self.link)
        self.stopped_wait = None            # wait_stopped: None, or raise
        self.link.start()

    def fake_wait_stopped(self, pid, timeout=1.):
        # SIGSTOP must come first; firmwareExe is then waited for
        self.assertEqual(self.signals[-1], (pid, vds_sync.signal.SIGSTOP))
        self.waits = getattr(self, 'waits', 0) + 1
        if self.stopped_wait:
            raise self.stopped_wait

    def fake_signal(self, pid, sig):
        self.signals.append((pid, sig))
        if sig == vds_sync.signal.SIGSTOP and self.on_stop:
            self.on_stop()

    def tearDown(self):
        self.link.stop()
        self.vds.close()

    def call(self, line):
        ev, out = threading.Event(), []
        self.link.request(line, lambda r: (out.append(r), ev.set()))
        self.assertTrue(ev.wait(3.))
        return out[0]

    def assert_balanced(self):
        self.link.stop()                    # no poll left mid-exchange
        sigs = [s for _, s in self.signals]
        self.assertEqual(sigs[0], vds_sync.signal.SIGCONT)  # stale freeze cleared
        depth = 0
        for sig in sigs[1:]:
            depth += 1 if sig == vds_sync.signal.SIGSTOP else -1
            self.assertIn(depth, (0, 1))
        self.assertEqual(depth, 0)                          # always resumed

    def test_freezes_around_each_exchange(self):
        self.assertEqual(self.call("M10 C0 L50 S60"), "M10 ok.")
        self.assertEqual(self.vds.ch[0]['state'], 2)
        time.sleep(0.5)
        self.assertEqual(self.link.owner, self.PID)
        self.assertGreaterEqual(
            [s for _, s in self.signals].count(vds_sync.signal.SIGSTOP), 2)
        self.assert_balanced()

    def test_resumes_when_exchange_fails(self):
        self.call("M11 C0")
        real = self.link._transact
        def boom(line):
            raise OSError("cable pulled")
        self.link._transact = boom
        self.assertIsNone(self.call("M11 C0"))
        self.link._transact = real
        self.assert_balanced()

    def test_no_freeze_while_printer_busy(self):
        self.call("M11 C0")
        self.freeze_ok = False
        time.sleep(0.5)                     # let an in-flight poll finish
        before = len(self.signals)
        self.assertIsNone(self.call("M10 C0 L50 S60"))
        time.sleep(0.8)                                     # polls skipped too
        self.assertEqual(len(self.signals), before)
        self.assertEqual(self.vds.ch[0]['state'], 0)
        self.assertIn('busy', self.link.waiting)

    def foreign_traffic_writes_nothing(self, traffic):
        self.call("M11 C0")
        self.freeze_ok = False              # quiesce background polls
        time.sleep(0.5)
        self.on_stop = lambda: os.write(self.vds.master, traffic)
        frames = len(self.vds.received)
        self.freeze_ok = True
        self.assertIsNone(self.call("M10 C0 L50 S60"))
        self.on_stop = None
        self.assertEqual(len(self.vds.received), frames)    # nothing written
        self.assertEqual(self.vds.ch[0]['state'], 0)
        self.assert_balanced()

    def test_foreign_traffic_writes_nothing(self):
        # the stock VDS tab just sent M13: its reply lands in our freeze
        self.foreign_traffic_writes_nothing(b'M13 ok.\r\n')

    def test_bootloader_reply_writes_nothing(self):
        # a dryer in its bootloader (firmware update) answers M14 like this
        self.foreign_traffic_writes_nothing(b'M14 ok.Boot\r\n')

    @unittest.skipUnless(os.geteuid() == 0, "TIOCSTI needs root")
    def test_bytes_returned_to_firmware_exe(self):
        self.call("M11 C0")
        time.sleep(0.4)
        firmware = os.open(self.vds.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        owed = b'M14 ok. 0 A:0 0 30 24 0 1 0 0 0 0 0 B:0 0 30 24 0 1 0 0 0 0 0 \r\n'
        self.on_stop = lambda: os.write(self.vds.master, owed)
        self.call("M11 C0")
        self.on_stop = None
        got = b''
        while select.select([firmware], [], [], 0.2)[0]:
            got += os.read(firmware, 512)
        os.close(firmware)
        self.assertIn(owed, got)
        self.assert_balanced()

    def frozen(self, fn, prepare=None):
        ev, out = threading.Event(), []
        self.link.request_frozen(fn, lambda r: (out.append(r), ev.set()),
                                 prepare)
        self.assertTrue(ev.wait(3.))
        return out[0]

    def test_frozen_call_resumes_even_on_error(self):
        self.call("M11 C0")
        seen = []
        def fn(pid):
            seen.append((pid, self.signals[-1][1]))   # stopped while inside
            return None
        self.assertEqual(self.frozen(fn), ('ran', None))
        self.assertEqual(seen, [(self.PID, vds_sync.signal.SIGSTOP)])
        def boom(pid):
            raise ValueError("bad layout")
        self.assertEqual(self.frozen(boom), ('ran', "bad layout"))
        stops = len(self.signals)                     # refused before freezing
        self.assertEqual(self.frozen(fn, lambda pid: "wrong build"),
                         ('ran', "wrong build"))
        self.freeze_ok = False                        # printer busy
        self.assertEqual(self.frozen(fn), ('ran', "printer busy"))
        self.assertEqual(len(seen), 1)
        self.assert_balanced()

    def test_frozen_request_dropped_when_screen_restarts(self):
        self.call("M11 C0")
        self.freeze_ok = False                        # quiesce polls
        time.sleep(0.5)
        self.owner = 5555                             # firmwareExe restarted
        ran = []
        self.assertIsNone(self.frozen(ran.append))    # dropped, not 'ran'
        self.assertEqual(ran, [])

    def quiesce(self):
        self.call("M11 C0")
        self.freeze_ok = False              # no background poll in flight
        time.sleep(0.5)
        self.freeze_ok = True

    def test_no_freeze_without_resume_guard(self):
        self.quiesce()
        self.link.guard.alive = False                 # the guard died...
        self.link._start_guard = lambda owner: None   # ...and cannot restart
        stops, frames = len(self.signals), len(self.vds.received)
        ran = []
        self.assertIsNone(self.call("M10 C0 L50 S60"))
        self.assertEqual(self.frozen(ran.append), ('ran', vds_sync.NO_GUARD))
        self.link.requests.put(False)                 # a background poll now
        time.sleep(0.8)                               # refused too
        self.assertEqual(len(self.signals), stops)    # never stopped
        self.assertEqual(len(self.vds.received), frames)
        self.assertEqual((ran, self.vds.ch[0]['state']), ([], 0))
        self.assertIn('guard', self.link.waiting)
        self.assertIsNone(self.status[-1])            # no status, link down
        self.link._start_guard = fake_guard(self.link)    # guard back
        self.assertEqual(self.call("M10 C0 L50 S60"), "M10 ok.")
        self.assert_balanced()

    def test_guard_dying_mid_exchange_writes_nothing(self):
        # an exiting guard sends SIGCONT: firmwareExe may talk again
        self.quiesce()
        self.on_stop = lambda: setattr(self.link.guard, 'alive', False)
        frames = len(self.vds.received)
        self.assertIsNone(self.call("M10 C0 L50 S60"))
        self.on_stop = None
        self.assertEqual(len(self.vds.received), frames)
        self.assertEqual(self.vds.ch[0]['state'], 0)
        self.assertEqual(self.call("M10 C0 L50 S60"), "M10 ok.")  # new guard
        self.assert_balanced()

    def test_exchange_waits_until_firmware_exe_stopped(self):
        self.quiesce()
        self.waits = 0
        self.assertEqual(self.call("M10 C0 L50 S60"), "M10 ok.")
        self.assertGreaterEqual(self.waits, 1)        # checked in fake_wait_stopped
        self.stopped_wait = OSError("stock screen did not stop")
        frames = len(self.vds.received)
        self.assertIsNone(self.call("M11 C0"))
        self.assertEqual(len(self.vds.received), frames)   # nothing written
        self.assertEqual(self.vds.ch[0]['state'], 2)
        self.assertIn('did not stop', self.link.waiting)
        self.stopped_wait = None
        self.assert_balanced()                         # resumed anyway

    def test_switches_mode_when_firmware_exe_goes(self):
        self.call("M11 C0")
        self.owner = None                                   # DISPLAY_OFF
        time.sleep(0.8)
        self.assertIsNone(self.link.owner)
        self.assertEqual(self.call("M11 C0"), "M11 ok.")
        self.assert_balanced()


class Gcmd:
    def __init__(self, **params):
        self.params = {k.upper(): str(v) for k, v in params.items()}
        self.messages = []
    def get(self, name, default=Exception):
        if name in self.params:
            return self.params[name]
        if default is Exception:
            raise self.error("missing " + name)
        return default
    def get_int(self, name, default=Exception, minval=None, maxval=None):
        value = self.get(name, default)
        if value is None:
            return None
        value = int(value)
        if (minval is not None and value < minval) or (
                maxval is not None and value > maxval):
            raise self.error("%s out of range" % (name,))
        return value
    def respond_info(self, msg):
        self.messages.append(msg)
    def respond_raw(self, msg):
        self.messages.append(msg)
    class error(Exception):
        pass


class Completion:
    def __init__(self):
        self.ev, self.result = threading.Event(), None
    def complete(self, result):
        self.result = result
        self.ev.set()
    def wait(self, waketime):
        self.ev.wait(max(0., waketime - time.monotonic()))
        return self.result


class Reactor:
    NOW = 0.
    def monotonic(self):
        return time.monotonic()
    def completion(self):
        return Completion()
    def register_async_callback(self, cb):
        cb(time.monotonic())
    def register_timer(self, cb, when):
        self.timer = cb


class ZmodColor:
    display = False
    def __init__(self, materials):
        self.materials = materials
        self.empty = set()                # tools shown as "/" on the screen
    def get_status(self, eventtime):
        return {'slots': [{'ID': str(i + 1), 'Material': m,
                           'hasFilament': i + 1 not in self.empty}
                          for i, m in enumerate(self.materials)]}


class SaveVariables:
    def __init__(self):
        self.allVariables = {}


class Printer:
    def __init__(self, zc):
        self.reactor, self.handlers = Reactor(), {}
        self.objects = {'zmod_color': zc, 'save_variables': SaveVariables()}
        self.commands = {}
        self.objects['gcode'] = self
    def get_reactor(self):
        return self.reactor
    def lookup_object(self, name, default=None):
        return self.objects.get(name, default)
    def register_event_handler(self, event, cb):
        self.handlers[event] = cb
    def is_shutdown(self):
        return False
    def run_script_from_command(self, script):
        # SAVE_VARIABLE VARIABLE=x VALUE='"..."' -> save_variables
        import shlex
        args = dict(a.split('=', 1) for a in shlex.split(script)[1:])
        sv = self.objects['save_variables']
        sv.allVariables[args['VARIABLE'].lower()] = args['VALUE'].strip('"')
    def register_command(self, name, func, when_not_ready=False, desc=None):
        self.commands[name] = func
    def respond_info(self, msg):
        self.commands.setdefault('_messages', []).append(msg)


class Config:
    def __init__(self, printer, **opts):
        self.printer, self.opts = printer, opts
    def get_printer(self):
        return self.printer
    def get(self, name, default=None):
        return self.opts.get(name, default)
    def getfloat(self, name, default=None, **kw):
        return float(self.opts.get(name, default))
    def getboolean(self, name, default=None):
        return bool(self.opts.get(name, default))


class KlipperGlueTest(unittest.TestCase):
    def setUp(self):
        self.vds = FakeVds()
        self.stock = tempfile.mkdtemp() + '/'
        write_stock_config(self.stock)
        self.real_stock, vds_sync.STOCK_CONFIG = vds_sync.STOCK_CONFIG, self.stock
        # the host's own processes must not matter (a real firmwareExe runs
        # when the tests run on the printer)
        self.real_pid, vds_sync.firmware_pid = vds_sync.firmware_pid, lambda: None
        self.real_md5, vds_sync.screen_md5 = (vds_sync.screen_md5,
                                              lambda path: PRO_202)
        self.zc = ZmodColor(['PLA', 'ABS', 'PETG', 'PETG'])
        self.printer = Printer(self.zc)
        self.mod = vds_sync.load_config(Config(
            self.printer, serial=self.vds.port, poll_interval=0.2))
        self.printer.handlers['klippy:ready']()
        for tool, chamber in ((1, 'A'), (2, 'A'), (3, 'B'), (4, 'B')):
            self.mod.cmd_VDS_MAP(Gcmd(tool=tool, chamber=chamber))
        deadline = time.time() + 3.
        while self.mod.chambers is None and time.time() < deadline:
            time.sleep(0.05)

    def tearDown(self):
        self.printer.handlers['klippy:disconnect']()
        self.vds.close()
        vds_sync.STOCK_CONFIG = self.real_stock
        vds_sync.firmware_pid = self.real_pid
        vds_sync.screen_md5 = self.real_md5

    def sent(self):
        return [f.strip() for f in self.vds.received]

    def test_sync_sets_lowest_temperature_material(self):
        gcmd = Gcmd()
        self.mod.cmd_VDS_SYNC(gcmd)
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PETG'})
        self.assertIn("chamber A: ABS, PLA -> PLA (50 C, 8 h)", gcmd.messages[0])
        status = self.mod.get_status(0.)
        self.assertEqual((status['material_a'], status['material_b']),
                         ('PLA', 'PETG'))
        self.assertFalse(any('M10' in f for f in self.sent()))  # never dries

    def test_sync_writes_running_screen(self):
        writes, real = [], (vds_sync.write_screen_materials,
                            vds_sync.screen_md5, vds_sync.firmware_pid)
        vds_sync.write_screen_materials = lambda path, base, plan, check_only=False: \
            writes.append((path, base, dict(plan), check_only))
        md5s = {'/proc/4242/exe': PRO_202, '/proc/77/exe': 'f' * 32,
                '/proc/55/exe': '1a02461a6106324ce3bdd2a33b3bc03e',  # C5 1.9.9
                vds_sync.SCREEN_EXE: PRO_202}
        vds_sync.screen_md5 = lambda path: md5s[path]
        try:
            self.assertIsNone(self.mod._check_screen(4242))
            self.assertIsNone(self.mod._apply(4242, {'B': 'ABS', 'A': 'PETG'}))
            plan = {'A': 'PETG', 'B': 'ABS'}           # checked, file, written
            self.assertEqual(writes, [('/proc/4242/mem', 0x1422230, plan, True),
                                      ('/proc/4242/mem', 0x1422230, plan, False)])
            self.assertEqual(device_materials(self.stock), plan)
            self.assertIn('build ffff', self.mod._check_screen(77))
            self.assertIn('please report', self.mod._check_screen(77))
            self.assertIsNone(self.mod._check_screen(55))     # another build
            self.mod._apply(55, {'A': 'PLA'})
            self.assertEqual(writes[-1][:2], ('/proc/55/mem', 0x1377460))
            # a USB adapter while the screen runs: the screen is not frozen
            vds_sync.firmware_pid = lambda: 4242
            self.assertIn('not sharing', self.mod._check_screen(None))
            vds_sync.firmware_pid = lambda: None
            self.assertIsNone(self.mod._check_screen(None))   # screen off, 2.0.2
            self.mod.screen_checked = None                    # other build on disk
            md5s[vds_sync.SCREEN_EXE] = '0' * 32
            self.assertIn('not supported', self.mod._check_screen(None))
            os.remove(self.stock + vds_sync.DEVICE_FILE)
            self.assertIn('pick a material once',
                          self.mod._apply(4242, {'A': 'PLA'}))
            self.assertEqual(len(writes), 4)
        finally:
            (vds_sync.write_screen_materials, vds_sync.screen_md5,
             vds_sync.firmware_pid) = real

    def test_sync_leaves_drying_chamber_alone(self):
        self.mod.cmd_VDS_START(Gcmd(chamber='A', temp=50, time=60))
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertIn('chamber A: drying, not changed', str(cm.exception))
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PETG'})
        self.zc.materials[2] = 'ABS'
        with self.assertRaises(Gcmd.error):
            self.mod.cmd_VDS_SYNC(Gcmd(chamber='A'))
        self.assertEqual(device_materials(self.stock)['B'], 'PETG')
        # started on the stock screen since the last poll: fresh status wins
        self.mod.cmd_VDS_STOP(Gcmd(chamber='A'))
        self.mod.chambers[1]['state'] = 'idle'
        self.vds.ch[1].update(state=2, mode=2, end=time.time() + 600)
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_SYNC(Gcmd(chamber='B'))
        self.assertIn('chamber B: drying', str(cm.exception))
        self.assertEqual(device_materials(self.stock)['B'], 'PETG')

    def test_map_limits_saves_and_reloads(self):
        with self.assertRaises(Gcmd.error):                 # A already full
            self.mod.cmd_VDS_MAP(Gcmd(tool=3, chamber='A'))
        self.mod.cmd_VDS_MAP(Gcmd(tool=2, chamber='NONE'))
        self.mod.cmd_VDS_MAP(Gcmd(tool=3, chamber='A'))
        self.assertEqual(self.mod._tools('A'), [1, 3])
        saved = self.printer.objects['save_variables'].allVariables
        self.assertEqual(saved['vds_tool_chambers'], '1:A,3:A,4:B')
        printer = Printer(self.zc)                          # Klipper restart
        printer.objects['save_variables'] = self.printer.objects['save_variables']
        mod = vds_sync.load_config(Config(printer, serial=self.vds.port))
        printer.handlers['klippy:ready']()
        self.assertEqual((mod._tools('A'), mod._tools('B')), ([1, 3], [4]))
        printer.handlers['klippy:disconnect']()

    def test_map_dialog(self):
        gcmd = Gcmd()
        self.mod.cmd_VDS_MAP(gcmd)
        text = "\n".join(gcmd.messages)
        self.assertIn("action:prompt_begin VDS: spool location", text)
        self.assertIn("Tool 4 (PETG)", text)
        self.assertIn("A|VDS_MAP TOOL=1 CHAMBER=A DIALOG=1|2E7D32", text)  # current
        self.assertIn("none|VDS_MAP TOOL=1 CHAMBER=NONE DIALOG=1|616161", text)
        self.assertIn("Auto sync off|VDS_AUTO_SYNC ENABLE=1 DIALOG=1|616161",
                      text)
        gcmd = Gcmd(tool=1, chamber='NONE', dialog=1)          # button press
        self.mod.cmd_VDS_MAP(gcmd)
        self.assertIn("none|VDS_MAP TOOL=1 CHAMBER=NONE DIALOG=1|2E7D32",
                      "\n".join(gcmd.messages))
        self.assertEqual(self.mod._tools('A'), [2])

    def test_empty_tool_counts_as_nothing(self):
        # empty tools keep their last material in zmod_color
        self.zc.empty = {1, 3, 4}
        self.zc.materials[3] = '?'
        gcmd = Gcmd()
        self.mod.cmd_VDS_SYNC(gcmd)                  # no error for chamber B
        self.assertEqual(device_materials(self.stock), {'A': 'ABS', 'B': 'PLA'})
        self.assertIn("chamber A: ABS -> ABS (80 C, 12 h)", gcmd.messages[0])
        self.assertIn("chamber B: no filament loaded on tools [3, 4], not changed",
                      gcmd.messages[0])
        gcmd = Gcmd()
        self.mod.cmd_VDS_MAP(gcmd)
        self.assertIn("Tool 1 (empty)", "\n".join(gcmd.messages))
        self.assertIn("Tool 2 (ABS)", "\n".join(gcmd.messages))

    def test_screen_tool_types_win_over_zmod_names(self):
        # zmod_color before Z-Mod 1.7.9 names the screen's type 18 (ASA-CF)
        # as PLA, and type 8 (PAHT-CF) as S-PAHT; with the screen on,
        # filament.json decides
        self.zc.display = True
        with open(self.stock + vds_sync.TOOLS_FILE, 'w') as f:
            f.write('{"ex0_filament_type": 18, "ex1_filament_type": 8, '
                    '"ex2_filament_type": 1, "ex3_filament_type": 99}\n'
                    '/* Printer Filament Config  vector<uint32_t> x = {1,2} */\n')
        self.zc.materials[:] = ['PLA', 'S-PAHT', 'PETG', 'PLA']
        self.zc.empty = {2}
        self.assertEqual(self.mod._materials(0.), [['ASA-CF'], ['PETG', 'TYPE 99']])
        with self.assertRaises(Gcmd.error) as cm:      # unknown index: B refused
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertIn('TYPE 99 not in the stock material table', str(cm.exception))
        self.assertEqual(device_materials(self.stock), {'A': 'ASA-CF', 'B': 'PLA'})
        gcmd = Gcmd()
        self.mod.cmd_VDS_MAP(gcmd)
        self.assertIn("Tool 1 (ASA-CF)", "\n".join(gcmd.messages))
        self.zc.display = False                        # screen off: zmod names
        self.assertEqual(self.mod._materials(0.), [['PLA'], ['PETG', 'PLA']])

    def test_screen_on_without_filament_json_syncs_nothing(self):
        # older zmod_color names are wrong on the C5: never fall back to them
        self.zc.display = True                       # no filament.json written
        self.assertIsNone(self.mod._materials(0.))
        with self.assertRaises(Gcmd.error):
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PLA'})

    def test_auto_sync_retries_after_link_failure(self):
        self.mod.cmd_VDS_AUTO_SYNC(Gcmd(enable=1))
        self.mod._auto_timer(0.)
        self.zc.materials[2] = self.zc.materials[3] = 'ABS'
        real = self.vds._handle
        self.vds._handle = lambda text: None         # dryer silent once
        for t in (5., 10., 15.):
            self.mod._auto_timer(t)
        self.assertEqual(device_materials(self.stock)['B'], 'PLA')
        self.vds._handle = real
        for t in (20., 25., 30.):
            self.mod._auto_timer(t)
        self.assertEqual(device_materials(self.stock)['B'], 'ABS')

    def test_auto_sync_reports_a_lasting_error_once(self):
        vds_sync.screen_md5 = lambda path: 'f' * 32      # unknown screen build
        self.mod.cmd_VDS_AUTO_SYNC(Gcmd(enable=1))
        self.mod._auto_timer(0.)
        self.zc.materials[2] = self.zc.materials[3] = 'ABS'
        for t in range(5, 95, 5):
            self.mod._auto_timer(float(t))
        refused = [m for m in self.printer.commands.get('_messages', [])
                   if 'not supported' in m]
        self.assertEqual(len(refused), 1)
        self.assertEqual(device_materials(self.stock)['B'], 'PLA')

    def test_serial_required_off_a_creator_5(self):
        os.remove(self.stock + vds_sync.TABLE_FILE)
        mod = vds_sync.load_config(Config(Printer(self.zc)))
        self.assertIsNone(mod.port)      # real Klipper: config error instead
        mod = vds_sync.load_config(Config(Printer(self.zc), serial='/dev/ttyUSB0'))
        self.assertEqual(mod.port, '/dev/ttyUSB0')

    def test_sync_needs_mapping(self):
        self.mod.tool_map = {3: 'B'}
        self.mod.cmd_VDS_SYNC(Gcmd())                # unmapped A is skipped
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PETG'})
        self.mod.tool_map = {}
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertIn('no tools mapped', str(cm.exception))

    def test_sync_refuses_unknown_material(self):
        self.zc.materials[0] = 'MYSTERY'
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertIn('MYSTERY not in the stock material table', str(cm.exception))
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PETG'})

    def test_lost_m10_reply_is_confirmed_by_status(self):
        real = self.vds._handle
        def drop_m10(text):
            reply = real(text)
            return None if text.startswith('M10') else reply
        self.vds._handle = drop_m10
        gcmd = Gcmd(chamber='B', temp=45, time=60)
        self.mod.cmd_VDS_START(gcmd)                           # no exception
        self.assertEqual(self.vds.ch[1]['state'], 2)

    def test_wait_keeps_waiting_for_a_started_request(self):
        # begun by the worker just before the caller's timeout: real reply
        ticket = vds_sync.Ticket()
        self.assertTrue(ticket.begin())
        completion = self.printer.reactor.completion()
        threading.Timer(0.3, completion.complete, ("M14 ok.",)).start()
        self.assertEqual(self.mod._wait(completion, ticket, 0.1), "M14 ok.")
        queued = vds_sync.Ticket()                   # not begun: cancelled
        self.assertIsNone(self.mod._wait(self.printer.reactor.completion(),
                                         queued, 0.1))
        self.assertFalse(queued.begin())

    def test_start_that_timed_out_never_runs_later(self):
        # VDS_START reports an error when the worker is held up longer than
        # it waits; the queued M10 must then never reach the dryer
        self.mod.link.request_frozen(lambda pid: time.sleep(3.5), lambda r: None)
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_START(Gcmd(chamber='A', temp=50, time=60))
        # M10 cancelled; the M14 after it may or may not get through
        self.assertRegex(str(cm.exception), 'not confirmed|did not start')
        time.sleep(1.)                               # the worker is free again
        self.assertFalse(any(f.startswith('M10') for f in self.sent()))
        self.assertEqual(self.vds.ch[0]['state'], 0)

    def test_shutdown_stops_running_chamber(self):
        self.mod.cmd_VDS_START(Gcmd(chamber='A', temp=50, time=60))
        self.printer.handlers['klippy:shutdown']()
        time.sleep(0.5)
        self.assertIn("M11 C2", self.sent())
        self.assertEqual(self.vds.ch[0]['state'], 0)

    def test_start_rejected_values_and_fault(self):
        with self.assertRaises(Gcmd.error):
            self.mod.cmd_VDS_START(Gcmd(chamber='A', temp=90, time=60))
        self.vds.ch[0]['faults'][2] = 1                        # latched over-temp
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_START(Gcmd(chamber='A', temp=50, time=60))
        self.assertIn('did not start', str(cm.exception))

    def test_busy_printer_blocks_shared_port(self):
        link = self.mod.link                       # pretend firmwareExe shares
        link.signal = lambda pid, sig: None
        link.wait_stopped = lambda pid: None
        link._start_guard = fake_guard(link)
        link.find_owner = lambda: 4242
        link.owner = 4242
        self.printer.handlers['idle_timeout:printing'](0.)
        self.mod.cmd_VDS_STATUS(Gcmd())            # cached status still works
        for cmd, gcmd in (('VDS_STOP', Gcmd(chamber='A')),
                          ('VDS_START', Gcmd(chamber='A', temp=50, time=60))):
            with self.assertRaises(Gcmd.error):
                getattr(self.mod, 'cmd_' + cmd)(gcmd)
        self.assertTrue(self.mod._busy())
        self.mod.busy_until = 0.                   # a busy period over 60 s
        self.assertTrue(self.mod._busy())
        self.printer.handlers['idle_timeout:ready'](0.)
        self.assertTrue(self.mod._busy())          # 60 s hold-off after it ends
        self.mod.busy_until = 0.
        self.assertFalse(self.mod._busy())
        self.mod.link.owner = None

    def test_auto_sync_once_per_change(self):
        self.mod.cmd_VDS_AUTO_SYNC(Gcmd(enable=1))
        self.mod._auto_timer(0.)                     # baseline: nothing set
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PLA'})
        self.zc.materials[2] = self.zc.materials[3] = 'ABS'
        self.mod._auto_timer(5.)
        self.zc.materials[2] = self.zc.materials[3] = 'PETG'   # flicker back
        self.mod._auto_timer(10.)
        for t in (15., 20.):
            self.zc.materials[2] = self.zc.materials[3] = 'ABS'
            self.mod._auto_timer(t)
        self.assertEqual(device_materials(self.stock)['B'], 'PLA')  # 2 samples
        self.mod._auto_timer(25.)                    # third equal sample
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'ABS'})
        # the user then picks another material on the dryer screen: kept
        vds_sync.write_device_config(self.stock + vds_sync.DEVICE_FILE, {'B': 'PETG'})
        for t in (30., 35., 40., 45.):
            self.mod._auto_timer(t)
        self.assertEqual(device_materials(self.stock)['B'], 'PETG')
        self.assertFalse(any('M10' in f for f in self.sent()))  # never dries

    def test_auto_sync_on_a_load_with_the_same_materials(self):
        # chamber A: T1 empty, T2 ABS. Someone then picks PETG on the dryer
        # screen. Loading T1, which the screen restores as ABS, re-syncs A.
        self.zc.materials[:] = ['ABS', 'ABS', 'PETG', 'PETG']
        self.zc.empty = {1}
        self.mod.cmd_VDS_AUTO_SYNC(Gcmd(enable=1))
        self.mod._auto_timer(0.)
        vds_sync.write_device_config(self.stock + vds_sync.DEVICE_FILE, {'A': 'PETG'})
        self.zc.empty = set()                        # T1 loaded
        for t in (5., 10., 15.):
            self.mod._auto_timer(t)
        self.assertEqual(device_materials(self.stock)['A'], 'ABS')
        self.assertEqual(device_materials(self.stock)['B'], 'PLA')   # untouched

    def test_auto_sync_switch_is_saved(self):
        self.assertFalse(self.mod.auto_sync)
        self.mod.cmd_VDS_AUTO_SYNC(Gcmd(enable=1))
        saved = self.printer.objects['save_variables'].allVariables
        self.assertEqual(saved['vds_auto_sync'], '1')
        printer = Printer(self.zc)                          # Klipper restart
        printer.objects['save_variables'] = self.printer.objects['save_variables']
        mod = vds_sync.load_config(Config(printer, serial=self.vds.port))
        printer.handlers['klippy:ready']()
        self.assertTrue(mod.auto_sync)
        printer.handlers['klippy:disconnect']()
        self.mod._auto_timer(0.)
        self.zc.materials[0] = 'MYSTERY'              # off: never touched
        self.mod.cmd_VDS_AUTO_SYNC(Gcmd(enable=0))
        for t in (5., 10., 15.):
            self.mod._auto_timer(t)
        self.assertEqual(device_materials(self.stock), {'A': 'PLA', 'B': 'PLA'})


if __name__ == '__main__':
    unittest.main()
