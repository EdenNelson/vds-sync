# Fake FlashForge VDS on a pty, following notes/VDS-PROTOCOL.md v0.1
# (captured traffic + verified firmware behaviour). Test use only.
import os, re, select, threading, time, tty

DEFAULTS = [50, 30, 1, 1, 50, 480, 60, 480, 80, 480]


class FakeVds:
    def __init__(self):
        self.master, slave = os.openpty()
        self.port = os.ttyname(slave)
        self.slave = slave                    # keep open so the pty lives
        tty.setraw(slave)                     # as firmwareExe leaves ttyS3
        self.ch = [self._idle(), self._idle()]
        self.settings = list(DEFAULTS)
        self.received = []
        self.running = True
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def _idle(self):
        return {'state': 0, 'mode': 0, 'rh': 30, 'temp': 24, 'end': 0.,
                'dehum': 1, 'usage': 0, 'faults': [0, 0, 0, 0]}

    def close(self):
        self.running = False
        self.thread.join(1.)
        os.close(self.master)
        os.close(self.slave)

    def _run(self):
        while self.running:
            r, _, _ = select.select([self.master], [], [], 0.05)
            if not r:
                continue
            frame = os.read(self.master, 512)
            # the real dryer frames on line idle: collect until 5 ms quiet
            while select.select([self.master], [], [], 0.005)[0]:
                frame += os.read(self.master, 512)
            text = frame.decode('ascii', 'replace')
            self.received.append(text)
            reply = self._handle(text)
            if reply is not None:
                os.write(self.master, (reply + '\r\n').encode('ascii'))

    def _num(self, text, letter):
        m = re.search(letter + r'(-?\d+(?:\.\d+)?)', text)
        return None if m is None else int(abs(float(m.group(1))))

    def _targets(self, c):
        return {0: [0], 1: [1], 2: [0, 1]}.get(c)

    def _handle(self, text):
        i = text.find('M')
        if i < 0:
            return None
        n = self._num(text[i:], 'M') & 0xff
        body = text[i + 1:]
        if n == 10:
            c, l, s = (self._num(body, k) for k in 'CLS')
            if None in (c, l, s) or not 45 <= l <= 85 or not 60 <= s <= 2880:
                return None
            targets = self._targets(c & 0xff)
            if targets is None:
                return None
            time.sleep(0.22)                                  # EEPROM save
            for t in targets:
                ch = self.ch[t]
                if not any(ch['faults']):     # latched fault: "ok" but no start
                    ch.update(state=2, mode=2, temp=l, end=time.time() + s * 60)
            return 'M10 ok.'
        if n == 11:
            targets = self._targets(self._num(body, 'C'))
            if targets is None:
                return None
            for t in targets:
                self.ch[t].update(state=0, mode=0, end=0.)
            return 'M11 ok.'
        if n == 13:
            c, l = self._num(body, 'C'), self._num(body, 'L')
            targets = self._targets(c)
            if targets is None or l is None:
                return None
            time.sleep(0.22)
            for t in targets:
                self.ch[t]['dehum'] = 1 if l else 0
            return 'M13 ok.'
        if n == 14:
            parts = []
            for name, ch in zip('AB', self.ch):
                left = max(0, int(-(-(ch['end'] - time.time()) // 60))) if ch['state'] else 0
                vals = [ch['state'], ch['mode'], ch['rh'], ch['temp'], left,
                        ch['dehum'], ch['usage']] + ch['faults']
                parts.append('%s:%s ' % (name, ' '.join(map(str, vals))))
            return 'M14 ok. 0 ' + ''.join(parts)
        if n == 16:
            return 'M16 ok. V1.0.5_2026.10.22_Alpha'
        if n == 22:
            return 'M22 ok. ' + ' '.join(map(str, self.settings)) + ' '
        return None              # M15/M17/M18/M19/M20/M21 not modelled
