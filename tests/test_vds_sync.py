# Run: python3 -m unittest discover -s tests   (no Klipper or hardware needed)
import os, select, sys, threading, time, unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, os.path.dirname(__file__))
import vds_sync
from fake_vds import FakeVds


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

    def test_choose_preset(self):
        p = vds_sync.DEFAULT_PRESETS
        self.assertEqual(vds_sync.choose_preset(['ABS'], p), ((80, 240), []))
        self.assertEqual(vds_sync.choose_preset(['ABS', 'PLA'], p)[0], (50, 240))
        # one unknown spool makes the whole chamber unsafe to choose
        self.assertEqual(vds_sync.choose_preset(['ABS', 'X'], p), (None, ['X']))
        self.assertEqual(vds_sync.choose_preset([], p), (None, []))
        for temp, minutes in p.values():
            vds_sync.check_preset(temp, minutes)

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
        self.link.start()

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

    def test_foreign_traffic_writes_nothing(self):
        self.call("M11 C0")
        self.freeze_ok = False              # quiesce background polls
        time.sleep(0.5)
        # the stock VDS tab just sent M13: its reply lands in our freeze
        self.on_stop = lambda: os.write(self.vds.master, b'M13 ok.\r\n')
        frames = len(self.vds.received)
        self.freeze_ok = True
        self.assertIsNone(self.call("M10 C0 L50 S60"))
        self.on_stop = None
        self.assertEqual(len(self.vds.received), frames)    # nothing written
        self.assertEqual(self.vds.ch[0]['state'], 0)
        self.assert_balanced()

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
        self.ev.wait(3.)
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
    def get_status(self, eventtime):
        return {'slots': [{'ID': str(i + 1), 'Material': m, 'hasFilament': i != 1}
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
    error = ValueError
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
    def getintlist(self, name, default=None):
        v = self.opts.get(name)
        return default if v is None else tuple(int(x) for x in v.split(','))
    def get_prefix_options(self, prefix):
        return [k for k in self.opts if k.startswith(prefix)]


class KlipperGlueTest(unittest.TestCase):
    def setUp(self):
        self.vds = FakeVds()
        self.zc = ZmodColor(['PLA', 'ABS', 'PETG', 'PETG'])
        self.printer = Printer(self.zc)
        self.mod = vds_sync.load_config(Config(
            self.printer, serial=self.vds.port, poll_interval=0.2,
            preset_petg='60, 120'))
        self.printer.handlers['klippy:ready']()
        for tool, chamber in ((1, 'A'), (2, 'A'), (3, 'B'), (4, 'B')):
            self.mod.cmd_VDS_MAP(Gcmd(tool=tool, chamber=chamber))
        deadline = time.time() + 3.
        while self.mod.chambers is None and time.time() < deadline:
            time.sleep(0.05)

    def tearDown(self):
        self.printer.handlers['klippy:disconnect']()
        self.vds.close()

    def sent(self):
        return [f.strip() for f in self.vds.received]

    def test_sync_uses_lowest_temperature_per_chamber(self):
        # T2 (ABS) has no filament loaded but its spool is still in chamber A
        self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertIn("M10 C0 L50 S240", self.sent())          # PLA + ABS
        self.assertIn("M10 C1 L60 S120", self.sent())          # PETG override
        self.assertEqual(self.vds.ch[1]['temp'], 60)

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
        gcmd = Gcmd(tool=1, chamber='NONE', dialog=1)          # button press
        self.mod.cmd_VDS_MAP(gcmd)
        self.assertIn("none|VDS_MAP TOOL=1 CHAMBER=NONE DIALOG=1|2E7D32",
                      "\n".join(gcmd.messages))
        self.assertEqual(self.mod._tools('A'), [2])

    def test_sync_needs_mapping(self):
        self.mod.tool_map = {}
        with self.assertRaises(Gcmd.error) as cm:
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertIn('no tools mapped', str(cm.exception))
        self.assertFalse(any('M10' in f for f in self.sent()))

    def test_sync_refuses_unknown_material(self):
        self.zc.materials[0] = 'MYSTERY'
        with self.assertRaises(Gcmd.error):
            self.mod.cmd_VDS_SYNC(Gcmd())
        self.assertNotIn("M10 C0", " ".join(self.sent()))
        self.assertIn("M10 C1 L60 S120", self.sent())          # B still synced

    def test_lost_m10_reply_is_confirmed_by_status(self):
        real = self.vds._handle
        def drop_m10(text):
            reply = real(text)
            return None if text.startswith('M10') else reply
        self.vds._handle = drop_m10
        gcmd = Gcmd(chamber='B', temp=45, time=60)
        self.mod.cmd_VDS_START(gcmd)                           # no exception
        self.assertEqual(self.vds.ch[1]['state'], 2)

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
        with self.assertRaises(Gcmd.error):
            self.mod.cmd_VDS_START(Gcmd(chamber='A', temp=50, time=60))

    def test_busy_printer_blocks_shared_port(self):
        self.mod.link.owner = 4242                 # pretend firmwareExe shares
        self.printer.handlers['idle_timeout:printing'](0.)
        self.mod.cmd_VDS_STATUS(Gcmd())            # cached status still works
        for cmd, gcmd in (('VDS_STOP', Gcmd(chamber='A')),
                          ('VDS_START', Gcmd(chamber='A', temp=50, time=60))):
            with self.assertRaises(Gcmd.error):
                getattr(self.mod, 'cmd_' + cmd)(gcmd)
        self.assertTrue(self.mod._busy())
        self.printer.handlers['idle_timeout:ready'](0.)
        self.assertTrue(self.mod._busy())          # 60 s hold-off after busy
        self.mod.busy_until = 0.
        self.assertFalse(self.mod._busy())
        self.mod.link.owner = None

    def test_auto_sync_debounced_and_confirmed(self):
        self.mod.auto_sync = True
        self.mod._auto_timer(0.)                     # baseline, no heating
        self.zc.materials[2] = self.zc.materials[3] = 'ABS'
        self.mod._auto_timer(5.)
        self.zc.materials[2] = self.zc.materials[3] = 'PETG'   # flicker back
        self.mod._auto_timer(10.)
        for t in (15., 20.):
            self.zc.materials[2] = self.zc.materials[3] = 'ABS'
            self.mod._auto_timer(t)
        time.sleep(0.5)
        self.assertFalse(any('M10' in f for f in self.sent()))  # 2 samples only
        self.mod._auto_timer(25.)                    # third equal sample
        time.sleep(0.8)
        self.assertIn('M10 C1 L80 S240', self.sent())
        self.mod._auto_timer(30.)                    # running: pending cleared
        self.assertIsNone(self.mod.pending[1])


if __name__ == '__main__':
    unittest.main()
