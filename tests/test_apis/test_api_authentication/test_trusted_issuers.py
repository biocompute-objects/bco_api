#!/usr/bin/env python3

"""Trusted portal issuers

A portal token is verified by calling back to the issuer named in the token,
so only issuers listed in settings.TRUSTED_PORTAL_ISSUERS may be called, and
two instances on one host (e.g. the root portal and /argosdb) must not accept
each other's tokens.
"""

from unittest import mock

import jwt
from django.test import TestCase, RequestFactory, override_settings
from rest_framework import exceptions

from authentication.selectors import is_trusted_portal_issuer
from authentication.services import CustomJSONWebTokenAuthentication

ARGOS = "http://127.0.0.1:8081"
ROOT_PORTAL = "http://localhost:8080"


def portal_token(issuer, email="tester@testing.com"):
    token = jwt.encode({"iss": issuer, "email": email}, "not-checked-here")
    return token.decode() if isinstance(token, bytes) else token


@override_settings(TRUSTED_PORTAL_ISSUERS=[ARGOS])
class IsTrustedPortalIssuerTestCase(TestCase):

    def test_listed_issuer_is_trusted(self):
        self.assertTrue(is_trusted_portal_issuer(ARGOS))

    def test_trailing_slash_is_ignored(self):
        self.assertTrue(is_trusted_portal_issuer(ARGOS + "/"))

    def test_unlisted_issuer_is_rejected(self):
        self.assertFalse(is_trusted_portal_issuer(ROOT_PORTAL))
        self.assertFalse(is_trusted_portal_issuer("https://evil.example"))

    def test_non_string_issuer_is_rejected(self):
        self.assertFalse(is_trusted_portal_issuer(None))
        self.assertFalse(is_trusted_portal_issuer(["http://127.0.0.1:8081"]))


@override_settings(TRUSTED_PORTAL_ISSUERS=[ARGOS])
class PortalTokenAuthenticationTestCase(TestCase):
    fixtures = ['tests/fixtures/test_data']

    def authenticate(self, token):
        request = RequestFactory().get(
            "/api/objects/", HTTP_AUTHORIZATION=f"Bearer {token}"
        )
        return CustomJSONWebTokenAuthentication().authenticate(request)

    @mock.patch("authentication.services.requests.post")
    def test_untrusted_issuer_is_never_called(self, post):
        with self.assertRaises(exceptions.AuthenticationFailed):
            self.authenticate(portal_token(ROOT_PORTAL))
        post.assert_not_called()

    @mock.patch("authentication.services.requests.post")
    def test_trusted_issuer_is_verified_by_callback(self, post):
        post.return_value = mock.Mock(status_code=201)
        user, _ = self.authenticate(portal_token(ARGOS + "/"))
        self.assertEqual(user.email, "tester@testing.com")
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], ARGOS + "/users/auth/verify/")
        self.assertIn("timeout", post.call_args.kwargs)

    @mock.patch("authentication.services.requests.post")
    def test_rejected_callback_fails_authentication(self, post):
        post.return_value = mock.Mock(status_code=401, reason="Unauthorized")
        with self.assertRaises(exceptions.AuthenticationFailed):
            self.authenticate(portal_token(ARGOS))
