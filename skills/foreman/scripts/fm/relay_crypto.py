"""The relay's message protection, built only from published standards:

- HPKE (RFC 9180), base mode, DHKEM(X25519, HKDF-SHA256) with HKDF-SHA256 and ChaCha20-Poly1305
  (AES-128-GCM is accepted too: RFC 9458's worked example uses it, so the OHTTP layer is checked
  against that vector).
- Oblivious HTTP (RFC 9458): key configuration, request and response encapsulation.
- Binary HTTP (RFC 9292), known-length form, as the encapsulated message.
- HTTP Message Signatures (RFC 9421) with Ed25519 over "@method", "@path" and "content-digest",
  with the "created", "nonce", "keyid" and "alg" parameters; Content-Digest (RFC 9530, sha-256).

HKDF and SHA-256 come from the standard library. X25519, Ed25519 and the AEADs come from the
`cryptography` package (3.4+ has all of them); this module implements HPKE on those primitives
rather than using `cryptography.hazmat.primitives.hpke`, which only newer releases ship (the relay
host runs 46.x, which lacks it), so both ends run one implementation.
"""
import base64
import hashlib
import hmac
import os
import re
import struct

try:
    from cryptography.exceptions import InvalidSignature, InvalidTag
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
    from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
    MISSING = None
except ImportError as e:                      # reported when the relay is used, not on import
    MISSING = e

MIN_CRYPTOGRAPHY = "3.4"
INSTALL_HINT = (f"the relay needs the Python package 'cryptography' (>= {MIN_CRYPTOGRAPHY}); install it with "
                "`python3 -m pip install --user cryptography`")


class CryptoError(ValueError):
    """A message that cannot be opened or verified."""


def require():
    if MISSING is not None:
        raise RuntimeError(INSTALL_HINT)


# ---------------------------------------------------------------- encodings

def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def unb64url(text):
    if not isinstance(text, str) or not re.fullmatch(r"[A-Za-z0-9_-]*", text.strip()):
        raise CryptoError("invalid base64url text")
    text = text.strip()
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def varint(value):
    """QUIC variable-length integer (RFC 9000 section 16), the shortest form."""
    if value < 0x40:
        return struct.pack(">B", value)
    if value < 0x4000:
        return struct.pack(">H", value | 0x4000)
    if value < 0x40000000:
        return struct.pack(">I", value | 0x80000000)
    if value < 0x4000000000000000:
        return struct.pack(">Q", value | 0xC000000000000000)
    raise ValueError("integer too large for a varint")


class Reader:
    def __init__(self, data):
        self.data, self.at = memoryview(data), 0

    def done(self):
        return self.at >= len(self.data)

    def take(self, n):
        if n < 0 or self.at + n > len(self.data):
            raise CryptoError("truncated message")
        out = bytes(self.data[self.at:self.at + n])
        self.at += n
        return out

    def varint(self):
        first = self.take(1)[0]
        size = 1 << (first >> 6)
        value = first & 0x3F
        for byte in self.take(size - 1):
            value = (value << 8) | byte
        return value

    def chunk(self):
        return self.take(self.varint())


# ---------------------------------------------------------------- HKDF (RFC 5869) and HPKE (RFC 9180)

KEM_X25519 = 0x0020
KDF_HKDF_SHA256 = 0x0001
AEAD_AES128GCM, AEAD_CHACHA20POLY1305 = 0x0001, 0x0003
# aead_id -> (Nk, Nn); the class is looked up at use so a missing package fails with the hint.
AEADS = {AEAD_AES128GCM: (16, 12), AEAD_CHACHA20POLY1305: (32, 12)}
PREFERRED_SUITE = (KDF_HKDF_SHA256, AEAD_CHACHA20POLY1305)
NH = 32                                       # HKDF-SHA256 output size
NPK = 32                                      # X25519 public key / enc size


def extract(salt, ikm):
    return hmac.new(salt or b"\0" * NH, ikm, hashlib.sha256).digest()


def expand(prk, info, length):
    out, block, counter = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        out += block
        counter += 1
    return out[:length]


def _labeled_extract(suite_id, salt, label, ikm):
    return extract(salt, b"HPKE-v1" + suite_id + label + ikm)


def _labeled_expand(suite_id, prk, label, info, length):
    return expand(prk, struct.pack(">H", length) + b"HPKE-v1" + suite_id + label + info, length)


def _aead(aead_id, key):
    require()
    return (AESGCM if aead_id == AEAD_AES128GCM else ChaCha20Poly1305)(key)


def _x25519_public(raw):
    try:
        return X25519PublicKey.from_public_bytes(raw)
    except ValueError:
        raise CryptoError("invalid X25519 public key") from None


def _raw_public(key):
    return key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def _dhkem_shared_secret(dh, enc, pk_rm):
    suite = b"KEM" + struct.pack(">H", KEM_X25519)
    prk = _labeled_extract(suite, b"", b"eae_prk", dh)
    return _labeled_expand(suite, prk, b"shared_secret", enc + pk_rm, NH)


class Context:
    """An HPKE base-mode context (RFC 9180 section 5.2): Seal/Open with a counting nonce, Export."""

    def __init__(self, shared_secret, info, kdf_id, aead_id):
        if kdf_id != KDF_HKDF_SHA256 or aead_id not in AEADS:
            raise CryptoError("unsupported HPKE suite")
        self.aead_id = aead_id
        self.nk, self.nn = AEADS[aead_id]
        self.suite = b"HPKE" + struct.pack(">HHH", KEM_X25519, kdf_id, aead_id)
        psk_id_hash = _labeled_extract(self.suite, b"", b"psk_id_hash", b"")
        info_hash = _labeled_extract(self.suite, b"", b"info_hash", info)
        context = b"\x00" + psk_id_hash + info_hash
        secret = _labeled_extract(self.suite, shared_secret, b"secret", b"")
        self.key = _labeled_expand(self.suite, secret, b"key", context, self.nk)
        self.base_nonce = _labeled_expand(self.suite, secret, b"base_nonce", context, self.nn)
        self.exporter_secret = _labeled_expand(self.suite, secret, b"exp", context, NH)
        self.seq = 0

    def _nonce(self):
        nonce = bytes(a ^ b for a, b in zip(self.base_nonce, self.seq.to_bytes(self.nn, "big")))
        self.seq += 1
        return nonce

    def seal(self, aad, plaintext):
        return _aead(self.aead_id, self.key).encrypt(self._nonce(), plaintext, aad)

    def open(self, aad, ciphertext):
        try:
            return _aead(self.aead_id, self.key).decrypt(self._nonce(), ciphertext, aad)
        except InvalidTag:
            raise CryptoError("message authentication failed") from None

    def export(self, exporter_context, length):
        return _labeled_expand(self.suite, self.exporter_secret, b"sec", exporter_context, length)


def setup_base_s(pk_rm, info, kdf_id, aead_id, ephemeral=None):
    """Sender setup: (enc, context). `ephemeral` (raw X25519 secret) only reproduces the RFC test
    vectors; otherwise a fresh key is generated."""
    require()
    sk_e = X25519PrivateKey.from_private_bytes(ephemeral) if ephemeral else X25519PrivateKey.generate()
    enc = _raw_public(sk_e)
    dh = sk_e.exchange(_x25519_public(pk_rm))
    return enc, Context(_dhkem_shared_secret(dh, enc, pk_rm), info, kdf_id, aead_id)


def setup_base_r(enc, sk_r, info, kdf_id, aead_id):
    """Receiver setup from the encapsulated key and the receiver's X25519 private key object."""
    if len(enc) != NPK:
        raise CryptoError("invalid encapsulated key")
    try:
        dh = sk_r.exchange(_x25519_public(enc))
    except ValueError:                        # an all-zero shared secret (small-order point)
        raise CryptoError("invalid encapsulated key") from None
    return Context(_dhkem_shared_secret(dh, enc, _raw_public(sk_r)), info, kdf_id, aead_id)


# ---------------------------------------------------------------- Oblivious HTTP (RFC 9458)

REQUEST_LABEL = b"message/bhttp request"
RESPONSE_LABEL = b"message/bhttp response"
REQUEST_TYPE, RESPONSE_TYPE = "message/ohttp-req", "message/ohttp-res"


class ServerKey:
    """The gateway's key: one key ID, its X25519 key pair and the suites it accepts."""
    SUITES = ((KDF_HKDF_SHA256, AEAD_AES128GCM), (KDF_HKDF_SHA256, AEAD_CHACHA20POLY1305))

    def __init__(self, key_id, private_raw):
        require()
        self.key_id = key_id
        self.private = X25519PrivateKey.from_private_bytes(private_raw)
        self.public = _raw_public(self.private)

    @staticmethod
    def generate():
        """(key_id, raw private key) for a new key."""
        require()
        return os.urandom(1)[0], X25519PrivateKey.generate().private_bytes(Encoding.Raw, PrivateFormat.Raw,
                                                                            NoEncryption())

    def config(self):
        """The key configuration (RFC 9458 section 3.1)."""
        suites = b"".join(struct.pack(">HH", k, a) for k, a in self.SUITES)
        return struct.pack(">BH", self.key_id, KEM_X25519) + self.public + struct.pack(">H", len(suites)) + suites

    def decapsulate(self, message):
        """-> (request bytes, response context). Raises CryptoError for anything that does not open."""
        reader = Reader(message)
        key_id, kem_id, kdf_id, aead_id = struct.unpack(">BHHH", reader.take(7))
        if key_id != self.key_id or kem_id != KEM_X25519 or (kdf_id, aead_id) not in self.SUITES:
            raise CryptoError("unknown key or suite")
        enc = reader.take(NPK)
        header = struct.pack(">BHHH", key_id, kem_id, kdf_id, aead_id)
        context = setup_base_r(enc, self.private, REQUEST_LABEL + b"\x00" + header, kdf_id, aead_id)
        request = context.open(b"", bytes(reader.data[reader.at:]))
        return request, (context, enc)


def keys_media(configs):
    """application/ohttp-keys: each key configuration prefixed with its 2-byte length."""
    return b"".join(struct.pack(">H", len(c)) + c for c in configs)


def parse_keys(data):
    """application/ohttp-keys -> [(key_id, public key, [(kdf, aead)])] with the X25519 configs."""
    reader, out = Reader(data), []
    while not reader.done():
        (size,) = struct.unpack(">H", reader.take(2))
        cfg = Reader(reader.take(size))
        key_id, kem_id = struct.unpack(">BH", cfg.take(3))
        if kem_id != KEM_X25519:
            continue                          # a KEM this client does not implement
        public = cfg.take(NPK)
        (length,) = struct.unpack(">H", cfg.take(2))
        if length % 4 or not cfg.done() and length != len(cfg.data) - cfg.at:
            raise CryptoError("invalid key configuration")
        suites = [struct.unpack(">HH", cfg.take(4)) for _ in range(length // 4)]
        out.append((key_id, public, suites))
    if not out:
        raise CryptoError("no usable key configuration")
    return out


def encapsulate_request(key_config, request, ephemeral=None, suite=None):
    """-> (encapsulated request, opener for the response). `key_config` is (key_id, public, suites)."""
    key_id, public, suites = key_config
    kdf_id, aead_id = suite or (PREFERRED_SUITE if PREFERRED_SUITE in suites else
                                next((s for s in suites if s[0] == KDF_HKDF_SHA256 and s[1] in AEADS), (0, 0)))
    if (kdf_id, aead_id) not in suites or aead_id not in AEADS:
        raise CryptoError("the server offers no supported HPKE suite")
    header = struct.pack(">BHHH", key_id, KEM_X25519, kdf_id, aead_id)
    enc, context = setup_base_s(public, REQUEST_LABEL + b"\x00" + header, kdf_id, aead_id, ephemeral)
    return header + enc + context.seal(b"", request), (context, enc)


def _response_keys(state, response_nonce):
    context, enc = state
    secret = context.export(RESPONSE_LABEL, max(context.nn, context.nk))
    prk = extract(enc + response_nonce, secret)
    return expand(prk, b"key", context.nk), expand(prk, b"nonce", context.nn)


def encapsulate_response(state, response, response_nonce=None):
    context = state[0]
    response_nonce = response_nonce or os.urandom(max(context.nn, context.nk))
    key, nonce = _response_keys(state, response_nonce)
    return response_nonce + _aead(context.aead_id, key).encrypt(nonce, response, b"")


def decapsulate_response(state, message):
    context = state[0]
    size = max(context.nn, context.nk)
    if len(message) < size:
        raise CryptoError("truncated response")
    key, nonce = _response_keys(state, message[:size])
    try:
        return _aead(context.aead_id, key).decrypt(nonce, message[size:], b"")
    except InvalidTag:
        raise CryptoError("response authentication failed") from None


# ---------------------------------------------------------------- Binary HTTP (RFC 9292), known length

def _fields(pairs):
    body = b"".join(varint(len(n)) + n + varint(len(v)) + v
                    for n, v in ((k.lower().encode("ascii"), v.encode("utf-8")) for k, v in pairs))
    return varint(len(body)) + body


def _read_fields(reader):
    if reader.done():
        return []                             # truncated: an empty section (section 3.8)
    section, out = Reader(reader.chunk()), []
    while not section.done():
        name = section.chunk().decode("ascii", "strict").lower()
        out.append((name, section.chunk().decode("utf-8", "strict")))
    return out


def _read_rest(reader):
    content = b"" if reader.done() else reader.chunk()
    _read_fields(reader)                      # trailers: read for framing, not used
    if any(reader.take(len(reader.data) - reader.at)):
        raise CryptoError("non-zero padding")
    return content


def encode_request(method, scheme, authority, path, fields, content):
    control = b"".join(varint(len(x)) + x for x in (s.encode("ascii") for s in (method, scheme, authority, path)))
    return varint(0) + control + _fields(fields) + varint(len(content)) + content + varint(0)


def decode_request(data):
    """-> (method, scheme, authority, path, [(name, value)], content)."""
    try:
        reader = Reader(data)
        if reader.varint() != 0:
            raise CryptoError("not a known-length binary HTTP request")
        method, scheme, authority, path = (reader.chunk().decode("ascii") for _ in range(4))
        fields = _read_fields(reader)
        return method, scheme, authority, path, fields, _read_rest(reader)
    except UnicodeError:
        raise CryptoError("invalid binary HTTP request") from None


def encode_response(status, fields, content):
    return varint(1) + varint(status) + _fields(fields) + varint(len(content)) + content + varint(0)


def decode_response(data):
    """-> (final status, [(name, value)], content); informational responses are skipped."""
    try:
        reader = Reader(data)
        if reader.varint() != 1:
            raise CryptoError("not a known-length binary HTTP response")
        status = reader.varint()
        while 100 <= status < 200:
            _read_fields(reader)
            status = reader.varint()
        if not 200 <= status < 600:
            raise CryptoError("invalid status code")
        fields = _read_fields(reader)
        return status, fields, _read_rest(reader)
    except UnicodeError:
        raise CryptoError("invalid binary HTTP response") from None


# ---------------------------------------------------------------- signatures (RFC 9421, RFC 9530)

COVERED = ("@method", "@path", "content-digest")
SIG_LABEL = "sig1"
_TOKEN = re.compile(r'[A-Za-z*][A-Za-z0-9:/!#$%&\'*+\-.^_`|~]*')


def content_digest(content):
    return "sha-256=:" + base64.b64encode(hashlib.sha256(content).digest()).decode("ascii") + ":"


def _sf_string(value):
    if not isinstance(value, str) or any(not 0x20 <= ord(c) <= 0x7E for c in value):
        raise ValueError("a signature parameter must be printable ASCII")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def signature_params(covered, params):
    """The serialized inner list with parameters (RFC 8941), the "@signature-params" value."""
    out = "(" + " ".join(_sf_string(c) for c in covered) + ")"
    for key, value in params:
        out += f";{key}=" + (str(value) if isinstance(value, int) else _sf_string(value))
    return out


def signature_base(covered, method, path, digest, params_text):
    values = {"@method": method, "@path": path, "content-digest": digest}
    lines = [f'"{c}": {values[c]}' for c in covered]
    return ("\n".join(lines) + f'\n"@signature-params": {params_text}').encode("ascii")


def private_key(raw):
    require()
    return Ed25519PrivateKey.from_private_bytes(raw)


def new_private_key():
    require()
    return Ed25519PrivateKey.generate().private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())


def public_raw(private_raw):
    return private_key(private_raw).public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)


def key_id(public):
    """A client's key ID: the first 16 bytes of SHA-256 over its raw Ed25519 public key, hex."""
    return hashlib.sha256(public).hexdigest()[:32]


def sign(private_raw, method, path, content, created, nonce):
    """-> header fields [(name, value)] that sign the request (Content-Digest, Signature-Input, Signature)."""
    digest = content_digest(content)
    params = signature_params(COVERED, (("created", int(created)), ("nonce", nonce),
                                        ("keyid", key_id(public_raw(private_raw))), ("alg", "ed25519")))
    signature = private_key(private_raw).sign(signature_base(COVERED, method, path, digest, params))
    return [("content-digest", digest), ("signature-input", f"{SIG_LABEL}={params}"),
            ("signature", f"{SIG_LABEL}=:{base64.b64encode(signature).decode('ascii')}:")]


def _parse_sf_value(text, at):
    if text.startswith('"', at):
        out, at = [], at + 1
        while at < len(text):
            c = text[at]
            if c == "\\":
                if at + 1 >= len(text) or text[at + 1] not in '"\\':
                    raise CryptoError("invalid string escape")
                out.append(text[at + 1])
                at += 2
            elif c == '"':
                return "".join(out), at + 1
            elif not 0x20 <= ord(c) <= 0x7E:
                raise CryptoError("invalid string character")
            else:
                out.append(c)
                at += 1
        raise CryptoError("unterminated string")
    m = re.compile(r"-?\d{1,15}").match(text, at)
    if m:
        return int(m.group()), m.end()
    m = _TOKEN.match(text, at)
    if m:
        return m.group(), m.end()
    raise CryptoError("invalid parameter value")


def parse_signature_input(value):
    """`label=("c1" "c2");k=v;...` (one member) -> (label, [components], [(key, value)])."""
    value = value.strip()
    m = re.match(r"([a-z*][a-z0-9_\-.*]*)=\(", value)
    if not m:
        raise CryptoError("invalid Signature-Input")
    label, at, covered = m.group(1), m.end(), []
    while True:
        while value.startswith(" ", at):
            at += 1
        if value.startswith(")", at):
            at += 1
            break
        if not value.startswith('"', at):
            raise CryptoError("covered components are strings")
        item, at = _parse_sf_value(value, at)
        covered.append(item)
    params = []
    while at < len(value):
        m = re.compile(r";\s*([a-z*][a-z0-9_\-.*]*)").match(value, at)
        if not m:
            raise CryptoError("invalid Signature-Input parameters")
        at = m.end()
        if value.startswith("=", at):
            item, at = _parse_sf_value(value, at + 1)
        else:
            item = True
        params.append((m.group(1), item))
    return label, covered, params


def verify(fields, method, path, content):
    """Check the request's signature fields. -> {"keyid", "created", "nonce", "verify": callable(public raw)}.
    The caller looks the key up by keyid, checks created/nonce against its replay window, then calls
    verify(public) which raises CryptoError on a bad signature."""
    def one(name):
        values = [v for n, v in fields if n == name]
        if len(values) != 1:
            raise CryptoError(f"exactly one {name} field is required")
        return values[0].strip()
    digest = one("content-digest")
    if digest != content_digest(content):
        raise CryptoError("Content-Digest does not match the content")
    label, covered, params = parse_signature_input(one("signature-input"))
    if sorted(covered) != sorted(COVERED) or len(set(covered)) != len(covered):
        raise CryptoError("the signature must cover exactly " + ", ".join(COVERED))
    named = dict(params)
    if len(named) != len(params) or not isinstance(named.get("created"), int) or \
            not isinstance(named.get("nonce"), str) or not isinstance(named.get("keyid"), str) or \
            named.get("alg", "ed25519") != "ed25519" or set(named) - {"created", "nonce", "keyid", "alg"}:
        raise CryptoError("the signature needs created, nonce and keyid (alg ed25519)")
    m = re.fullmatch(rf"{re.escape(label)}=:([A-Za-z0-9+/]+=*):", one("signature"))
    if not m:
        raise CryptoError("invalid Signature field")
    try:
        signature = base64.b64decode(m.group(1), validate=True)
    except ValueError:
        raise CryptoError("invalid Signature field") from None
    base = signature_base(covered, method, path, digest, signature_params(covered, params))

    def check(public):
        require()
        try:
            Ed25519PublicKey.from_public_bytes(public).verify(signature, base)
        except (InvalidSignature, ValueError):
            raise CryptoError("bad signature") from None
    return {"keyid": named["keyid"], "created": named["created"], "nonce": named["nonce"], "verify": check}
