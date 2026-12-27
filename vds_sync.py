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
#
# Sync: the dryer knows no materials. The stock screen (firmwareExe) keeps
# a material per chamber and fills in that material's recommended drying
# temperature and time from its own table. VDS_SYNC sets that chamber
# material from the tools mapped to the chamber. It never starts drying.
import fcntl, hashlib, json, logging, os, queue, re, select, signal, struct
import subprocess, termios, threading, time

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
AUTO_VARIABLE = 'vds_auto_sync'      # save_variables: 0 / 1
BUSY_HOLD = 60.                  # seconds after the toolhead was busy
LINK_NOT_READY, PRINTER_BUSY = 'dryer link not ready', 'printer busy'
TRANSIENT = (LINK_NOT_READY, PRINTER_BUSY)   # a sync is tried again later
NO_GUARD = 'resume guard not running'
STARTED_WAIT = 5.                # seconds more for a request already started
SILENT_BACKOFF = 300.            # shared port: wait after the dryer went quiet

# Stock screen (Creator 5 Pro firmware 2.0.2) chamber material
STOCK_CONFIG = '/usr/data/firmwareRes/config/'
TABLE_FILE = 'filament_drying.conf'   # NAME=temp,minutes,max_temp
DEVICE_FILE = 'device_config.conf'    # [FILAMENT] A=NAME B=NAME
TOOLS_FILE = 'filament.json'          # exN_filament_type: index below
SCREEN_EXE = '/usr/prog/PROGRAM/software/firmwareExe'
# Stock screen builds (firmwareExe md5, Z-Mod patched and stock) -> address
# of chamber A's material std::string in its RAM; chamber B follows at +0x18.
# Only C5 Pro 2.0.2 is hardware-tested; the others come from static analysis.
SCREEN_BUILDS = {
    'd78e3568072367128e1c3d1048d52c64': ('C5 Pro 2.0.2', 0x1422230),
    '540ea0b62024062fed301a632cebd5ab': ('C5 Pro 2.0.2', 0x1422230),
    'a4e8b946aa65a16679974110807fcec8': ('C5 2.0.2', 0x1421550),
    '928a14ef17cf1a2dd528dab318cfc1bb': ('C5 2.0.2', 0x1421550),
    'decae3157709b8de8e4aac8cb63952eb': ('C5 Pro 2.0.0', 0x13ba510),
    '01c4480248a21fd33528ae0eeb38b5a5': ('C5 Pro 2.0.0', 0x13ba510),
    '7d0425ace702cfda734d7cc27e60bf6e': ('C5 2.0.0', 0x13ba1f0),
    'd6a0d7c31eb16e0520e25c67a8b6221a': ('C5 2.0.0', 0x13ba1f0),
    '7a4377546ec501efccc0b50e42177a14': ('C5 Pro 1.9.9', 0x13780f0),
    '2b92736aba576885378d5684d3370072': ('C5 Pro 1.9.9', 0x13780f0),
    '1a02461a6106324ce3bdd2a33b3bc03e': ('C5 1.9.9', 0x1377460),
    '50bce9af77fb537e2170087102785d4a': ('C5 1.9.9', 0x1377460),
}
CHAMBER_OFFSET = {'A': 0, 'B': 0x18}
# The screen's tool material types, in its order (firmwareExe 2.0.2).
# zmod_color before Z-Mod 1.7.9 used a shorter list without PAHT-CF, so its
# names were wrong from index 8 on, and past its end it reported PLA.
STOCK_TYPES = ('PLA', 'PETG', 'PLA-CF', 'PETG-CF', 'ABS', 'ASA', 'SILK',
               'PET-CF', 'PAHT-CF', 'S-PAHT', 'S-Multi', 'PA-CF', 'HIPS',
               'PVA', 'TPU-90A', 'TPU-95A', 'TPU-64D', 'BVOH', 'ASA-CF',
               'ASA-GF', 'ABS-GF', 'PPA-CF', 'PPS-CF')

M14_RE = re.compile(r'^M14 ok\.\s+\d+\s+A:([\d ]+?)\s+B:([\d ]+?)\s*$')
M16_RE = re.compile(r'^M16 ok\.\s+(\S+)')


def check_limits(temp, minutes):
    if not TEMP_MIN <= temp <= TEMP_MAX:
        raise ValueError("temperature %d outside %d..%d"
                         % (temp, TEMP_MIN, TEMP_MAX))
    if not TIME_MIN <= minutes <= TIME_MAX:
        raise ValueError("time %d outside %d..%d minutes"
                         % (minutes, TIME_MIN, TIME_MAX))


def cmd_start(chamber, temp, minutes):
    check_limits(temp, minutes)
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


def load_table(path):
    # Parsed and clamped as firmwareExe does when it boots
    table = {}
    with open(path, encoding='utf-8', errors='replace') as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            name, _, values = line.partition('=')
            values = values.split(',')
            try:
                temp, minutes = int(values[0]), int(values[1])
            except (ValueError, IndexError):
                continue
            if len(values) == 3:
                table[name.strip()] = (min(max(temp, 50), TEMP_MAX),
                                       min(max(minutes, TIME_MIN), TIME_MAX))
    return table


def choose_material(materials, table):
    # Spools sharing a chamber: the lowest drying temperature wins so that
    # nothing softens; on a tie, the longer time. Names match the stock
    # table ignoring case. Any name not in the table: no choice.
    names = {n.upper(): n for n in table}
    def key(m):
        m = m.upper()                       # TPU-90A/95A/64D -> TPU
        return 'TPU' if m.startswith('TPU-') and m not in names else m
    unknown = [m for m in materials if key(m) not in names]
    if unknown or not materials:
        return None, unknown
    return min((names[key(m)] for m in materials),
               key=lambda n: (table[n][0], -table[n][1])), []


def write_device_config(path, plan):
    # Same file firmwareExe reads at boot. tmp + rename, as it does, but
    # with a tmp name of our own: its save may be frozen half way.
    with open(path, encoding='utf-8') as f:
        lines = f.read().splitlines()
    out, section, todo = [], None, dict(plan)
    for line in lines:
        s = line.strip()
        if s.startswith('[') and s.endswith(']'):
            if section == 'FILAMENT':
                out += ['%s=%s' % i for i in sorted(todo.items())]
                todo = {}
            section = s[1:-1]
        elif section == 'FILAMENT' and s.partition('=')[0].strip() in plan:
            chamber = s.partition('=')[0].strip()
            if chamber not in todo:
                continue                             # duplicate key
            line = '%s=%s' % (chamber, todo.pop(chamber))
        out.append(line)
    if todo:
        if section != 'FILAMENT':
            out += ['', '[FILAMENT]']
        out += ['%s=%s' % i for i in sorted(todo.items())]
    tmp = path + '.vds_sync.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write('\n'.join(out) + '\n')
        f.flush()
        os.fsync(f.fileno())
    os.rename(tmp, path)
    fd = os.open(os.path.dirname(path) or '.', os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_screen_materials(mem_path, base, plan, check_only=False):
    # firmwareExe must be stopped. Its chamber material is a std::string
    # with the text inline (at most 15 characters): text, NUL, length.
    # Every chamber is checked before anything is written.
    with open(mem_path, 'r+b', buffering=0) as mem:
        for chamber, name in plan.items():
            addr = base + CHAMBER_OFFSET[chamber]
            mem.seek(addr)
            ptr, length = struct.unpack('<II', mem.read(8))
            if ptr != addr + 8 or length > 15 or len(name.encode('ascii')) > 15:
                raise ValueError("unexpected stock screen memory layout")
        if check_only:
            return
        for chamber, name in plan.items():
            addr = base + CHAMBER_OFFSET[chamber]
            mem.seek(addr + 8)
            mem.write(name.encode('ascii') + b'\0')
            mem.seek(addr + 4)
            mem.write(struct.pack('<I', len(name)))


def screen_md5(path):
    md5 = hashlib.md5()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(65536), b''):
            md5.update(chunk)
    return md5.hexdigest()


def wait_stopped(pid, timeout=1.):
    # SIGSTOP is asynchronous: wait until every thread has stopped
    deadline = time.monotonic() + timeout
    while True:
        states = []
        for task in os.listdir('/proc/%d/task' % (pid,)):
            with open('/proc/%d/task/%s/stat' % (pid, task)) as f:
                states.append(f.read().rpartition(')')[2].split()[0])
        if states and all(s in 'Tt' for s in states):
            return
        if time.monotonic() > deadline:
            raise OSError("stock screen did not stop")
        time.sleep(0.01)


def loaded_materials(slots, stock=None):
    # zmod_color slots -> {tool: material} for tools with filament loaded.
    # An empty tool keeps its last material (the screen shows it as "/"):
    # it counts as nothing, as does an unset material ("?"). With the
    # screen's own filament.json (stock), its type index names the material.
    out = {}
    for s in slots:
        tool, name = int(s['ID']), s.get('Material')
        if stock is not None:
            idx = stock.get('ex%d_filament_type' % (tool - 1))
            name = (STOCK_TYPES[idx] if isinstance(idx, int)
                    and 0 <= idx < len(STOCK_TYPES) else 'type %s' % (idx,))
        if s.get('hasFilament') and name not in (None, '', '?'):
            out[tool] = name.upper()
    return out


def read_stock_tools(zc):
    # The screen's tool materials, when the screen is on
    if not getattr(zc, 'display', False):
        return None
    try:
        with open(STOCK_CONFIG + TOOLS_FILE) as f:
            # a JSON object followed by a C comment the screen appends
            data = json.JSONDecoder().raw_decode(f.read().lstrip())[0]
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}                   # no data; older zmod_color names are wrong


def firmware_pid():
    try:
        pids = os.listdir('/proc')
    except OSError:
        return None
    for pid in pids:
        if not pid.isdigit():
            continue
        try:
            with open('/proc/%s/comm' % (pid,)) as f:
                if f.read().strip() == 'firmwareExe':
                    return int(pid)
        except OSError:
            pass
    return None


class Ticket:
    """A queued request: the caller may cancel it until the worker starts
    it. A request reported as failed is then never sent afterwards."""
    def __init__(self):
        self.lock, self.state = threading.Lock(), 'queued'

    def cancel(self):
        with self.lock:
            if self.state == 'queued':
                self.state = 'cancelled'
            return self.state == 'cancelled'

    def begin(self):
        with self.lock:
            if self.state == 'cancelled':
                return False
            self.state = 'started'
            return True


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
        self.wait_stopped = wait_stopped
        self.may_freeze = may_freeze or (lambda: True)  # False while busy
        self.guard = None                # resumes firmwareExe if we die
        self.guard_failed = False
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
        # Requests already queued (the STOP from a klippy shutdown) still go
        # out: the worker ends at the sentinel, then releases port and guard
        self.stopping.set()
        self.requests.put(None)
        if self.thread is not None:
            self.thread.join(2 * STARTED_WAIT)
            if self.thread.is_alive():
                return                  # it closes everything when done
        self._close()

    def request(self, line, done):
        if line.split()[0] not in ALLOWED:
            raise ValueError("command not allowed: %s" % (line,))
        ticket = Ticket()
        self.requests.put((line, done, ticket))
        return ticket

    def request_frozen(self, fn, done, prepare=None):
        # In the worker: prepare(pid) first, then fn(pid) with firmwareExe
        # stopped (pid None when it is not running). done(('ran', error or
        # None)) when it ran or was refused; done(None) when the request was
        # dropped (link reset) and nothing ran.
        ticket = Ticket()
        self.requests.put((fn, done, prepare, ticket))
        return ticket

    def _frozen_call(self, fn, done, prepare=None):
        owner, frozen, result = self.owner, False, None
        try:
            if prepare is not None:
                result = prepare(owner)
                if result:
                    return 'ok'
            if owner is not None:
                if not self.may_freeze():
                    result = PRINTER_BUSY
                    return 'busy'
                if not self._guard_ok(owner):
                    result = NO_GUARD
                    return 'noguard'
                self.signal(owner, signal.SIGSTOP)
                frozen = True
                self.wait_stopped(owner)
            result = fn(owner)
            return 'ok'
        except Exception as e:
            logging.exception("vds_sync: stock screen update failed")
            result = str(e) or e.__class__.__name__
            return 'ok'
        finally:
            if frozen:
                self._resume(owner)
            self.waiting = self._reason('noguard' if result == NO_GUARD
                                        else 'busy' if result == PRINTER_BUSY
                                        else 'ok')
            done(('ran', result))

    @staticmethod
    def _reason(result):
        return {'busy': 'printer busy, dryer link paused',
                'foreign': 'stock screen is talking to the dryer',
                'noguard': NO_GUARD + ', dryer link paused',
                'nostop': 'stock screen did not stop, dryer link paused',
                }.get(result, '')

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

    def _guard_ok(self, owner):
        # firmwareExe is only ever stopped while the guard runs: without it
        # a killed Klipper would leave the stock screen frozen
        if self.guard is None or self.guard.poll() is not None:
            self._start_guard(owner)
        return self.guard is not None and self.guard.poll() is None

    def _start_guard(self, owner):
        # SIGTERM/SIGKILL of Klipper skips every finally: a child shell
        # sends SIGCONT as soon as our end of its stdin pipe closes.
        try:
            self.guard = subprocess.Popen(
                ['/bin/sh', '-c', 'cat >/dev/null; kill -CONT %d' % (owner,)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, close_fds=True)
        except OSError:
            if not self.guard_failed:   # logged once, retried every 5 s
                logging.exception("vds_sync: cannot start resume guard")
            self.guard_failed = True
            self.guard = None
            return
        self.guard_failed = False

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
        """Returns 'ok', 'busy', 'noguard', 'nostop' or 'foreign'. done() is
        called exactly once when given, after firmwareExe has been resumed."""
        owner, frozen, saved = self.owner, False, b''
        reply, result = None, 'ok'
        try:
            if owner is not None:
                if not self.may_freeze():
                    result = 'busy'
                    return result
                if not self._guard_ok(owner):
                    result = 'noguard'
                    self.on_status(None)        # no status without freezing
                    return result
                self.signal(owner, signal.SIGSTOP)
                frozen = True
                try:
                    self.wait_stopped(owner)
                except OSError as e:
                    logging.info("vds_sync: %s", e)
                    result = 'nostop'           # still running: write nothing
                    return result
                # its last poll or command may still be answered (~220 ms)
                saved = self._settle(0.3)
                lines = saved.split(b'\n')
                if lines[-1] or any(l and parse_m14(l.decode('ascii', 'replace')
                                                    .strip()) is None
                                    for l in lines[:-1]):
                    # not plain status traffic (a VDS tab command, a dryer
                    # firmware update...): write nothing
                    result = 'foreign'
                    return result
                # the guard sends SIGCONT when it exits: it must still run,
                # and firmwareExe must still be stopped, before we write
                if self.guard is None or self.guard.poll() is not None:
                    result = 'noguard'
                    return result
                try:
                    self.wait_stopped(owner, 0.)
                except OSError:
                    result = 'nostop'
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
                        if result not in ('foreign', 'nostop', 'noguard'):
                            self._drain(0.02)   # nothing of ours left for it
                    finally:
                        self._push_back(saved)
            finally:
                if frozen:
                    self._resume(owner)
                self.waiting = self._reason(result)  # before done() wakes
                if done is not None:                 # the caller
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
        while True:
            if self.fd is None and not self._connect():
                if self.stopping.wait(5.):
                    break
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
            if item and not item[-1].begin():
                continue                # the caller gave up: never sent
            result = 'error'
            try:
                if item and callable(item[0]):
                    result = self._frozen_call(*item[:3])
                else:
                    result = self._exchange(item[0] if item else None, done)
            except Exception:
                logging.exception("vds_sync: serial error on %s", self.port)
                self._close()
                self.on_status(None)
            self.waiting = self._reason(result)
            interval = self.poll_interval
            if self.owner is not None:
                interval = self.shared_interval
                if result == 'foreign':
                    interval = BUSY_HOLD    # e.g. a dryer update from the screen
                elif result in ('busy', 'noguard'):    # nothing was stopped
                    interval = 5.
                elif self.failures:
                    interval = SILENT_BACKOFF
            next_poll = time.monotonic() + interval
        self._close()


class VdsSync:
    def __init__(self, config):
        self.printer = config.get_printer()
        self.reactor = self.printer.get_reactor()
        self.gcode = self.printer.lookup_object('gcode')
        if os.path.exists(STOCK_CONFIG + TABLE_FILE):     # Creator 5
            self.port = config.get('serial', STOCK_PORT)
        else:
            self.port = config.get('serial')
        poll = config.getfloat('poll_interval', 2., minval=0.5, maxval=60.)
        shared = config.getfloat('shared_poll_interval', 30., minval=10.,
                                 maxval=600.)
        # default; VDS_AUTO_SYNC changes it and is saved in save_variables
        self.auto_sync = config.getboolean('auto_sync', False)
        # Which spool sits in which chamber is only known to the user:
        # set with VDS_MAP, saved in save_variables. Unmapped = not synced.
        self.tool_map = {}
        self.synced = {'A': '', 'B': ''}     # material last set by a sync
        self.screen_checked = None           # (pid, md5)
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
        if busy or self.toolhead_busy:      # also when a busy period ends
            self.busy_until = time.monotonic() + BUSY_HOLD
        self.toolhead_busy = busy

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
        auto = sv.allVariables.get(AUTO_VARIABLE) if sv is not None else None
        if str(auto) in ('0', '1'):
            self.auto_sync = auto in (1, '1')
        self.link.start()
        self.reactor.register_timer(self._auto_timer, self.reactor.NOW)

    def _shutdown(self):
        # Printer fault or M112: stop the dryer if the link still works
        # (the cached status may be old, and stopping an idle dryer is harmless)
        if self.chambers is not None:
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
        return self._wait(completion, self.link.request(line, done), 3.)

    def _wait(self, completion, ticket, secs):
        # A request the worker has not started in time is cancelled, so it
        # never runs after an error was returned. One already started is
        # waited for: it ends within a few seconds.
        result = completion.wait(self.reactor.monotonic() + secs)
        if result is None and not ticket.cancel():
            result = completion.wait(self.reactor.monotonic() + STARTED_WAIT)
        return result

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
            return "%s: no status from the dryer, start not confirmed%s" % (
                line, self._why())
        self.chambers = status
        for i in ((0, 1) if chamber == 2 else (chamber,)):
            if (status[i]['state'], status[i]['mode']) != ('running', 'timed'):
                return ("%s: chamber %s did not start (reply %r, faults %s)"
                        % (line, 'AB'[i], reply,
                           [f for f in FIELDS[7:] if status[i][f]]))
        return None

    def _materials(self, eventtime):
        loaded = self._loaded(eventtime)
        if loaded is None:
            return None
        return [sorted(set(m for _, m in tools)) for tools in loaded]

    def _loaded(self, eventtime):
        # per chamber: sorted (tool, material) of its tools with filament
        zc = self.printer.lookup_object('zmod_color', None)
        if zc is None:
            return None
        slots = zc.get_status(eventtime).get('slots') or []
        if not slots:
            return None
        stock = read_stock_tools(zc)
        if stock == {}:
            return None
        types = loaded_materials(slots, stock)
        return [[(t, types[t]) for t in self._tools(name) if t in types]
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
        # Once per material change of a chamber's tools (a filament load,
        # a material edit, VDS_MAP), when the printer is idle. A choice made
        # on the stock screen afterwards is left alone.
        if self.chambers is None or (self.link.owner is not None
                                     and self._busy()):
            return                  # material changes are handled later
        # A load, an unload or a material change on any tool of a chamber
        # counts, even when the chamber's set of material names stays the
        # same (the screen restores a tool's last material on a load).
        loaded = self._loaded(eventtime)
        if loaded is None:
            return
        changed, before = [], list(self.seen)
        for idx in (0, 1):
            new = loaded[idx]
            if self.seen[idx] is None:
                self.seen[idx] = new          # baseline: nothing synced on boot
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
            if self.auto_sync and new:
                changed.append(idx)
        if changed:
            materials = [sorted(set(m for _, m in tools)) for tools in loaded]
            done, errors, retry = self._sync(changed, materials)
            for line in done + errors:
                self._notify("auto sync: " + line)
            if retry:                         # link or busy: try again later
                for idx in changed:
                    self.seen[idx] = before[idx]

    def _sync(self, idxs, materials):
        """Set each chamber's material on the stock screen. Returns
        (lines for changed chambers, errors, retry: the link or printer was busy)."""
        try:
            table = load_table(STOCK_CONFIG + TABLE_FILE)
        except OSError as e:
            return [], ["no stock screen material table (%s)" % (e,)], False
        # the stock screen may have started a chamber since the last poll
        status = parse_m14(self._send('M14'))
        if status is None:
            return [], ["no status from the dryer, nothing changed%s"
                        % (self._why(),)], True
        self.chambers = status
        plan, done, errors = {}, [], []
        for idx in idxs:
            name = 'AB'[idx]
            if not self._tools(name):
                errors.append("chamber %s: no tools mapped (VDS_MAP)" % (name,))
            elif not materials[idx]:
                done.append("chamber %s: no filament loaded on tools %s, "
                            "not changed" % (name, self._tools(name)))
            elif status[idx]['state'] != 'idle':
                errors.append("chamber %s: drying, not changed; run VDS_SYNC "
                              "CHAMBER=%s when it is done" % (name, name))
            else:
                material, unknown = choose_material(materials[idx], table)
                if material is None:
                    errors.append("chamber %s: %s not in the stock material "
                                  "table, not changed"
                                  % (name, ', '.join(unknown)))
                else:
                    plan[name] = material
                    done.append("chamber %s: %s -> %s (%d C, %d h)"
                                % (name, ', '.join(materials[idx]), material,
                                   table[material][0],
                                   table[material][1] // 60))
        if plan:
            error = self._run_frozen(lambda pid: self._apply(pid, plan))
            if error:
                # only a busy printer or link is worth another try
                return [], errors + ["chambers %s not changed: %s"
                                     % (', '.join(sorted(plan)), error)], \
                    error in TRANSIENT
            self.synced.update(plan)
        return done, errors, False

    def _run_frozen(self, fn):
        # Returns None, an error from fn or prepare, or one of TRANSIENT
        completion = self.reactor.completion()
        def done(result):
            self.reactor.register_async_callback(
                lambda e: completion.complete(result))
        ticket = self.link.request_frozen(fn, done, self._check_screen)
        reply = self._wait(completion, ticket, 5.)
        if reply is None:
            return LINK_NOT_READY
        return reply[1]

    def _check_screen(self, pid):
        # Worker thread, before freezing: only the analysed build is written
        if pid is None and firmware_pid() is not None:
            return "stock screen is running but not sharing %s" % (self.port,)
        if self.screen_checked is None or self.screen_checked[0] != pid:
            path = SCREEN_EXE if pid is None else '/proc/%d/exe' % (pid,)
            try:
                self.screen_checked = (pid, screen_md5(path))
            except OSError:
                self.screen_checked = (pid, 'unreadable')
        if self.screen_checked[1] not in SCREEN_BUILDS:
            return ("stock screen build %s is not supported, please report it"
                    % (self.screen_checked[1],))
        return None

    def _apply(self, pid, plan):
        # Worker thread, firmwareExe stopped (or not running)
        device = STOCK_CONFIG + DEVICE_FILE
        if not os.path.exists(device):
            return ("%s missing: pick a material once on the dryer screen"
                    % (device,))
        mem = None if pid is None else '/proc/%d/mem' % (pid,)
        if mem is not None:
            base = SCREEN_BUILDS[self.screen_checked[1]][1]
            write_screen_materials(mem, base, plan, check_only=True)
        write_device_config(device, plan)
        if mem is not None:
            write_screen_materials(mem, base, plan)
        return None

    def _why(self):
        return ' (%s, try again)' % (self.link.waiting,) if self.link.waiting else ''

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
            raise gcmd.error("vds_sync: dryer did not answer M11" + self._why())
        gcmd.respond_info("VDS: stopped")

    cmd_VDS_DEHUMIDIFY_help = "Dryer auto dehumidify: CHAMBER=A|B|BOTH ENABLE=0|1"
    def cmd_VDS_DEHUMIDIFY(self, gcmd):
        self._check_link(gcmd)
        line = cmd_dehumidify(self._chamber(gcmd),
                              gcmd.get_int('ENABLE', minval=0, maxval=1))
        if self._send(line) is None:
            raise gcmd.error("vds_sync: dryer did not answer M13" + self._why())
        gcmd.respond_info("VDS: %s" % (line,))

    cmd_VDS_SYNC_help = ("Set the dryer screen's chamber material from the "
                         "mapped tools (does not start drying): "
                         "[CHAMBER=A|B|BOTH]")
    def cmd_VDS_SYNC(self, gcmd):
        self._check_link(gcmd)
        materials = self._materials(self.reactor.monotonic())
        if materials is None:
            raise gcmd.error("vds_sync: no material data from zmod_color")
        if gcmd.get('CHAMBER', None):
            chamber = self._chamber(gcmd)
            idxs = (0, 1) if chamber == 2 else (chamber,)
        else:                               # every chamber with tools
            idxs = [i for i in (0, 1) if self._tools('AB'[i])] or (0, 1)
        done, errors, _ = self._sync(idxs, materials)
        if done:
            gcmd.respond_info("VDS: " + "\nVDS: ".join(done))
        if errors:
            raise gcmd.error("vds_sync: " + "; ".join(errors))

    cmd_VDS_MAP_help = "Spool location: TOOL=1.. CHAMBER=A|B|NONE (no args: dialog)"
    def cmd_VDS_MAP(self, gcmd):
        tool = gcmd.get_int('TOOL', None, minval=1, maxval=16)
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
        loaded = loaded_materials(slots, read_stock_tools(zc)) if zc else {}
        materials = {int(s['ID']): loaded.get(int(s['ID']), 'empty')
                     for s in slots}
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
        out.append("action:prompt_footer_button Auto sync %s|VDS_AUTO_SYNC "
                   "ENABLE=%d DIALOG=1|%s"
                   % (('on', 0, '2E7D32') if self.auto_sync
                      else ('off', 1, '616161')))
        out.append("action:prompt_footer_button Close|"
                   "RESPOND TYPE=command MSG=action:prompt_end")
        out.append("action:prompt_show")
        for line in out:
            gcmd.respond_raw("// " + line)

    cmd_VDS_AUTO_SYNC_help = ("Sync a chamber's material when its tools' "
                              "materials change: ENABLE=0|1")
    def cmd_VDS_AUTO_SYNC(self, gcmd):
        enable = gcmd.get_int('ENABLE', minval=0, maxval=1)
        self.auto_sync = bool(enable)
        if self.printer.lookup_object('save_variables', None) is not None:
            self.gcode.run_script_from_command(
                "SAVE_VARIABLE VARIABLE=%s VALUE=%d" % (AUTO_VARIABLE, enable))
        if gcmd.get_int('DIALOG', 0):
            return self._map_dialog(gcmd)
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
                'material_a': self.synced['A'], 'material_b': self.synced['B'],
                'chamber_a': chambers[0], 'chamber_b': chambers[1]}


def load_config(config):
    return VdsSync(config)
