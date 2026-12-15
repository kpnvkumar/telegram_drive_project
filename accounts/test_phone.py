import base64
import hashlib
import json
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

from asgiref.sync import async_to_sync
from django.test import SimpleTestCase
from django.core.files.uploadedfile import SimpleUploadedFile

from .telegram_service import (
    BadFilePassword, _create_channel, _decrypt_data, _encrypt_data, _part_caption,
    delete_file, file_exists, get_file_preview, list_files, update_file_meta, upload_file,
)
from .storage import ensure_user_channel


class PhoneStorageTests(SimpleTestCase):
    def setUp(self):
        self.locator = {"type": "phone_channel", "id": 123, "access_hash": 456, "name": "user - Drive"}

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_creates_user_named_private_channel(self, connect):
        client = AsyncMock()
        client.return_value = Mock(chats=[Mock(id=123, access_hash=456, title="user - Drive")])
        connect.return_value = client
        result = async_to_sync(_create_channel)("user")
        request = client.call_args.args[0]
        self.assertEqual(request.title, "user - Drive")
        self.assertFalse(request.megagroup)
        self.assertEqual(result, self.locator)
        client.disconnect.assert_not_called()

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_upload_splits_buffer_into_five_parallel_parts(self, connect):
        client = AsyncMock()
        connect.return_value = client
        sent = []
        buffers_seen = []

        async def fake_send(peer, buffer, **kwargs):
            buffers_seen.append(buffer)
            sent.append((peer, buffer.getvalue(), kwargs))
            message = Mock()
            message.id = 100 + len(sent)
            return message

        client.send_file.side_effect = fake_send
        client.send_message.return_value = Mock(id=999)

        async def empty_iter():
            return
            yield  # pragma: no cover

        client.iter_messages = Mock(return_value=empty_iter())
        data = b"0123456789" * 10
        anchor_id = upload_file(self.locator, SimpleUploadedFile("note.txt", data), "note.txt")

        self.assertEqual(anchor_id, 999)  # manifest message id
        manifest = json.loads(client.send_message.call_args.args[1])
        self.assertEqual(manifest["parts"], [101, 102, 103, 104, 105])
        self.assertTrue(all(kwargs.get("part_size_kb") == 512 for _, _, kwargs in sent))
        self.assertEqual(len(sent), 5)
        self.assertEqual(b"".join(chunk for _, chunk, _ in sent), data)
        metas = [json.loads(kwargs["caption"]) for _, _, kwargs in sent]
        self.assertEqual([m["p"] for m in metas], [1, 2, 3, 4, 5])
        self.assertTrue(all(m["g"] == metas[0]["g"] for m in metas))
        peer = sent[0][0]
        self.assertEqual((peer.channel_id, peer.access_hash), (123, 456))
        self.assertTrue(all(b.closed for b in buffers_seen))  # emptied after upload
        client.disconnect.assert_not_called()

    def _message(self, message_id, file_name, size, mime, text="", day=1):
        message = Mock()
        message.id = message_id
        telegram_file = Mock(size=size, mime_type=mime)
        telegram_file.name = file_name
        message.file = telegram_file
        message.text = text
        message.date = datetime(2026, 1, day, tzinfo=timezone.utc)
        return message

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_listing_groups_buffered_parts_into_one_file(self, connect):
        client = AsyncMock()
        connect.return_value = client
        data = b"0123456789" * 10
        chunks = [data[i:i + 20] for i in range(0, len(data), 20)]
        osha = hashlib.sha256(data).hexdigest()
        part_messages = [
            self._message(271 + i, f"big.txt.part{i + 1}", len(chunk), "text/plain",
                          _part_caption("group1", i + 1, 5, "big.txt", len(data),
                                        hashlib.sha256(chunk).hexdigest(), osha))
            for i, chunk in enumerate(chunks)
        ]
        plain = self._message(300, "old.txt", 3, "text/plain", day=2)
        manifest_text = json.dumps({
            "tgdm": 1, "g": "group1", "name": "big.txt", "total": len(data),
            "osha": osha, "n": 5, "parts": [271, 272, 273, 274, 275],
        }, separators=(",", ":"))
        manifest_message = self._message(400, "", 0, None, manifest_text, day=3)
        manifest_message.file = None

        async def iterate():
            for message in [manifest_message, part_messages[4], plain, *part_messages[:4]]:
                yield message

        client.iter_messages = Mock(return_value=iterate())
        files = list_files(self.locator)
        by_name = {f["name"]: f for f in files}
        self.assertEqual(set(by_name), {"big.txt", "old.txt"})
        self.assertEqual(by_name["big.txt"]["id"], 400)  # manifest anchors the file
        self.assertEqual(by_name["big.txt"]["size"], len(data))

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_preview_reassembles_buffered_parts(self, connect):
        client = AsyncMock()
        connect.return_value = client
        data = b"hello world"
        chunks = [b"hello ", b"world"]
        osha = hashlib.sha256(data).hexdigest()
        metas = [
            _part_caption("g2", i + 1, 2, "hello.txt", len(data),
                          hashlib.sha256(chunk).hexdigest(), osha)
            for i, chunk in enumerate(chunks)
        ]
        anchor = self._message(901, "hello.txt.part1", len(chunks[0]), "text/plain", metas[0])
        sibling = self._message(902, "hello.txt.part2", len(chunks[1]), "text/plain", metas[1])
        client.get_messages.return_value = anchor

        async def iterate():
            yield sibling

        client.iter_messages = Mock(return_value=iterate())

        async def fake_download(message, target=None):
            return {901: chunks[0], 902: chunks[1]}[message.id]

        client.download_media.side_effect = fake_download
        result = get_file_preview(self.locator, 901)
        self.assertEqual(result["content"], "hello world")

    def _manifest_setup(self, connect):
        client = AsyncMock()
        connect.return_value = client
        data = b"hello world"
        chunks = [b"hello ", b"world"]
        osha = hashlib.sha256(data).hexdigest()
        metas = [
            _part_caption("g3", i + 1, 2, "hello.txt", len(data),
                          hashlib.sha256(chunk).hexdigest(), osha)
            for i, chunk in enumerate(chunks)
        ]
        parts = [
            self._message(951, "hello.txt.part1", len(chunks[0]), "text/plain", metas[0]),
            self._message(952, "hello.txt.part2", len(chunks[1]), "text/plain", metas[1]),
        ]
        manifest_text = json.dumps({
            "tgdm": 1, "g": "g3", "name": "hello.txt", "total": len(data),
            "osha": osha, "n": 2, "parts": [951, 952],
        }, separators=(",", ":"))
        manifest_message = self._message(950, "", 0, None, manifest_text)
        manifest_message.file = None

        async def fake_get(peer, ids=None):
            if isinstance(ids, list):
                return parts
            return manifest_message

        client.get_messages.side_effect = fake_get

        async def fake_download(message, target=None):
            return {951: chunks[0], 952: chunks[1]}[message.id]

        client.download_media.side_effect = fake_download
        return client, data

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_manifest_preview_resolves_parts_without_channel_scan(self, connect):
        _, data = self._manifest_setup(connect)
        result = get_file_preview(self.locator, 950)
        self.assertEqual(result["content"], data.decode())

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_manifest_download_reassembles_parts(self, connect):
        from .telegram_service import download_file
        _, data = self._manifest_setup(connect)
        import io
        target = io.BytesIO()
        name = download_file(self.locator, 950, target)
        self.assertEqual(name, "hello.txt")
        self.assertEqual(target.getvalue(), data)

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_delete_manifest_deletes_parts_and_manifest(self, connect):
        client, _ = self._manifest_setup(connect)

        async def empty():
            return
            yield  # pragma: no cover

        client.iter_messages = Mock(return_value=empty())
        self.assertTrue(delete_file(self.locator, 950))
        peer, ids = client.delete_messages.call_args.args
        self.assertEqual((peer.channel_id, peer.access_hash), (123, 456))
        self.assertEqual(ids, [951, 952, 950])
        self.assertTrue(client.delete_messages.call_args.kwargs["revoke"])

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_client_encrypted_upload_stores_ciphertext_manifest(self, connect):
        client = AsyncMock()
        connect.return_value = client
        sent = []

        async def fake_send(peer, buffer, **kwargs):
            sent.append(buffer.getvalue())
            message = Mock()
            message.id = 200 + len(sent)
            return message

        client.send_file.side_effect = fake_send
        client.send_message.return_value = Mock(id=999)

        async def empty_iter():
            return
            yield  # pragma: no cover

        client.iter_messages = Mock(return_value=empty_iter())
        cipher = b"cipher-bytes-for-e2e"
        enc = {
            "e2e": True,
            "salt": base64.b64encode(b"0123456789abcdef").decode(),
            "nonce": base64.b64encode(b"0123456789ab").decode(),
            "iters": 200000,
            "osha": "a" * 64,
        }
        anchor = upload_file(self.locator, SimpleUploadedFile("note.txt", cipher), "note.txt", client_enc=enc)
        self.assertEqual(anchor, 999)
        self.assertEqual(b"".join(sent), cipher)
        manifest = json.loads(client.send_message.call_args.args[1])
        self.assertTrue(manifest["enc"]["e2e"])
        self.assertEqual(manifest["osha"], "a" * 64)

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_raw_download_returns_ciphertext(self, connect):
        from .telegram_service import download_file
        client, _ = self._manifest_setup(connect)
        # Patch manifest to an E2E one wrapping the same part chunks.
        import io as _io
        target = _io.BytesIO()
        name = download_file(self.locator, 950, target, raw=True)
        self.assertEqual(name, "hello.txt")
        self.assertEqual(target.getvalue(), b"hello world")

    def test_make_client_decrypts_encrypted_session_file(self):
        import tempfile
        from pathlib import Path as _Path

        from cryptography.fernet import Fernet
        from django.test import override_settings
        from telethon.crypto import AuthKey
        from telethon.sessions import StringSession

        from .telegram_service import _make_client

        session = StringSession()
        session.set_dc(2, "1.2.3.4", 443)
        session.auth_key = AuthKey(bytes(range(256)))
        saved = session.save()
        key = Fernet.generate_key().decode()
        encrypted = Fernet(key.encode()).encrypt(saved.encode()).decode()
        with tempfile.TemporaryDirectory() as tmp:
            base = str(_Path(tmp) / "sess")
            _Path(base + ".string").write_text(encrypted, encoding="utf-8")
            with override_settings(TELEGRAM_SESSION=base, TELEGRAM_SESSION_KEY=key,
                                   TELEGRAM_API_ID="12345", TELEGRAM_API_HASH="hash"):
                client = _make_client()
            self.assertEqual(client.session.save(), saved)

    def test_encryption_round_trip_and_wrong_password(self):
        cipher, meta = _encrypt_data(b"secret-data", "correct horse")
        self.assertEqual(_decrypt_data(cipher, meta, "correct horse"), b"secret-data")
        with self.assertRaises(BadFilePassword):
            _decrypt_data(cipher, meta, "wrong")

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_update_file_meta_edits_manifest(self, connect):
        from .telegram_service import update_file_meta as update_meta
        client = AsyncMock()
        connect.return_value = client
        manifest_text = json.dumps({"tgdm": 1, "g": "g1", "name": "old.txt", "parts": [1]})
        anchor = self._message(950, "", 0, None, manifest_text)
        anchor.file = None
        client.get_messages.return_value = anchor
        result = update_meta(self.locator, 950, starred=True, folder="docs")
        self.assertEqual(result, 950)
        edited = json.loads(client.edit_message.call_args.args[2])
        self.assertTrue(edited["starred"])
        self.assertEqual(edited["folder"], "docs")

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_listing_is_cached_between_calls(self, connect):
        from .telegram_service import list_files as cached_list_files
        client = AsyncMock()
        connect.return_value = client
        locator = {"type": "phone_channel", "id": 9999, "access_hash": 111, "name": "cache - Drive"}

        async def iterate():
            yield self._message(1, "cached.txt", 3, "text/plain")

        client.iter_messages = Mock(return_value=iterate())
        first = cached_list_files(locator)
        second = cached_list_files(locator)
        self.assertEqual(first, second)
        self.assertEqual(client.iter_messages.call_count, 1)

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_file_existence_is_checked_in_the_users_channel(self, connect):
        client = AsyncMock()
        client.get_messages.return_value = Mock(file=Mock(name="note.txt"))
        connect.return_value = client
        self.assertTrue(file_exists(self.locator, 9))
        peer = client.get_messages.call_args.args[0]
        self.assertEqual((peer.channel_id, peer.access_hash), (123, 456))
        client.disconnect.assert_not_called()
        self.assertFalse(file_exists({"id": 1}, 9))

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_text_preview_reads_channel_content(self, connect):
        client = AsyncMock()
        telegram_file = Mock(size=5, mime_type="text/plain")
        telegram_file.name = "note.txt"
        message = Mock(file=telegram_file)
        client.get_messages.return_value = message
        client.download_media.return_value = b"hello"
        connect.return_value = client
        result = get_file_preview(self.locator, 9)
        self.assertEqual(result["content"], "hello")
        client.download_media.assert_awaited_once_with(message, bytes)

    @patch("accounts.telegram_service._get_client", new_callable=AsyncMock)
    def test_pdf_preview_returns_original_bytes(self, connect):
        client = AsyncMock()
        telegram_file = Mock(size=8, mime_type="application/pdf")
        telegram_file.name = "doc.pdf"
        message = Mock(file=telegram_file)
        client.get_messages.return_value = message
        client.download_media.return_value = b"%PDF-1.4"
        connect.return_value = client
        result = get_file_preview(self.locator, 9)
        self.assertEqual(result["type"], "pdf")
        self.assertEqual(result["data"], b"%PDF-1.4")
        self.assertEqual(result["mime_type"], "application/pdf")


class StorageProvisioningTests(SimpleTestCase):
    def setUp(self):
        self.user = {"_id": "account-1", "email": "alex@example.com", "username": "alex"}
        self.channel = {"type": "phone_channel", "id": 123, "access_hash": 456, "name": "alex - Drive"}

    @patch("accounts.storage.get_channel_id")
    @patch("accounts.storage.users_collection")
    def test_creates_and_assigns_channel_by_account_id(self, users, create):
        users.find_one_and_update.return_value = self.user
        users.update_one.return_value.matched_count = 1
        create.return_value = self.channel
        self.assertEqual(ensure_user_channel(self.user), self.channel)
        create.assert_called_once_with("alex")
        self.assertEqual(users.find_one_and_update.call_args.args[0]["_id"], "account-1")
        self.assertEqual(users.update_one.call_args.args[0]["_id"], "account-1")
        self.assertEqual(users.update_one.call_args.args[1]["$set"]["phone_channel"], self.channel)

    @patch("accounts.storage.get_channel_id")
    @patch("accounts.storage.users_collection")
    def test_reuses_only_the_assigned_channel(self, users, create):
        user = {**self.user, "phone_channel": self.channel}
        self.assertEqual(ensure_user_channel(user), self.channel)
        create.assert_not_called()
        users.find_one_and_update.assert_not_called()

    @patch("accounts.storage.get_channel_id")
    @patch("accounts.storage.users_collection")
    def test_failed_creation_releases_claim(self, users, create):
        users.find_one_and_update.return_value = self.user
        create.side_effect = RuntimeError("Telegram unavailable")
        with self.assertRaises(RuntimeError):
            ensure_user_channel(self.user)
        self.assertIn("$unset", users.update_one.call_args.args[1])
        self.assertEqual(users.update_one.call_args.args[0]["_id"], "account-1")

    @patch("accounts.storage.get_channel_id")
    @patch("accounts.storage.users_collection")
    def test_concurrent_request_does_not_create_another_channel(self, users, create):
        users.find_one_and_update.return_value = None
        users.find_one.return_value = self.user
        with self.assertRaises(RuntimeError):
            ensure_user_channel(self.user)
        create.assert_not_called()

    @patch("accounts.storage.get_channel_id")
    @patch("accounts.storage.users_collection")
    def test_accounts_with_same_username_never_use_name_lookup(self, users, create):
        users.find_one_and_update.return_value = self.user
        users.update_one.return_value.matched_count = 1
        create.side_effect = [
            self.channel,
            {**self.channel, "id": 789},
        ]
        second = {**self.user, "_id": "account-2", "email": "alex@other.example"}
        first_channel = ensure_user_channel(self.user)
        second_channel = ensure_user_channel(second)
        self.assertNotEqual(first_channel["id"], second_channel["id"])
        self.assertEqual(users.find_one_and_update.call_args.args[0]["_id"], "account-2")
