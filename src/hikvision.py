"""Read the scan events a Hikvision terminal pushes through its "HTTP Listening" setting.

The body is JSON, XML, or multipart with the JSON/XML in a part (usually 'event_log') next
to an optional picture. Everything here is input from the network: parsing never raises,
it returns None for whatever is not a usable scan.
"""
import json
import re
from collections import namedtuple
from datetime import datetime
from xml.etree import ElementTree

from src.apptime import to_local

ACCESS_EVENT = 5  # majorEventType of an authentication at the terminal

# subEventType values meaning the person was accepted, alone or combined with a second
# method. Failures (76 face, 39 fingerprint, ...) sit between them, so only listed codes count.
ACCEPTED_CODES = frozenset({
    1,    # card
    2,    # card + password
    16,   # multiple methods
    38,   # fingerprint
    40,   # card + fingerprint
    54,   # face + fingerprint
    57,   # face + password
    60,   # face + card
    75,   # face
    77,   # employee number + face
    101,  # employee number + password
    153,  # combined
})

_EMPLOYEE_NO = re.compile(r'^[A-Za-z0-9_-]{1,64}$')

Scan = namedtuple('Scan', 'employee_no scanned_at sub_code serial_no accepted')


def _int(value):
    try:
        number = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return number if abs(number) < 2 ** 31 else None  # what an INT column holds


def _from_xml(text):
    # Entity definitions are the only way a small XML body can blow up in memory.
    if '<!' in text:
        return None
    try:
        root = ElementTree.fromstring(text)
    except (ElementTree.ParseError, ValueError):
        return None

    def as_dict(node):
        return {child.tag.rsplit('}', 1)[-1]: (as_dict(child) if len(child) else (child.text or '').strip())
                for child in node}
    try:
        return as_dict(root)
    except RecursionError:
        return None


def _decode(raw):
    if isinstance(raw, bytes):
        raw = raw.decode('utf-8', 'replace')
    raw = raw.strip().lstrip('\ufeff')
    if raw.startswith('{'):
        try:
            return json.loads(raw)
        except (ValueError, RecursionError):
            return None
    if raw.startswith('<'):
        return _from_xml(raw)
    return None


def read_event(request):
    """The event in this request as a dict, or None (heartbeats, pictures, junk)."""
    if request.mimetype == 'multipart/form-data':
        parts = list(request.form.values())
        parts += [f.read() for f in request.files.values() if not (f.mimetype or '').startswith('image/')]
    else:
        parts = [request.get_data()]
    for raw in parts:
        event = _decode(raw)
        if isinstance(event, dict):
            return event
    return None


def read_scan(event):
    """The scan in an event, or None when it is not a person being checked at the terminal."""
    if isinstance(event.get('EventNotificationAlert'), dict):
        event = event['EventNotificationAlert']
    detail = event.get('AccessControllerEvent')
    if not isinstance(detail, dict) or _int(detail.get('majorEventType')) != ACCESS_EVENT:
        return None
    employee_no = str(detail.get('employeeNoString') or detail.get('employeeNo') or '').strip()
    if not _EMPLOYEE_NO.match(employee_no):
        return None  # a face the terminal does not know, or a door event
    try:
        scanned_at = to_local(datetime.fromisoformat(str(event.get('dateTime') or detail.get('dateTime')).strip()))
    except (ValueError, OverflowError):
        return None
    sub_code = _int(detail.get('subEventType'))
    return Scan(employee_no, scanned_at.replace(microsecond=0), sub_code,
                _int(detail.get('serialNo')), sub_code in ACCEPTED_CODES)
