#!/usr/bin/env python3

"""BCODB registration from a portal (POST /api/auth/register/)

The endpoint is unauthenticated and creates an account whose API token is sent
back to the portal, so the portal must be a trusted issuer taken from the
token itself, and the email must be the token's own.
"""

from unittest import mock

import jwt
from django.contrib.auth.models import User
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

ARGOS = "http://127.0.0.1:8081"


def portal_token(issuer, email):
    token = jwt.encode({"iss": issuer, "email": email}, "not-checked-here")
    return token.decode() if isinstance(token, bytes) else token


@override_settings(TRUSTED_PORTAL_ISSUERS=[ARGOS])
class RegisterFromPortalTestCase(TestCase):
    fixtures = ['tests/fixtures/test_data']

    def setUp(self):
        self.client = APIClient()

    def register(self, token, email, hostname="https://attacker.example/users/"):
        return self.client.post(
            "/api/auth/register/",
            {"hostname": hostname, "email": email, "token": token},
            format="json",
        )

    @mock.patch("authentication.services.requests.post")
    def test_untrusted_issuer_is_rejected_without_callbacks(self, post):
        response = self.register(
            portal_token("https://attacker.example", "new@example.org"),
            "new@example.org",
        )
        self.assertEqual(response.status_code, 401)
        post.assert_not_called()
        self.assertFalse(User.objects.filter(email="new@example.org").exists())

    @mock.patch("authentication.services.requests.post")
    def test_request_hostname_is_ignored(self, post):
        post.return_value = mock.Mock(status_code=201)
        self.register(portal_token(ARGOS, "new@example.org"), "new@example.org")
        called = [c.kwargs["url"] for c in post.call_args_list]
        self.assertTrue(called)
        for url in called:
            self.assertTrue(url.startswith(ARGOS + "/users/"), url)

    @mock.patch("authentication.services.requests.post")
    def test_email_must_match_the_token(self, post):
        post.return_value = mock.Mock(status_code=201)
        response = self.register(
            portal_token(ARGOS, "mallory@example.org"), "victim@example.org"
        )
        self.assertEqual(response.status_code, 403)
        self.assertFalse(User.objects.filter(email="victim@example.org").exists())

    @mock.patch("authentication.services.requests.post")
    def test_failed_verification_is_rejected(self, post):
        post.return_value = mock.Mock(status_code=401)
        response = self.register(portal_token(ARGOS, "new@example.org"), "new@example.org")
        self.assertEqual(response.status_code, 401)
        self.assertFalse(User.objects.filter(email="new@example.org").exists())

    @mock.patch("authentication.services.requests.post")
    def test_trusted_portal_registers_the_token_owner(self, post):
        post.side_effect = [mock.Mock(status_code=201), mock.Mock(status_code=200)]
        response = self.register(portal_token(ARGOS + "/", "New@Example.org"), "new@example.org")
        self.assertEqual(response.status_code, 201)
        self.assertTrue(User.objects.filter(email="new@example.org").exists())
        verify, add = (c.kwargs["url"] for c in post.call_args_list)
        self.assertEqual(verify, ARGOS + "/users/auth/verify/")
        self.assertEqual(add, ARGOS + "/users/bcodb/add/")

    def test_malformed_token_is_rejected(self):
        response = self.register("not-a-jwt", "new@example.org")
        self.assertEqual(response.status_code, 401)
