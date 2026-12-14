from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from cryptography.hazmat.primitives.asymmetric import rsa
import jwt

from marksix_cloud_backend.research_delivery import managed_publisher as publisher
from marksix_cloud_backend.research_delivery import publisher_identity as identity
from marksix_cloud_backend.research_delivery.r2_transport import PublishError, R2S3Client
from marksix_cloud_backend.writer_lease import WriterLease, WriterLeaseRejected, acquire


class ManagedPublisherTests(unittest.TestCase):
    def test_oidc_signature_and_workflow_claims(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        now = int(datetime.now(timezone.utc).timestamp())
        claims = dict(iss=identity.ISSUER, aud="marksix-writer", iat=now, nbf=now,
                      exp=now + 90, jti="synthetic", repository=identity.REPO,
                      repository_id="123", ref=identity.REF, workflow_ref=identity.WORKFLOW,
                      runner_environment="github-hosted", event_name="schedule")

        def bearer(payload, signer=key):
            return "Bearer " + jwt.encode(payload, signer, algorithm="RS256", headers={"kid": "fixture"})

        with patch.dict(identity.os.environ, {"MARKSIX_GITHUB_REPOSITORY_ID": "123",
                                               "MARKSIX_MAC_PUBLISHER_TOKEN": "fixture-mac-only"}), patch.object(
            identity.KEYS, "get_signing_key_from_jwt", return_value=SimpleNamespace(key=key.public_key())
        ):
            self.assertTrue(identity.authenticated(bearer(claims), "github"))
            for changes in ({"repository_id": "321"}, {"workflow_ref": "other"}, {"ref": "refs/heads/other"},
                            {"runner_environment": "self-hosted"}, {"event_name": "pull_request"},
                            {"exp": now - 1}, {"aud": "other"}):
                self.assertFalse(identity.authenticated(bearer(claims | changes), "github"))
            self.assertFalse(identity.authenticated(bearer(claims, other), "github"))
            self.assertFalse(identity.authenticated(bearer(claims), "mac"))
            self.assertFalse(identity.authenticated("Bearer fixture-mac-only", "github"))

    def test_staging_existing_bytes_and_conditional_index(self):
        port = R2S3Client(endpoint="https://example.invalid", bucket="sbd-marksix-research",
                          access_key_id="fixture", secret_access_key="fixture")
        with patch.object(port, "_signed_request", side_effect=[
            (412, {}, b""), (200, {}, b"same"), (412, {}, b""),
            (200, {}, b"other"), (412, {}, b""),
        ]) as request:
            port.create("marksix/research/example", b"same")
            with self.assertRaises(PublishError):
                port.create("marksix/research/example", b"same")
            with self.assertRaises(PublishError):
                port.replace_index(publisher.INDEX, b"target", '"prior-etag"')
            self.assertEqual(request.call_args_list[0].kwargs["extra_headers"]["if-none-match"], "*")
            self.assertEqual(request.call_args.kwargs["extra_headers"]["if-match"], '"prior-etag"')

    def test_no_grant_with_unresolved_r2_cas(self):
        cursor = MagicMock()
        cursor.fetchone.side_effect = [{"acquired": True}, {"pending": 1}]
        with self.assertRaises(WriterLeaseRejected):
            acquire(cursor, "github", 8, 60)
        self.assertEqual(cursor.execute.call_count, 2)

    def test_lost_cas_response_reconciles_without_another_write(self):
        lease = WriterLease("github", 7)
        manifest = dict(release_id="next", source_backend_revision=2, as_of_draw_no="26/132", source_revision="b")
        raw = publisher.canonical(manifest)
        index = dict(game="marksix", index_version=1, generation=3, current="prior",
                     releases=[dict(release_id="prior", revision=1, source_revision="a")])
        old = publisher.canonical(index)
        target = publisher.canonical(publisher.successor(index, manifest, raw))
        state = {"current": (old, '"old"'), "intent": None}
        client = MagicMock()
        client.read.side_effect = lambda key: state["current"] if key == publisher.INDEX else (raw, '"manifest"')

        def lost_cas(key, body, etag):
            state["current"] = body, '"new"'
            raise PublishError("lost_response")

        client.replace_index.side_effect = lost_cas
        connection = MagicMock()
        cursor = connection.__enter__.return_value.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = {"acquired": True}

        def execute(sql, args):
            if sql.startswith("INSERT"):
                generation, owner, epoch, predecessor_etag, successor = args
                state["intent"] = dict(generation=generation, owner=owner, epoch=epoch,
                                       predecessor_etag=predecessor_etag, successor=successor)
            if sql.startswith("UPDATE"):
                state["intent"] = None

        cursor.execute.side_effect = execute
        with (patch.object(publisher, "connect_database", return_value=connection),
              patch.object(publisher, "authorize"), patch.object(WriterLease, "require"),
              patch.object(publisher, "pending", side_effect=lambda _: state["intent"]),
              patch.object(publisher, "validate_manifest"), patch.object(publisher, "verify_files"),
              patch.object(publisher, "worker_get", return_value=raw)):
            with self.assertRaises(PublishError):
                publisher.operate(lease, "next", "commit", b"", client)
            self.assertEqual(state["intent"]["successor"], target)
            with self.assertRaises(ValueError):
                publisher.operate(WriterLease("mac", 8), "next", "commit", b"", client)
            self.assertEqual(publisher.operate(lease, "next", "commit", b"", client)["generation"], 4)
        self.assertIsNone(state["intent"])
        self.assertEqual(client.replace_index.call_count, 1)

    def test_successor_increments_index_generation_and_research_revision_separately(self):
        index = dict(game="marksix", index_version=1, generation=3, current="prior",
                     releases=[dict(release_id="prior", revision=1, source_revision="a")])
        manifest = dict(release_id="next", source_backend_revision=2,
                        as_of_draw_no="26/132", source_revision="b")
        result = publisher.successor(index, manifest, b"fixture")
        self.assertEqual((result["generation"], result["releases"][-1]["revision"]), (4, 2))
        with self.assertRaises(ValueError):
            publisher.successor(index, manifest | {"source_backend_revision": 8}, b"fixture")
        with self.assertRaises(ValueError):
            publisher.successor(index, manifest | {"source_revision": "a"}, b"fixture")


if __name__ == "__main__":
    unittest.main()
