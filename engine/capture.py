"""Read a folder of device captures.

Two layouts are understood:

* the NCM layout - per device a running config ``<host>_<yyyymmdd>_<hhmmss>.cfg`` and a command file
  ``<host>_additional_commands_<yyyymmdd>_<hhmmss>.txt`` in which each command starts with a ``$ <command>`` line;
* a terminal log - ``HOST#show version`` style prompts, one or more devices per file.

Each device comes out as a :class:`Device` with its commands (raw output, as captured) and its config.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

CAPTURE_EXT = ('.txt', '.log', '.cfg', '.conf')
NCM_CMD = re.compile(r'^(?P<host>.+?)_additional_commands_(?P<date>\d{8})_(?P<time>\d{6})\.txt$', re.I)
NCM_CFG = re.compile(r'^(?P<host>.+?)_(?P<date>\d{8})_(?P<time>\d{6})\.(?:cfg|conf|txt)$', re.I)
DOLLAR = re.compile(r'^\$ (?P<cmd>\S.*?)\s*$')
PROMPT = re.compile(r'^(?P<host>[A-Za-z0-9][\w.\-/()]{0,62})(?:\([\w-]+\))?[#>]\s*(?P<cmd>(?:sh|show|dir|more)\b.*?)\s*$', re.I)

# command output that means "this platform has no such command"
INVALID = re.compile(r"^\s*(% ?Invalid input|% ?Incomplete command|% ?Ambiguous command|% ?Unknown command|"
                     r"Syntax error while parsing|\^\s*$|% Invalid command)", re.I | re.M)
SKIPPED = re.compile(r'^\[Skipped\b', re.I)
FAILED = re.compile(r'^\[COMMAND FAILED|Pattern not detected|Timed-out reading|ReadTimeout', re.I | re.M)
DISABLED = re.compile(r'^\s*%\s*(?:\S+\s+){0,3}(?:is )?not (?:enabled|active|running|configured)|^\s*% (?:CDP|LLDP|BGP|OSPF|EIGRP|PIM|IP routing) ', re.I | re.M)


@dataclass
class Command:
    text: str              # as typed ("show int trunk")
    output: str            # raw output, without the command line
    status: str = 'ok'     # ok | empty | invalid (not on this platform) | disabled (feature off) | failed (capture) | skipped

@dataclass
class Device:
    hostname: str
    files: list = field(default_factory=list)
    commands: list = field(default_factory=list)      # [Command]
    config: str = ''
    captured: str = ''                                 # yyyy-mm-dd hh:mm:ss of the capture, when the file name says
    platform: str = ''                                 # cisco_ios | cisco_xe | cisco_nxos | ...

    def output(self, *names: str) -> str:
        """the first non-empty, valid output among the canonical command names given"""
        for want in names:
            for c in self.commands:
                if c.status == 'ok' and canonical(c.text) == want:
                    return c.output
        return ''


def _status(out: str) -> str:
    s = out.strip()
    if not s:
        return 'empty'
    if SKIPPED.match(s):
        return 'skipped'
    head = '\n'.join(s.splitlines()[:4])
    if FAILED.search(head):
        return 'failed'
    if DISABLED.search(head) and len(s.splitlines()) <= 4:
        return 'disabled'
    if INVALID.search(head) and len(s.splitlines()) <= 6:
        return 'invalid'
    return 'ok'


def split_dollar(text: str) -> list[Command]:
    cmds, cur, buf = [], None, []
    for line in text.splitlines():
        m = DOLLAR.match(line)
        if m:
            if cur is not None:
                out = '\n'.join(buf).strip('\n')
                cmds.append(Command(cur, out, _status(out)))
            cur, buf = m.group('cmd'), []
        elif cur is not None:
            buf.append(line)
    if cur is not None:
        out = '\n'.join(buf).strip('\n')
        cmds.append(Command(cur, out, _status(out)))
    return cmds


def split_prompts(text: str) -> dict[str, list[Command]]:
    by_host: dict[str, list[Command]] = {}
    cur_host = cur_cmd = None
    buf: list[str] = []
    def flush():
        if cur_cmd is not None:
            out = '\n'.join(buf).strip('\n')
            by_host.setdefault(cur_host, []).append(Command(cur_cmd, out, _status(out)))
    for line in text.splitlines():
        m = PROMPT.match(line)
        if m:
            flush()
            cur_host, cur_cmd, buf = m.group('host'), m.group('cmd'), []
            continue
        if cur_cmd is not None and cur_host and re.match(re.escape(cur_host) + r'(?:\([\w-]+\))?[#>]\s*$', line):
            flush(); cur_cmd = None; buf = []          # a bare prompt ends the command
            continue
        if cur_cmd is not None:
            buf.append(line)
    flush()
    return by_host


def _read(path: str) -> str:
    with open(path, 'rb') as fh:
        raw = fh.read()
    for enc in ('utf-8-sig', 'cp1252', 'latin-1'):
        try:
            return raw.decode(enc).replace('\r\n', '\n').replace('\r', '\n')
        except UnicodeDecodeError:
            continue
    return raw.decode('latin-1')


def _stamp(date: str, time: str) -> str:
    return '%s-%s-%s %s:%s:%s' % (date[:4], date[4:6], date[6:], time[:2], time[2:4], time[4:])


def config_hostname(cfg: str) -> str:
    m = re.search(r'^hostname\s+(\S+)', cfg, re.M)
    return m.group(1) if m else ''


def read_folder(folder: str) -> tuple[list[Device], list[str]]:
    """every device in a folder (sub-folders included). Returns (devices, notes)."""
    devices: dict[str, Device] = {}
    notes: list[str] = []
    paths = []
    for root, dirs, files in os.walk(folder):
        dirs[:] = [d for d in dirs if not d.startswith('.') and d != '__MACOSX']
        for f in files:
            if f.startswith('.') or not f.lower().endswith(CAPTURE_EXT):
                continue
            paths.append(os.path.join(root, f))
    paths.sort()

    def dev(host: str) -> Device:
        key = host.lower()
        if key not in devices:
            devices[key] = Device(hostname=host)
        return devices[key]

    for p in paths:
        name = os.path.basename(p)
        text = _read(p)
        m = NCM_CMD.match(name)
        if m:
            d = dev(m.group('host'))
            d.files.append(p)
            d.commands += split_dollar(text)
            d.captured = max(d.captured, _stamp(m.group('date'), m.group('time')))
            continue
        if DOLLAR.search(text[:5000]) is None and re.search(r'^(Building configuration|Current configuration|version \d|hostname \S)', text[:3000], re.M):
            host = config_hostname(text)
            m = NCM_CFG.match(name)
            if not host and m:
                host = m.group('host')
            if not host:
                notes.append('%s: a config without a hostname - skipped' % name)
                continue
            d = dev(m.group('host') if m and m.group('host').lower() in devices else host)
            d.files.append(p)
            d.config = text
            if m:
                d.captured = max(d.captured, _stamp(m.group('date'), m.group('time')))
            continue
        if DOLLAR.search(text):
            m = NCM_CFG.match(name)
            host = m.group('host') if m else os.path.splitext(name)[0]
            d = dev(host); d.files.append(p); d.commands += split_dollar(text)
            continue
        found = split_prompts(text)
        if found:
            for host, cmds in found.items():
                d = dev(host); d.files.append(p); d.commands += cmds
            continue
        notes.append('%s: no commands or config recognised - skipped' % name)

    # an NCM .cfg named <host>_<date>_<time> pairs with the command file of the same host
    for d in devices.values():
        if not d.config:
            continue
        h = config_hostname(d.config)
        if h and h.lower() != d.hostname.lower():
            notes.append('%s: the config says hostname %s' % (d.hostname, h))
    out = sorted(devices.values(), key=lambda d: d.hostname.lower())
    for d in out:
        d.platform = detect_platform(d)
    return out, notes


# ---------------------------------------------------------------------------------------------------------------
# command names: the abbreviations engineers type -> one canonical name
# ---------------------------------------------------------------------------------------------------------------
_WORDS = [
    ('sh', 'show'), ('ver', 'version'), ('vers', 'version'), ('versi', 'version'), ('versio', 'version'),
    ('conf', 'config'), ('gen', 'general'), ('redun', 'redundancy'), ('redund', 'redundancy'), ('int', 'interfaces'), ('inter', 'interfaces'), ('interface', 'interfaces'),
    ('nei', 'neighbors'), ('neigh', 'neighbors'), ('neighbor', 'neighbors'), ('summ', 'summary'), ('sum', 'summary'),
    ('brief', 'brief'), ('mac-address', 'mac address-table'), ('address', 'address-table'), ('inv', 'inventory'),
    ('env', 'environment'), ('stat', 'status'), ('det', 'detail'), ('run', 'running-config'),
    ('etherchannel', 'etherchannel'), ('port-channel', 'port-channel'), ('spanning', 'spanning-tree'),
]
_MAP = dict(_WORDS)


def canonical(cmd: str) -> str:
    cmd = cmd.split('|')[0]                       # 'sh ap config general | i MAC|IP' reads as 'show ap config general'
    words = cmd.strip().lower().split()
    out = []
    for i, w in enumerate(words):
        if w == 'mac-address' and i == 1:
            out += ['mac', 'address-table']; continue
        if w == 'address' and out[-1:] == ['mac']:
            out.append('address-table'); continue
        if w == 'int' and out[-1:] == ['ip']:
            out.append('interface'); continue
        if w in ('inter', 'int', 'interface') and out[-1:] == ['show']:
            out.append('interfaces'); continue
        out.append(_MAP.get(w, w) if i > 0 or w == 'sh' else w)
    s = ' '.join(out)
    s = s.replace('show ip interfaces', 'show ip interface').replace('show cdp neighbor ', 'show cdp neighbors ')
    s = re.sub(r'^show cdp neighbor$', 'show cdp neighbors', s)
    s = s.replace('show ip bgp neighbors', 'show ip bgp neighbors').replace('show ip bgp neighbor ', 'show ip bgp neighbors ')
    s = re.sub(r'^show ip bgp neighbor$', 'show ip bgp neighbors', s)
    return s


def detect_platform(d: Device) -> str:
    v = d.output('show version')
    if re.search(r'NX-OS|Nexus', v):
        return 'cisco_nxos'
    if re.search(r'IOS[ -]XE', v):
        return 'cisco_xe'
    if re.search(r'Cisco Adaptive Security Appliance', v):
        return 'cisco_asa'
    if re.search(r'Cisco Controller|AireOS', v):
        return 'cisco_wlc'
    if re.search(r'Cisco IOS Software', v):
        return 'cisco_ios'
    cfg = d.config
    if re.search(r'^feature ', cfg, re.M):
        return 'cisco_nxos'
    return 'cisco_ios'
