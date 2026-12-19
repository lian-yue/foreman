"""The relay's message protection against the RFC test vectors: HPKE (RFC 9180 A.1.1, A.2.1),
Oblivious HTTP (RFC 9458 appendix A), Binary HTTP framing, and the RFC 9421 signature fields."""
import unittest

import foreman_fixture  # noqa: F401  (puts the scripts folder on sys.path)

from fm import relay_crypto as C  # noqa: E402

h = bytes.fromhex
INFO = h("4f6465206f6e2061204772656369616e2055726e")
PT = h("4265617574792069732074727574682c20747275746820626561757479")

VECTORS = {   # RFC 9180 appendix A, base mode, DHKEM(X25519, HKDF-SHA256), HKDF-SHA256
    C.AEAD_AES128GCM: dict(
        skE="52c4a758a802cd8b936eceea314432798d5baf2d7e9235dc084ab1b9cfa2f736",
        pkE="37fda3567bdbd628e88668c3c8d7e97d1d1253b6d4ea6d44c150f741f1bf4431",
        pkR="3948cfe0ad1ddb695d780e59077195da6c56506b027329794ab02bca80815c4d",
        skR="4612c550263fc8ad58375df3f557aac531d26850903e55a9f23f21d8534e8ac8",
        key="4531685d41d65f03dc48f6b8302c05b0", nonce="56d890e5accaaf011cff4b7d",
        exporter="45ff1c2e220db587171952c0592d5f5ebe103f1561a2614e38f2ffd47e99e3f8",
        cts={0: "f938558b5d72f1a23810b4be2ab4f84331acc02fc97babc53a52ae8218a355a96d8770ac83d07bea87e13c512a",
             1: "af2d7e9ac9ae7e270f46ba1f975be53c09f8d875bdc8535458c2494e8a6eab251c03d0c22a56b8ca42c2063b84",
             256: "957f9800542b0b8891badb026d79cc54597cb2d225b54c00c5238c25d05c30e3fbeda97d2e0e1aba483a2df9f2"},
        exports={b"": "3853fe2b4035195a573ffc53856e77058e15d9ea064de3e59f4961d0095250ee",
                 h("54657374436f6e74657874"): "e9e43065102c3836401bed8c3c3c75ae46be1639869391d62c61f1ec7af54931"}),
    C.AEAD_CHACHA20POLY1305: dict(
        skE="f4ec9b33b792c372c1d2c2063507b684ef925b8c75a42dbcbf57d63ccd381600",
        pkE="1afa08d3dec047a643885163f1180476fa7ddb54c6a8029ea33f95796bf2ac4a",
        pkR="4310ee97d88cc1f088a5576c77ab0cf5c3ac797f3d95139c6c84b5429c59662a",
        skR="8057991eef8f1f1af18f4a9491d16a1ce333f695d4db8e38da75975c4478e0fb",
        key="ad2744de8e17f4ebba575b3f5f5a8fa1f69c2a07f6e7500bc60ca6e3e3ec1c91", nonce="5c4d98150661b848853b547f",
        exporter="a3b010d4994890e2c6968a36f64470d3c824c8f5029942feb11e7a74b2921922",
        cts={0: "1c5250d8034ec2b784ba2cfd69dbdb8af406cfe3ff938e131f0def8c8b60b4db21993c62ce81883d2dd1b51a28",
             1: "6b53c051e4199c518de79594e1c4ab18b96f081549d45ce015be002090bb119e85285337cc95ba5f59992dc98c",
             256: "7a4a13e9ef23978e2c520fd4d2e757514ae160cd0cd05e556ef692370ca53076214c0c40d4c728d6ed9e727a5b"},
        exports={b"": "4bbd6243b8bb54cec311fac9df81841b6fd61f56538a775e7c80a9f40160606e",
                 h("54657374436f6e74657874"): "5acb09211139c43b3090489a9da433e8a30ee7188ba8b0a9a1ccf0c229283e53"}),
}


def aad(seq):
    return b"Count-" + str(seq).encode()


class HPKE(unittest.TestCase):
    def test_rfc9180_base_vectors(self):
        for aead, v in VECTORS.items():
            with self.subTest(aead=aead):
                enc, sender = C.setup_base_s(h(v["pkR"]), INFO, C.KDF_HKDF_SHA256, aead, h(v["skE"]))
                self.assertEqual(enc.hex(), v["pkE"])
                self.assertEqual((sender.key.hex(), sender.base_nonce.hex(), sender.exporter_secret.hex()),
                                 (v["key"], v["nonce"], v["exporter"]))
                receiver = C.setup_base_r(enc, C.X25519PrivateKey.from_private_bytes(h(v["skR"])), INFO,
                                          C.KDF_HKDF_SHA256, aead)
                for seq in range(257):
                    ct = sender.seal(aad(seq), PT)
                    self.assertEqual(receiver.open(aad(seq), ct), PT)
                    if seq in v["cts"]:
                        self.assertEqual(ct.hex(), v["cts"][seq])
                for ctx, value in v["exports"].items():
                    self.assertEqual(sender.export(ctx, 32).hex(), value)
                    self.assertEqual(receiver.export(ctx, 32).hex(), value)

    def test_tampering_is_refused(self):
        v = VECTORS[C.AEAD_CHACHA20POLY1305]
        enc, sender = C.setup_base_s(h(v["pkR"]), INFO, C.KDF_HKDF_SHA256, C.AEAD_CHACHA20POLY1305)
        receiver = C.setup_base_r(enc, C.X25519PrivateKey.from_private_bytes(h(v["skR"])), INFO,
                                  C.KDF_HKDF_SHA256, C.AEAD_CHACHA20POLY1305)
        ct = bytearray(sender.seal(b"", PT))
        ct[0] ^= 1
        with self.assertRaises(C.CryptoError):
            receiver.open(b"", bytes(ct))


class OHTTP(unittest.TestCase):
    """RFC 9458 appendix A, byte for byte."""
    SK = h("3c168975674b2fa8e465970b79c8dcf09f1c741626480bd4c6162fc5b6a98e1a")
    CONFIG = h("01002031e1f05a740102115220e9af918f738674aec95f54db6e04eb705aae8e79815500080001000100010003")
    REQUEST = h("00034745540568747470730b6578616d706c652e636f6d012f")
    EPHEMERAL = h("bc51d5e930bda26589890ac7032f70ad12e4ecb37abb1b65b1256c9c48999c73")
    ENCAPSULATED = h("010020000100014b28f881333e7c164ffc499ad9796f877f4e1051ee6d31bad19dec96c208b4726374e469135906"
                     "992e1268c594d2a10c695d858c40a026e7965e7d86b83dd440b2c0185204b4d63525")
    RESPONSE = h("0140c8")
    NONCE = h("c789e7151fcba46158ca84b04464910d")
    ENC_RESPONSE = h("c789e7151fcba46158ca84b04464910d86f9013e404feea014e7be4a441f234f857fbd")

    def test_rfc9458_example(self):
        server = C.ServerKey(1, self.SK)
        self.assertEqual(server.config(), self.CONFIG)
        (config,) = C.parse_keys(C.keys_media([self.CONFIG]))
        message, client_state = C.encapsulate_request(config, self.REQUEST, self.EPHEMERAL,
                                                      (C.KDF_HKDF_SHA256, C.AEAD_AES128GCM))
        self.assertEqual(message, self.ENCAPSULATED)
        request, server_state = server.decapsulate(message)
        self.assertEqual(request, self.REQUEST)
        self.assertEqual(server_state[0].export(C.RESPONSE_LABEL, 16).hex(), "62d87a6ba569ee81014c2641f52bea36")
        response = C.encapsulate_response(server_state, self.RESPONSE, self.NONCE)
        self.assertEqual(response, self.ENC_RESPONSE)
        self.assertEqual(C.decapsulate_response(client_state, response), self.RESPONSE)
        # The truncated messages of the example decode as RFC 9292 section 3.8 says.
        self.assertEqual(C.decode_request(self.REQUEST), ("GET", "https", "example.com", "/", [], b""))
        self.assertEqual(C.decode_response(self.RESPONSE), (200, [], b""))

    def test_default_suite_round_trip_and_wrong_key(self):
        server = C.ServerKey(*C.ServerKey.generate())
        (config,) = C.parse_keys(C.keys_media([server.config()]))
        body = C.encode_request("POST", "http", "relay", "/v1/x", [("Content-Type", "application/json")], "任务".encode())
        message, state = C.encapsulate_request(config, body)
        self.assertEqual(message[5:7], b"\x00\x03")                   # ChaCha20-Poly1305 by default
        request, server_state = server.decapsulate(message)
        self.assertEqual(C.decode_request(request)[4:], ([("content-type", "application/json")], "任务".encode()))
        reply = C.encode_response(200, [("content-type", "application/json")], b"{}")
        self.assertEqual(C.decode_response(C.decapsulate_response(state, C.encapsulate_response(server_state, reply))),
                         (200, [("content-type", "application/json")], b"{}"))
        other = C.ServerKey(server.key_id, C.ServerKey.generate()[1])
        with self.assertRaises(C.CryptoError):
            other.decapsulate(message)
        with self.assertRaises(C.CryptoError):
            C.decode_request(request + b"\x01")                         # non-zero padding
        C.decode_request(request + b"\x00\x00")                          # zero padding is fine


class Signatures(unittest.TestCase):
    def setUp(self):
        self.key = C.new_private_key()
        self.public = C.public_raw(self.key)

    def check(self, fields, method="POST", path="/v1/submit", content=b'{"a":1}'):
        result = C.verify(fields, method, path, content)
        result["verify"](self.public)
        return result

    def test_round_trip_and_fields(self):
        fields = C.sign(self.key, "POST", "/v1/submit", b'{"a":1}', 1_900_000_000, "n" * 22)
        result = self.check(fields)
        self.assertEqual((result["keyid"], result["created"], result["nonce"]),
                         (C.key_id(self.public), 1_900_000_000, "n" * 22))
        self.assertTrue(dict(fields)["signature-input"].startswith(
            'sig1=("@method" "@path" "content-digest");created=1900000000;nonce="nnnnnnnnnnnnnnnnnnnnnn";keyid="'))

    def test_each_covered_part_is_bound(self):
        fields = C.sign(self.key, "POST", "/v1/submit", b'{"a":1}', 1_900_000_000, "n" * 22)
        for change in (dict(method="GET"), dict(path="/v1/cancel"), dict(content=b'{"a":2}')):
            with self.subTest(change=change), self.assertRaises(C.CryptoError):
                self.check(fields, **change)
        forged = [(n, v.replace("created=1900000000", "created=1900000001")) for n, v in fields]
        with self.assertRaises(C.CryptoError):
            self.check(forged)
        other = C.new_private_key()
        with self.assertRaises(C.CryptoError):
            result = C.verify(fields, "POST", "/v1/submit", b'{"a":1}')
            result["verify"](C.public_raw(other))

    def test_missing_or_duplicate_fields_are_refused(self):
        fields = C.sign(self.key, "POST", "/p", b"", 1, "n" * 22)
        with self.assertRaises(C.CryptoError):
            C.verify(fields + [fields[2]], "POST", "/p", b"")
        with self.assertRaises(C.CryptoError):
            C.verify([f for f in fields if f[0] != "content-digest"], "POST", "/p", b"")
        narrow = [(n, v.replace(' "content-digest"', "")) if n == "signature-input" else (n, v) for n, v in fields]
        with self.assertRaises(C.CryptoError):
            C.verify(narrow, "POST", "/p", b"")


if __name__ == "__main__":
    unittest.main()
