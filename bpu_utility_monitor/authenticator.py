"""Codes from an authenticator app (TOTP, RFC 6238), made here from a secret the user hands over."""
from __future__ import annotations
import base64
import binascii
import ctypes
import hmac
import io
import json
import os
import re
import struct
import time
from urllib.parse import parse_qs, unquote, urlsplit

from portal_sync import atomic_write

MAX_PICTURE = 12 * 1024 * 1024
MAX_PIXELS = 50_000_000


class BadSecret(ValueError):
    """The text says what is wrong, without repeating what was entered."""


def parse(text):
    """A secret as text, or the otpauth:// link that is inside a QR code."""
    text = (text or '').strip()
    digits, period, algorithm = 6, 30, 'SHA1'
    if text.lower().startswith('otpauth-migration:'):
        raise BadSecret('This QR code is an export of a whole authenticator app. Use the one BPU shows.')
    if text.lower().startswith('otpauth:'):
        link = urlsplit(text); query = parse_qs(link.query)
        if link.netloc.lower() != 'totp':
            raise BadSecret('This QR code is for another kind of code. Use the one BPU shows.')
        first = lambda key, other: query.get(key, [other])[0]
        text = unquote(first('secret', '')); algorithm = first('algorithm', 'SHA1').upper().replace('-', '')
        try: digits, period = int(first('digits', '6')), int(first('period', '30'))
        except ValueError: raise BadSecret('This QR code can’t be read. Ask BPU for a new one.') from None
    secret = re.sub(r'[\s-]', '', text).upper().rstrip('=')
    if re.fullmatch(r'\d{6,8}', secret):
        raise BadSecret('That is a code. The secret is a longer row of letters and digits.')
    if not re.fullmatch(r'[A-Z2-7]{16,256}', secret):
        raise BadSecret('That isn’t an authenticator secret. It has at least 16 characters: the letters A to Z and the digits 2 to 7.')
    if digits not in (6, 7, 8) or not 15 <= period <= 120 or algorithm not in ('SHA1', 'SHA256', 'SHA512'):
        raise BadSecret('This kind of authenticator code isn’t supported.')
    spec = {'secret': secret, 'digits': digits, 'period': period, 'algorithm': algorithm}
    try: make(spec, 0)
    except (binascii.Error, ValueError): raise BadSecret('The secret isn’t complete. Copy it again.') from None
    return spec


def make(spec, at):
    key = base64.b32decode(spec['secret'] + '=' * (-len(spec['secret']) % 8))
    mac = hmac.digest(key, struct.pack('>Q', int(at) // spec['period']), spec['algorithm'].lower())
    start = mac[-1] & 15
    number = struct.unpack('>I', mac[start:start + 4])[0] & 0x7fffffff
    return str(number % 10 ** spec['digits']).zfill(spec['digits'])


def _zbar(width, height, pixels):
    """The texts of all QR codes in a grey picture."""
    try: lib = ctypes.CDLL('libzbar.so.0')
    except OSError: raise BadSecret('Pictures can’t be read on this system. Paste the secret instead.') from None
    p, i, u = ctypes.c_void_p, ctypes.c_int, ctypes.c_uint
    for name, result, *args in (('image_scanner_create', p), ('image_scanner_destroy', None, p), ('image_scanner_set_config', i, p, i, i, i),
                                ('image_create', p), ('image_destroy', None, p), ('image_set_format', None, p, ctypes.c_ulong),
                                ('image_set_size', None, p, u, u), ('image_set_data', None, p, p, ctypes.c_ulong, p), ('scan_image', i, p, p),
                                ('image_first_symbol', p, p), ('symbol_next', p, p), ('symbol_get_data', p, p), ('symbol_get_data_length', u, p)):
        call = getattr(lib, 'zbar_' + name); call.restype, call.argtypes = result, args
    scanner, image, found = lib.zbar_image_scanner_create(), lib.zbar_image_create(), []
    try:
        lib.zbar_image_scanner_set_config(scanner, 0, 0, 0)     # every kind of barcode off
        lib.zbar_image_scanner_set_config(scanner, 64, 0, 1)    # QR codes on
        lib.zbar_image_set_format(image, int.from_bytes(b'Y800', 'little'))
        lib.zbar_image_set_size(image, width, height)
        lib.zbar_image_set_data(image, pixels, len(pixels), None)
        lib.zbar_scan_image(scanner, image)
        symbol = lib.zbar_image_first_symbol(image)
        while symbol:
            found.append(ctypes.string_at(lib.zbar_symbol_get_data(symbol), lib.zbar_symbol_get_data_length(symbol)).decode('utf-8', 'replace'))
            symbol = lib.zbar_symbol_next(symbol)
    finally:
        lib.zbar_image_destroy(image); lib.zbar_image_scanner_destroy(scanner)
    return found


def read_qr(data):
    """The otpauth:// link in a picture or screenshot. The picture itself is never stored."""
    from PIL import Image, ImageOps
    try:
        picture = Image.open(io.BytesIO(data), formats=('PNG', 'JPEG', 'WEBP'))
        if picture.width * picture.height > MAX_PIXELS: raise BadSecret('This picture is too large. Use a screenshot.')
        picture = ImageOps.exif_transpose(picture).convert('RGBA')
    except BadSecret: raise
    except Exception: raise BadSecret('This picture can’t be opened. Use a screenshot (PNG or JPEG).') from None
    white = Image.new('RGBA', picture.size, 'white'); white.alpha_composite(picture); grey = white.convert('L')
    others = False
    for size in (0, 2400, 1200, 700):       # as it is, then smaller, or larger for a small cut-out
        longest = max(grey.size)
        if size and abs(longest - size) < 50: continue
        view = grey if not size else grey.resize([max(1, round(n * size / longest)) for n in grey.size], Image.Resampling.LANCZOS)
        view = ImageOps.expand(view, 20, 255)
        for picture in (view, ImageOps.autocontrast(view), ImageOps.invert(view)):
            for text in _zbar(*picture.size, picture.tobytes()):
                if text.lower().startswith('otpauth'): return text
                others = True
    raise BadSecret('The QR code in this picture is for something else. Use the one BPU shows for the authenticator app.' if others else
                    'No QR code found in this picture. Take a screenshot with the whole QR code in it.')


class Authenticator:
    """The secret, in a file only the app's own user can read. Backups leave it out, like the saved sign-in."""
    def __init__(self, path): self.path = path
    def _read(self):
        try:
            value = json.loads(self.path.read_text())
            make(value, 0)
            return value
        except (OSError, ValueError, KeyError, TypeError): return None
    def _write(self, value):
        atomic_write(self.path, json.dumps(value).encode())
        os.chmod(self.path, 0o600)
    def save(self, spec): self._write({**spec, 'works': False})
    def confirm(self):
        value = self._read()
        if value and not value.get('works'): self._write({**value, 'works': True})
    def forget(self): self.path.unlink(missing_ok=True)
    @property
    def present(self): return self._read() is not None
    @property
    def works(self): return bool((self._read() or {}).get('works'))
    def show(self, at=None):
        """The code of this moment, how many seconds it lasts, and the one after it."""
        value = self._read(); at = time.time() if at is None else at
        if not value: return None
        return make(value, at), value['period'] - int(at) % value['period'], make(value, at + value['period'])
    def fresh(self, used, stop):
        """A code that isn't about to run out and wasn't used just now. Waits for the next one if needed."""
        while not stop.is_set():
            shown = self.show()
            if not shown: return None
            if shown[1] >= 5 and shown[0] != used: return shown[0]
            stop.wait(1)
        return None
