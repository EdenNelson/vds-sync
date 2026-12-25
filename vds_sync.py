# FlashForge VDS filament dryer support for Klipper / Z-Mod
#
# (C) 2026 EdenNelson https://github.com/EdenNelson/vds-sync
#
# This file may be distributed under the terms of the GNU GPLv3 license.
#
# Protocol: RS-485, 115200 8N1, ASCII. Host sends "Mxx ...\n", the dryer
# answers "Mxx ok....\r\n". Bad or unknown input gets no answer at all.
# Only the commands in ALLOWED are ever sent: M17 enters the dryer
# bootloader, M18 overrides the vents, M20 is a factory reset.
import fcntl, logging, os, queue, re, select, signal, subprocess, termios
import threading, time

ALLOWED = ('M10', 'M11', 'M13', 'M14', 'M16')
SAVING = ('M10', 'M13')          # dryer writes EEPROM before replying (~220 ms)
TEMP_MIN, TEMP_MAX = 45, 85      # M10 L, deg C
TIME_MIN, TIME_MAX = 60, 2880    # M10 S, minutes
STOCK_PORT = '/dev/ttyS3'        # Creator 5 / 5 Pro, owned by the native screen
CHAMBERS = {'A': 0, 'B': 1, 'BOTH': 2}
FIELDS = ('state', 'mode', 'humidity', 'temperature', 'minutes_left',
          'dehumidify', 'usage_minutes', 'fault_humidity_sensor',
          'fault_ntc', 'fault_overtemp', 'fault_fan')
STATES = {0: 'idle', 2: 'running', 3: 'paused'}
MODES = {0: 'none', 1: 'auto_dehumidify', 2: 'timed'}
AUTO_INTERVAL = 5.               # seconds between material checks
AUTO_STABLE = 3                  # equal samples before a change counts
SPOOLS_PER_CHAMBER = 2
MAP_VARIABLE = 'vds_tool_chambers'   # save_variables: "1:A,2:A,3:B"
BUSY_HOLD = 60.                  # seconds after the toolhead was busy
SILENT_BACKOFF = 300.            # shared port: wait after the dryer went quiet

# Material -> (deg C, minutes). Override with preset_<material>: temp, minutes
DEFAULT_PRESETS = {
    'PLA': (50, 240), 'PLA-CF': (50, 240), 'SILK': (50, 240),
    'PETG': (65, 240), 'PETG-CF': (65, 240), 'PET-CF': (70, 360),
    'ABS': (80, 240), 'ASA': (80, 240), 'HIPS': (65, 240),
    'PA-CF': (85, 480), 'S-PAHT': (85, 480), 'PVA': (50, 480),
    'TPU-90A': (55, 360), 'TPU-95A': (55, 360), 'TPU-64D': (55, 360),
}

M14_RE = re.compile(r'^M14 ok\.\s+\d+\s+A:([\d ]+?)\s+B:([\d ]+?)\s*$')
M16_RE = re.compile(r'^M16 ok\.\s+(\S+)')


def check_preset(temp, minutes):
    if not TEMP_MIN <= temp <= TEMP_MAX:
        raise ValueError("temperature %d outside %d..%d"
                         % (temp, TEMP_MIN, TEMP_MAX))
    if not TIME_MIN <= minutes <= TIME_MAX:
        raise ValueError("time %d outside %d..%d minutes"
                         % (minutes, TIME_MIN, TIME_MAX))


def cmd_start(chamber, temp, minutes):
    check_preset(temp, minutes)
    return "M10 C%d L%d S%d" % (chamber, temp, minutes)


def cmd_stop(chamber):
    return "M11 C%d" % (chamber,)


def cmd_dehumidify(chamber, enable):
    return "M13 C%d L%d" % (chamber, 1 if enable else 0)


def parse_m14(line):
    m = M14_RE.match(line or '')
    if m is None:
        return None
    result = []
    for group in m.groups():
        values = [int(v) for v in group.split()]
        if len(values) != len(FIELDS):
            return None
        ch = dict(zip(FIELDS, values))
        ch['state'] = STATES.get(ch['state'], str(ch['state']))
        ch['mode'] = MODES.get(ch['mode'], str(ch['mode']))
        result.append(ch)
    return result


def choose_preset(materials, presets):
    # Several spools share a chamber: dry at the lowest temperature so
    # nothing softens; use that material's time. Any material without a
    # preset makes the choice unsafe, so nothing is chosen.
    unknown = [m for m in materials if m not in presets]
    if unknown or not materials:
        return None, unknown
    return min(presets[m] for m in materials), []


def firmware_pid():
    for pid in os.listdir('/proc'):
        if not pid.isdigit():
            continue
        try:
            with open('/proc/%s/comm' % (pid,)) as f:
                if f.read().strip() == 'firmwareExe':
                    return int(pid)
        except OSError:
            pass
    return None


class VdsLink:
    """Owns the serial port in a worker thread; one command at a time.

    Shared mode: the stock screen program (firmwareExe) keeps the port open
    and polls the dryer ~9/s. RS-485 has one talker, so each of our
    exchanges freezes firmwareExe (SIGSTOP), drains its in-flight reply,
    talks, drains again and always resumes it (SIGCONT)."""
    def __init__(self, port, poll_interval, on_status, find_owner=None,
                 shared_interval=30., may_freeze=None):
        self.port = port
        self.poll_interval = poll_interval
        self.shared_interval = shared_interval
        self.on_status = on_status       # called from the worker thread
        self.find_owner = find_owner or (lambda: None)  # firmwareExe pid
        self.signal = os.kill
        self.may_freeze = may_freeze or (lambda: True)  # False while busy
        self.guard = None                # resumes firmwareExe if we die
        self.push_back_ok = True
        self.requests = queue.Queue()
        self.stopping = threading.Event()
        self.fd = None
        self.owner = None                # firmwareExe pid when sharing
        self.buf = b''
        self.version = None
        self.waiting = ''
        self.failures = 0
        self.thread = None

    def start(self):
        self._resume(self.find_owner())  # never leave it frozen by a crash
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def stop(self):
        self.stopping.set()
        self.requests.put(None)
        if self.thread is not None:
            self.thread.join(2.)
        self._close()

    def request(self, line, done):
        if line.split()[0] not in ALLOWED:
            raise ValueError("command not allowed: %s" % (line,))
        self.requests.put((line, done))

    def _resume(self, pid):
        if pid is not None:
            try:
                self.signal(pid, signal.SIGCONT)
            except OSError:
                pass

    def _open(self):
        owner = self.find_owner()
        fd = os.open(self.port, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        if owner is None:
            # Exclusive: configure the port. Shared: firmwareExe already
            # set 115200 8N1 raw, and termios is shared, so leave it alone.
            try:
                attrs = termios.tcgetattr(fd)
                attrs[0] = 0                                # iflag
                attrs[1] = 0                                # oflag
                attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
                attrs[3] = 0                                # lflag
                attrs[4] = attrs[5] = termios.B115200
                attrs[6][termios.VMIN] = 0
                attrs[6][termios.VTIME] = 0
                termios.tcsetattr(fd, termios.TCSANOW, attrs)
                termios.tcflush(fd, termios.TCIOFLUSH)
            except termios.error:
                os.close(fd)
                raise
        self.fd = fd
        self.owner = owner
        self.buf = b''
        self.failures = 0
        if owner is not None:
            self._start_guard(owner)

    def _start_guard(self, owner):
        # SIGTERM/SIGKILL of Klipper skips every finally: a child shell
        # sends SIGCONT as soon as our end of its stdin pipe closes.
        try:
            self.guard = subprocess.Popen(
                ['/bin/sh', '-c', 'cat >/dev/null; kill -CONT %d' % (owner,)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True)
        except OSError:
            logging.exception("vds_sync: cannot start resume guard")
            self.guard = None

    def _close(self):
        if self.guard is not None:
            try:
                self.guard.stdin.close()
                self.guard.wait(1.)
            except Exception:
                pass
            self.guard = None
        if self.fd is not None:
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None

    def _read_line(self, deadline):
        while b'\n' not in self.buf:
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            r, _, _ = select.select([self.fd], [], [], left)
            if r:
                data = os.read(self.fd, 256)
                if not data:
                    raise OSError("serial port closed")
                self.buf += data
        line, self.buf = self.buf.split(b'\n', 1)
        return line.rstrip(b'\r').decode('ascii', 'replace')

    def _drain(self, secs):
        deadline = time.monotonic() + secs
        while self._read_line(deadline) is not None:
            pass
        self.buf = b''

    def _transact(self, line):
        # Frames end on line idle: one command, then wait for its reply
        self._drain(0.)
        termios.tcflush(self.fd, termios.TCIFLUSH)
        cmd = line.split()[0]
        os.write(self.fd, (line + '\n').encode('ascii'))
        timeout = 0.8 if cmd in SAVING else 0.3
        deadline = time.monotonic() + timeout
        while True:
            reply = self._read_line(deadline)
            if reply is None or reply.startswith(cmd + ' ok'):
                time.sleep(0.02)
                return reply

    def _poll(self):
        status = parse_m14(self._transact('M14'))
        if status is None:
            self.failures += 1
            if self.failures >= 3:
                self.on_status(None)
            return
        self.failures = 0
        if self.version is None:
            m = M16_RE.match(self._transact('M16') or '')
            self.version = m.group(1) if m else '?'
        self.on_status(status)

    def _settle(self, secs):
        # Raw bytes on the bus while firmwareExe is frozen: the tail of its
        # last exchange. They are given back to it before it resumes.
        data, deadline = self.buf, time.monotonic() + secs
        self.buf = b''
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                return data
            if select.select([self.fd], [], [], left)[0]:
                chunk = os.read(self.fd, 256)
                if not chunk:
                    raise OSError("serial port closed")
                data += chunk

    def _push_back(self, data):
        if not data or not self.push_back_ok:
            return
        try:
            for b in data:
                fcntl.ioctl(self.fd, termios.TIOCSTI, bytes([b]))
        except OSError as e:
            self.push_back_ok = False
            logging.info("vds_sync: cannot return bytes to firmwareExe: %s", e)

    def _exchange(self, line, done):
        """Returns 'ok', 'busy' or 'foreign'. done() is called exactly once
        when given, after firmwareExe has been resumed."""
        owner, frozen, saved = self.owner, False, b''
        reply, result = None, 'ok'
        try:
            if owner is not None:
                if not self.may_freeze():
                    result = 'busy'
                    return result
                self.signal(owner, signal.SIGSTOP)
                frozen = True
                # its last poll or command may still be answered (~220 ms)
                saved = self._settle(0.3)
                lines = saved.split(b'\n')
                if lines[-1] or any(l and not l.startswith(b'M14 ok')
                                    for l in lines[:-1]):
                    # not plain status traffic (a VDS tab command, a dryer
                    # firmware update...): write nothing
                    result = 'foreign'
                    return result
            if done is not None:
                if owner is not None and not self.may_freeze():
                    result = 'busy'
                    return result
                reply = self._transact(line)
            if owner is None or self.may_freeze():
                self._poll()
            return result
        finally:
            try:
                if frozen:
                    try:
                        self._drain(0.02)   # nothing of ours left for it
                    finally:
                        self._push_back(saved)
            finally:
                if frozen:
                    self._resume(owner)
                if done is not None:
                    done(reply)

    def _fail_pending(self):
        while True:
            try:
                item = self.requests.get_nowait()
            except queue.Empty:
                return
            if item:
                item[1](None)

    def _connect(self):
        try:
            self._open()
            self.waiting = ''
            return True
        except (OSError, termios.error) as e:
            self.waiting = 'cannot open %s: %s' % (self.port, e)
        logging.info("vds_sync: %s", self.waiting)
        self.on_status(None)
        self._fail_pending()
        return False

    def _run(self):
        next_poll = 0.
        while not self.stopping.is_set():
            if self.fd is None and not self._connect():
                self.stopping.wait(5.)
                continue
            try:
                item = self.requests.get(
                    timeout=max(0., next_poll - time.monotonic()))
            except queue.Empty:
                item = False
            if item is None:
                break
            done = item[1] if item else None
            if self.find_owner() != self.owner:
                # firmwareExe appeared, restarted or went away: reopen
                self._close()
                if done is not None:
                    done(None)
                continue
            result = 'error'
            try:
                result = self._exchange(item[0] if item else None, done)
            except Exception:
                logging.exception("vds_sync: serial error on %s", self.port)
                self._close()
                self.on_status(None)
            self.waiting = {'busy': 'printer busy, dryer link paused',
                            'foreign': 'stock screen is talking to the dryer',
                            }.get(result, '')
            interval = self.poll_interval
            if self.owner is not None:
                interval = self.shared_interval
                if result == 'foreign':
                    interval = 2.
                elif result == 'busy':
                    interval = 5.
                elif self.failures:
                    interval = SILENT_BACKOFF
            next_poll = time.monotonic() + interval


class VdsSync:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        self.port = config.get('serial', STOCK_PORT)
        poll = config.getfloat('poll_interval', 2., minval=0.5, maxval=60.)
        shared = config.getfloat('shared_poll_interval', 30., minval=10.,
                                 maxval=600.)
        self.auto_sync = config.getboolean('auto_sync', False)
        # Which spool sits in which chamber is only known to the user:
        # set with VDS_MAP, saved in save_variables. Unmapped = not dried.
        self.tool_map = {}
        self.presets = dict(DEFAULT_PRESETS)
        for opt in config.get_prefix_options('preset_'):
            try:
                temp, minutes = [int(v) for v in config.get(opt).split(',')]
                check_preset(temp, minutes)
            except ValueError as e:
                raise config.error("vds_sync: %s: %s" % (opt, e))
            self.presets[opt[len('preset_'):].upper()] = (temp, minutes)
        find = firmware_pid if self.port == STOCK_PORT else None
        self.link = VdsLink(self.port, poll, self._worker_status, find,
                            shared, lambda: not self._busy())
        # a previous Klipper may have been killed with firmwareExe frozen
        self.link._resume(self.link.find_owner())
        self.chambers = None
        self.toolhead_busy = False
        self.busy_until = time.monotonic() + 10.   # let the boot settle
        self.seen = [None, None]          # last accepted material set
        self.candidate = [None, None]     # (set, count) while debouncing
        self.pending = [None, None]       # (line, deadline) of an auto start
        self.printer.register_event_handler("klippy:ready", self._ready)
        self.printer.register_event_handler("klippy:shutdown",
                                            self._shutdown)
        self.printer.register_event_handler("klippy:disconnect",
                                            self._disconnect)
        for event, busy in (('printing', True), ('ready', False),
                            ('idle', False)):
            self.printer.register_event_handler(
                'idle_timeout:' + event,
                lambda *args, busy=busy: self._set_busy(busy))
        for name in ('VDS_STATUS', 'VDS_START', 'VDS_STOP', 'VDS_DEHUMIDIFY',
                     'VDS_SYNC', 'VDS_MAP', 'VDS_AUTO_SYNC'):
            self.gcode.register_command(
                name, getattr(self, 'cmd_' + name),
                when_not_ready=name in ('VDS_STATUS', 'VDS_STOP'),
                desc=getattr(self, 'cmd_%s_help' % (name,)))

    def _set_busy(self, busy):
        # Freezing firmwareExe during a print, toolchange or filament load
        # is not safe. idle_timeout reports a busy toolhead at once; screen
        # driven sequences pause between steps, so hold off for a while.
        self.toolhead_busy = busy
        if busy:
            self.busy_until = time.monotonic() + BUSY_HOLD

    def _busy(self):
        # Also called from the worker thread: attribute reads only
        if self.printer.is_shutdown():
            return False
        if self.toolhead_busy or time.monotonic() < self.busy_until:
            return True
        ps = self.printer.lookup_object('print_stats', None)
        return getattr(ps, 'state', '') in ('printing', 'paused')

    def _ready(self):
        sv = self.printer.lookup_object('save_variables', None)
        saved = sv.allVariables.get(MAP_VARIABLE) if sv is not None else None
        for item in str(saved or '').split(','):
            tool, _, chamber = item.partition(':')
            if tool.isdigit() and chamber in ('A', 'B'):
                self.tool_map[int(tool)] = chamber
        self.link.start()
        self.reactor.register_timer(self._auto_timer, self.reactor.NOW)

    def _shutdown(self):
        # Printer fault or M112: stop any drying run if the link still works
        if self.chambers and any(ch['state'] != 'idle'
                                 for ch in self.chambers):
            logging.info("vds_sync: klippy shutdown, stopping dryer")
            self.link.request(cmd_stop(2), lambda reply: None)

    def _disconnect(self):
        # The dryer has no host timeout: a running chamber keeps drying
        # until its time ends. A Klipper restart does not stop it.
        self.link.stop()

    def _worker_status(self, status):
        self.reactor.register_async_callback(
            lambda e: setattr(self, 'chambers', status))

    def _send(self, line):
        completion = self.reactor.completion()
        def done(reply):
            self.reactor.register_async_callback(
                lambda e: completion.complete(reply))
        self.link.request(line, done)
        return completion.wait(self.reactor.monotonic() + 3.)

    def _check_link(self, gcmd, need_status=True):
        if self.link.owner is not None and self._busy():
            raise gcmd.error("vds_sync: printer is busy; the dryer port is "
                             "shared with the screen, try after the print")
        if need_status and self.chambers is None:
            raise gcmd.error("vds_sync: no answer from the dryer on %s%s"
                             % (self.port, ' (%s)' % (self.link.waiting,)
                                if self.link.waiting else ''))

    def _chamber(self, gcmd):
        name = gcmd.get('CHAMBER').upper()
        if name not in CHAMBERS:
            raise gcmd.error("vds_sync: CHAMBER must be A, B or BOTH")
        return CHAMBERS[name]

    def _start(self, chamber, temp, minutes):
        # Returns an error string or None. "M10 ok." can be lost, and it
        # is also sent when a latched fault refuses the start: M14 decides.
        line = cmd_start(chamber, temp, minutes)
        reply = self._send(line)
        status = parse_m14(self._send('M14'))
        if status is None:
            return "%s: no status from the dryer, start not confirmed" % (line,)
        self.chambers = status
        for i in ((0, 1) if chamber == 2 else (chamber,)):
            if (status[i]['state'], status[i]['mode']) != ('running', 'timed'):
                return ("%s: chamber %s did not start (reply %r, faults %s)"
                        % (line, 'AB'[i], reply,
                           [f for f in FIELDS[7:] if status[i][f]]))
        return None

    def _materials(self, eventtime):
        zc = self.printer.lookup_object('zmod_color', None)
        if zc is None:
            return None
        slots = zc.get_status(eventtime).get('slots') or []
        if not slots:
            return None
        # Every material set for the chamber's tools, loaded or not: an
        # unloaded spool still sits in the dryer.
        types = {int(s['ID']): s['Material'].upper() for s in slots}
        return [sorted(set(types[t] for t in self._tools(name) if t in types))
                for name in 'AB']

    def _tools(self, chamber):
        return sorted(t for t, c in self.tool_map.items() if c == chamber)

    def _auto_timer(self, eventtime):
        try:
            self._auto_check(eventtime)
        except Exception:
            logging.exception("vds_sync: auto sync check failed")
        return eventtime + AUTO_INTERVAL

    def _auto_check(self, eventtime):
        if self.chambers is None or (self.link.owner is not None
                                     and self._busy()):
            return                  # material changes are handled later
        for idx in (0, 1):
            pending = self.pending[idx]
            if pending is not None:
                ch = self.chambers[idx]
                if (ch['state'], ch['mode']) == ('running', 'timed'):
                    self.pending[idx] = None
                elif eventtime > pending[1]:
                    self.pending[idx] = None
                    self._notify("auto sync %s did not start chamber %s"
                                 % (pending[0], 'AB'[idx]))
        materials = self._materials(eventtime)
        if materials is None:
            return
        for idx in (0, 1):
            new = materials[idx]
            if self.seen[idx] is None:
                self.seen[idx] = new          # baseline: no heating on boot
                continue
            if new == self.seen[idx]:
                self.candidate[idx] = None
                continue
            count = 1
            if self.candidate[idx] and self.candidate[idx][0] == new:
                count = self.candidate[idx][1] + 1
            self.candidate[idx] = (new, count)
            if count < AUTO_STABLE:
                continue
            self.seen[idx], self.candidate[idx] = new, None
            if not self.auto_sync:
                continue
            name = 'AB'[idx]
            if not new:
                continue                    # no tools mapped to this chamber
            if self.chambers[idx]['state'] != 'idle':
                self._notify("chamber %s material is now %s while drying; "
                             "run VDS_SYNC CHAMBER=%s to re-sync"
                             % (name, new, name))
                continue
            preset, unknown = choose_preset(new, self.presets)
            if preset is None:
                self._notify("chamber %s: no preset for %s, not drying"
                             % (name, unknown or 'empty chamber'))
                continue
            line = cmd_start(idx, preset[0], preset[1])
            self.pending[idx] = (line, eventtime + 10.)
            self._notify("auto sync chamber %s %s: %s" % (name, new, line))
            self.link.request(line, lambda reply: None)

    def _notify(self, msg):
        logging.info("vds_sync: %s", msg)
        self.gcode.respond_info("VDS: " + msg)

    cmd_VDS_STATUS_help = "Show FlashForge VDS dryer status"
    def cmd_VDS_STATUS(self, gcmd):
        # cached status only: never touches the bus, so never refused
        if self.chambers is None:
            raise gcmd.error("vds_sync: no answer from the dryer on %s%s"
                             % (self.port, ' (%s)' % (self.link.waiting,)
                                if self.link.waiting else ''))
        lines = ["VDS %s on %s (%s), auto sync %s%s" % (
            self.link.version, self.port,
            'shared' if self.link.owner is not None else 'exclusive',
            'on' if self.auto_sync else 'off',
            ', paused: printer busy' if self.link.owner is not None
            and self._busy() else '')]
        for i, ch in enumerate(self.chambers):
            faults = [f[6:] for f in FIELDS[7:] if ch[f]]
            lines.append("%s: %s/%s %d C %d%% RH, %d min left%s%s" % (
                'AB'[i], ch['state'], ch['mode'], ch['temperature'],
                ch['humidity'], ch['minutes_left'],
                ', dehumidify' if ch['dehumidify'] else '',
                ', FAULT ' + ','.join(faults) if faults else ''))
        gcmd.respond_info("\n".join(lines))

    cmd_VDS_START_help = "Start drying: CHAMBER=A|B|BOTH TEMP=45..85 TIME=60..2880"
    def cmd_VDS_START(self, gcmd):
        self._check_link(gcmd)
        chamber = self._chamber(gcmd)
        temp = gcmd.get_int('TEMP', minval=TEMP_MIN, maxval=TEMP_MAX)
        minutes = gcmd.get_int('TIME', minval=TIME_MIN, maxval=TIME_MAX)
        error = self._start(chamber, temp, minutes)
        if error:
            raise gcmd.error("vds_sync: " + error)
        gcmd.respond_info("VDS: drying %s at %d C for %d min"
                          % (gcmd.get('CHAMBER').upper(), temp, minutes))

    cmd_VDS_STOP_help = "Stop drying: CHAMBER=A|B|BOTH"
    def cmd_VDS_STOP(self, gcmd):
        self._check_link(gcmd, need_status=False)
        if self._send(cmd_stop(self._chamber(gcmd))) is None:
            raise gcmd.error("vds_sync: dryer did not answer M11")
        gcmd.respond_info("VDS: stopped")

    cmd_VDS_DEHUMIDIFY_help = "Dryer auto dehumidify: CHAMBER=A|B|BOTH ENABLE=0|1"
    def cmd_VDS_DEHUMIDIFY(self, gcmd):
        self._check_link(gcmd)
        line = cmd_dehumidify(self._chamber(gcmd),
                              gcmd.get_int('ENABLE', minval=0, maxval=1))
        if self._send(line) is None:
            raise gcmd.error("vds_sync: dryer did not answer M13")
        gcmd.respond_info("VDS: %s" % (line,))

    cmd_VDS_SYNC_help = "Start drying from the chamber materials: [CHAMBER=A|B|BOTH]"
    def cmd_VDS_SYNC(self, gcmd):
        self._check_link(gcmd)
        materials = self._materials(self.reactor.monotonic())
        if materials is None:
            raise gcmd.error("vds_sync: no material data from zmod_color")
        chamber = self._chamber(gcmd) if gcmd.get('CHAMBER', None) else 2
        errors = []
        for idx in ((0, 1) if chamber == 2 else (chamber,)):
            name = 'AB'[idx]
            if not self._tools(name):
                errors.append("chamber %s: no tools mapped (VDS_MAP)" % (name,))
                continue
            preset, unknown = choose_preset(materials[idx], self.presets)
            if preset is None:
                errors.append("chamber %s: no preset for %s"
                              % (name, unknown or 'empty chamber'))
                continue
            error = self._start(idx, preset[0], preset[1])
            if error:
                errors.append(error)
            else:
                gcmd.respond_info("VDS: chamber %s %s: %d C %d min"
                                  % (name, materials[idx], preset[0],
                                     preset[1]))
        if errors:
            raise gcmd.error("vds_sync: " + "; ".join(errors))

    cmd_VDS_MAP_help = "Spool location: TOOL=1.. CHAMBER=A|B|NONE (no args: dialog)"
    def cmd_VDS_MAP(self, gcmd):
        tool = gcmd.get_int('TOOL', None, minval=1)
        if tool is None:
            return self._map_dialog(gcmd)
        chamber = gcmd.get('CHAMBER').upper()
        if chamber not in ('A', 'B', 'NONE'):
            raise gcmd.error("vds_sync: CHAMBER must be A, B or NONE")
        new = dict(self.tool_map)
        new.pop(tool, None)
        if chamber != 'NONE':
            if len([t for t, c in new.items() if c == chamber]) >= SPOOLS_PER_CHAMBER:
                raise gcmd.error("vds_sync: chamber %s already holds %d spools"
                                 % (chamber, SPOOLS_PER_CHAMBER))
            new[tool] = chamber
        self.tool_map = new
        if self.printer.lookup_object('save_variables', None) is not None:
            value = ','.join('%d:%s' % i for i in sorted(new.items()))
            self.gcode.run_script_from_command(
                "SAVE_VARIABLE VARIABLE=%s VALUE='\"%s\"'"
                % (MAP_VARIABLE, value))
        if gcmd.get_int('DIALOG', 0):
            return self._map_dialog(gcmd)
        gcmd.respond_info("VDS: chamber A: tools %s, chamber B: tools %s"
                          % (self._tools('A') or 'none',
                             self._tools('B') or 'none'))

    def _map_dialog(self, gcmd):
        # Klipper prompt dialog, as Z-Mod's own menus (Fluidd / Mainsail)
        zc = self.printer.lookup_object('zmod_color', None)
        slots = zc.get_status(self.reactor.monotonic()).get('slots', []) if zc else []
        materials = {int(s['ID']): s['Material'] for s in slots}
        tools = sorted(set(materials) | set(self.tool_map)) or [1, 2, 3, 4]
        out = ["action:prompt_begin VDS: spool location"]
        for t in tools:
            current = self.tool_map.get(t, 'NONE')
            out.append("action:prompt_text Tool %d (%s)"
                       % (t, materials.get(t, '?')))
            out.append("action:prompt_button_group_start")
            for chamber in ('A', 'B', 'NONE'):
                out.append("action:prompt_button %s|VDS_MAP TOOL=%d CHAMBER=%s"
                           " DIALOG=1|%s" % (chamber.lower() if chamber == 'NONE'
                                              else chamber, t, chamber,
                                              '2E7D32' if chamber == current
                                              else '616161'))
            out.append("action:prompt_button_group_end")
        out.append("action:prompt_footer_button Close|"
                   "RESPOND TYPE=command MSG=action:prompt_end")
        out.append("action:prompt_show")
        for line in out:
            gcmd.respond_raw("// " + line)

    cmd_VDS_AUTO_SYNC_help = "Dry when a chamber's materials change: ENABLE=0|1"
    def cmd_VDS_AUTO_SYNC(self, gcmd):
        self.auto_sync = bool(gcmd.get_int('ENABLE', minval=0, maxval=1))
        gcmd.respond_info("VDS: auto sync %s"
                          % ('on' if self.auto_sync else 'off'))

    def get_status(self, eventtime):
        chambers = self.chambers or [{}, {}]
        return {'connected': self.chambers is not None,
                'mode': ('shared' if self.link.owner is not None
                         else 'exclusive'),
                'waiting': self.link.waiting,
                'version': self.link.version or '',
                'auto_sync': self.auto_sync,
                'tools_a': self._tools('A'), 'tools_b': self._tools('B'),
                'chamber_a': chambers[0], 'chamber_b': chambers[1]}


def load_config(config):
    return VdsSync(config)
