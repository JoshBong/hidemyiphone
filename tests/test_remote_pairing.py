"""RemotePairing against a pretend phone that checks our identity and signature the way iOS does."""

import asyncio
import json
import base64
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

import hidemyiphone as core
from pymobiledevice3.exceptions import ConnectionTerminatedError
from pymobiledevice3.remote import tunnel_service as ts

UDID = "00008140-000000000000001E"
T = ts.PairingDataComponentType


class PretendPhone:
    """Accepts one paired computer: this identifier with this public key."""

    def __init__(self, identifier, public_key):
        self.identifier, self.public_key = identifier, public_key

    async def serve(self, reader, writer):
        async def receive():
            await reader.readexactly(len(ts.REPAIRING_PACKET_MAGIC))
            size = struct.unpack(">H", await reader.readexactly(2))[0]
            return json.loads(await reader.readexactly(size))["message"]["plain"]["_0"]

        def send(plain):
            body = json.dumps({"message": {"plain": {"_0": plain}}}).encode()
            writer.write(ts.REPAIRING_PACKET_MAGIC + struct.pack(">H", len(body)) + body)

        def send_tlv(*items):
            data = ts.PairingDataComponentTLVBuf.build([ts.PairingDataComponentTLV8(t, v) for t, v in items])
            send({"event": {"_0": {"pairingData": {"_0": {"data": base64.b64encode(data).decode()}}}}})

        def tlv(message):
            data = base64.b64decode(message["event"]["_0"]["pairingData"]["_0"]["data"])
            return ts.RemotePairingProtocol.decode_tlv(ts.PairingDataComponentTLVBuf.parse(data))

        try:
            await receive()
            send({"response": {"_1": {"handshake": {"_0": {"peerDeviceInfo": {"identifier": UDID, "model": "iPhone"}}}}}})
            theirs = tlv(await receive())[T.PUBLIC_KEY]
            key = X25519PrivateKey.generate()
            ours = key.public_key().public_bytes_raw()
            send_tlv((T.STATE, b"\x02"), (T.PUBLIC_KEY, ours))
            shared = key.exchange(X25519PublicKey.from_public_bytes(theirs))
            cipher = ChaCha20Poly1305(HKDF(
                hashes.SHA512(), 32, b"Pair-Verify-Encrypt-Salt", b"Pair-Verify-Encrypt-Info"
            ).derive(shared))
            inner = ts.RemotePairingProtocol.decode_tlv(ts.PairingDataComponentTLVBuf.parse(
                cipher.decrypt(b"\x00\x00\x00\x00PV-Msg03", tlv(await receive())[T.ENCRYPTED_DATA], b"")
            ))
            try:
                assert inner[T.IDENTIFIER].decode() == self.identifier
                Ed25519PublicKey.from_public_bytes(self.public_key).verify(
                    inner[T.SIGNATURE], theirs + inner[T.IDENTIFIER] + ours
                )
                send_tlv((T.STATE, b"\x04"))
            except (AssertionError, InvalidSignature):
                send_tlv((T.STATE, b"\x04"), (T.ERROR, b"\x02"))
            await reader.read()
        except asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()


class RemotePairingTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        p = mock.patch.object(core, "data_dir", lambda: Path(self.dir.name))
        p.start()
        self.addCleanup(p.stop)

    async def connect_after_rename(self, tunnel_class):
        """Pair as one hostname, then connect as another, like a laptop that changed networks."""
        with mock.patch("platform.node", lambda: "home.local"):
            pairing = tunnel_class(UDID, "", 0)
            pairing.remote_unlock_host_key = ""
            pairing.save_pair_record()
            phone = PretendPhone(pairing.identifier, pairing.ed25519_private_key.public_key().public_bytes_raw())
        server = await asyncio.start_server(phone.serve, "127.0.0.1", 0)
        async with server:
            with mock.patch("platform.node", lambda: "dhcp-249.eduroam.example.edu"):
                tunnel = tunnel_class(UDID, "127.0.0.1", server.sockets[0].getsockname()[1])
                try:
                    await tunnel.connect()
                finally:
                    await tunnel.close()

    async def test_pairing_survives_a_new_hostname(self):
        await self.connect_after_rename(core._RemoteTunnel)
        path = core.remote_record_path(UDID)
        self.assertEqual(path.parent, Path(self.dir.name))
        if sys.platform != "win32":
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    async def test_library_default_would_not(self):
        # The reason _OurPairRecord exists. If this starts failing, upstream fixed it and the class can go.
        with mock.patch.object(ts, "create_pairing_records_cache_folder", lambda: Path(self.dir.name)):
            with self.assertRaises(ConnectionTerminatedError):
                await self.connect_after_rename(core.RemotePairingTunnelService)

    async def test_wrong_phone_is_rejected(self):
        with self.assertRaises(ConnectionTerminatedError):
            await self.other_phone()

    async def other_phone(self):
        pairing = core._RemoteTunnel(UDID, "", 0)
        pairing.remote_unlock_host_key = ""
        pairing.save_pair_record()
        phone = PretendPhone("SOMEONE-ELSE", pairing.ed25519_private_key.public_key().public_bytes_raw())
        server = await asyncio.start_server(phone.serve, "127.0.0.1", 0)
        async with server:
            await core._RemoteTunnel(UDID, "127.0.0.1", server.sockets[0].getsockname()[1]).connect()


if __name__ == "__main__":
    unittest.main()
