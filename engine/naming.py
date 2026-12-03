"""Hostname conventions (Settings): which names are IT or OT, and the role codes in a hostname.

Defaults follow the standard: <site code><P|O><nn><role code><nnn>, e.g. ABCDEP01SWC001
  P0.. = IT, O0.. = OT
  SWC core, SWD distribution, SWA access, SWS server switch, RTR router, FWL firewall, WLC wireless controller
"""
from __future__ import annotations

import re

IT_PATTERN = r'^[A-Z]{5}P\d\d'
OT_PATTERN = r'^[A-Z]{5}O\d\d'
ROLE_CODES = 'SWC=core, SWD=distribution, SWA=access, SWS=server, RTR=router, FWL=firewall, WLC=wlc'
# role words people write -> the role used inside the app
ROLE_WORDS = {'core': 'core', 'distribution': 'distro', 'distro': 'distro', 'dist': 'distro', 'access': 'access',
              'server': 'server', 'router': 'router', 'rtr': 'router', 'firewall': 'firewall', 'fw': 'firewall', 'fwl': 'firewall',
              'wlc': 'wlc', 'wireless': 'wlc', 'controller': 'wlc'}
ROLE_LABEL = {'core': 'core', 'distro': 'distribution', 'access': 'access', 'server': 'server', 'router': 'router',
              'firewall': 'firewall', 'wlc': 'wlc'}


def parse_codes(text: str) -> list[tuple[str, str]]:
    """'SWC=core, SWD=distribution' -> [('SWC', 'core'), ('SWD', 'distro')]; raises ValueError on a bad entry"""
    out = []
    for part in re.split(r'[,;\n]+', text or ''):
        part = part.strip()
        if not part:
            continue
        m = re.match(r'^([A-Za-z0-9_-]{2,10})\s*[=:]\s*([A-Za-z ]+)$', part)
        if not m or m.group(2).strip().lower() not in ROLE_WORDS:
            raise ValueError("'%s' - write CODE=role, where role is one of: core, distribution, access, server, router, firewall, wlc" % part)
        out.append((m.group(1).upper(), ROLE_WORDS[m.group(2).strip().lower()]))
    return out


def codes_text(codes) -> str:
    return ', '.join('%s=%s' % (c, ROLE_LABEL.get(r, r)) for c, r in codes)


class Naming:
    def __init__(self, settings: dict | None = None):
        s = settings or {}
        self.it_re = self._re(s.get('it_host_pattern') or IT_PATTERN)
        self.ot_re = self._re(s.get('ot_host_pattern') if s.get('ot_host_pattern') is not None else OT_PATTERN)
        try:
            self.codes = parse_codes(s.get('role_codes') if s.get('role_codes') is not None else ROLE_CODES)
        except ValueError:
            self.codes = parse_codes(ROLE_CODES)
        self._code_re = [(re.compile(r'%s\d' % re.escape(c), re.I), r) for c, r in self.codes]

    @staticmethod
    def _re(p):
        try:
            return re.compile(p) if p else None
        except re.error:
            return None

    def domain(self, host: str) -> str:
        """'IT', 'OT', or '' when the name follows neither convention (legacy names)"""
        h = host or ''
        if self.it_re and self.it_re.match(h):
            return 'IT'
        if self.ot_re and self.ot_re.match(h):
            return 'OT'
        return ''

    def role(self, host: str) -> str:
        """the role a hostname's code says ('' if it has none)"""
        for rx, role in self._code_re:
            if rx.search(host or ''):
                return role
        return ''
