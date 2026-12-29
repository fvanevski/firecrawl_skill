"""What is stored of a prompt must not contain a secret."""

import json
import time

import pytest

from firecrawl_skill.research_store.semantic_service import redact_sensitive

SECRET = "s3cr3t-value"


def test_secrets_are_removed_from_a_prompt_once_and_for_all() -> None:
    prompt = "\n".join(
        (
            f"Authorization: Bearer {SECRET}",
            f"https://example.test/?q=1&api_key={SECRET}&page=2",
            f"postgresql://reader:{SECRET}@db.example.test/research",
            f"password = {SECRET}",
        )
    )
    stored = redact_sensitive(prompt)
    assert SECRET not in stored
    assert "db.example.test/research" in stored and "page=2" in stored
    # The recorded hash is of the redacted text, so a second pass must not change it.
    assert redact_sensitive(stored) == stored


def test_addresses_without_a_password_are_kept() -> None:
    text = "See https://example.test:8080/a and mail someone@example.test"
    assert redact_sensitive(text) == text


@pytest.mark.parametrize(
    "line",
    [
        f'{{"password": "{SECRET}", "port": 5432}}',
        f"{{'api_key': '{SECRET}'}}",
        f'api_key="{SECRET}"',
        f"client_secret={SECRET}",
        f"export AWS_SECRET_ACCESS_KEY={SECRET}",
        f"DB_PASSWORD: {SECRET}",
        f"MY_ACCESS_TOKEN = {SECRET}",
        f'"private_key": "{SECRET} {SECRET}"',
        f"Authorization: Basic {SECRET}",
        f'{{"Authorization": "Basic {SECRET}"}}',
        f"-H 'authorization: token {SECRET}'",
        f"password => '{SECRET}'",
        f"DB_PASS={SECRET}",
        f"export HF_TOKEN={SECRET}",
        f"GITHUB_TOKEN={SECRET}",
        f"npm_token: '{SECRET}'",
        f"pwd={SECRET}",
        f"passphrase: {SECRET}",
        f'{{"secretKey": "{SECRET}"}}',
        f"https://bucket.test/x?X-Amz-Signature={SECRET}",
        f"Cookie: session={SECRET}; theme=dark",
        f"mysql --user root --password {SECRET} --host db",
        f"postgresql://app:{SECRET}@{SECRET}@db.test/x",
        f"-----BEGIN RSA PRIVATE KEY-----\n{SECRET}\n-----END RSA PRIVATE KEY-----",
    ],
)
def test_common_forms_of_a_secret_are_removed(line: str) -> None:
    # Page text reaches the model inside JSON, which escapes quotes and newlines.
    for prompt in (line, json.dumps({"text": line}), json.dumps([json.dumps(line)])):
        stored = redact_sensitive(prompt)
        assert SECRET not in stored, stored
        assert redact_sensitive(stored) == stored


MORE_KEYS = (
    "AIza" + "a1B2-" * 7,
    "glpat-" + "a1B2" * 5,
    "hf_" + "a1B2" * 8,
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl",
)


def test_known_key_shapes_are_removed() -> None:
    for key in (
        "sk-proj-" + "a1B2" * 8,
        "ghp_" + "a1B2" * 9,
        "AKIA" + "ABCD" * 4,
        *MORE_KEYS,
    ):
        assert key not in redact_sensitive(f"use {key} here")


@pytest.mark.parametrize(
    "text",
    [
        "The primary_key: an integer column",
        "max_tokens: 4096 and pad_token = eos",
        "next_token: the token to continue from",
        "Cookie: a small file that a site stores",
        "The secret of good caching is measuring.",
        "Password authentication is the default method.",
        "Authorization: users need the read role.",
        "The skill sk-learn and risk-free",
        '{"source_url":"https://example.test","author":"joe@example.test"}',
        "Use --password to be asked, or bypass: yes",
        "Sort by key: 42 comes first",
    ],
)
def test_ordinary_documentation_is_kept(text: str) -> None:
    assert redact_sensitive(text) == text


@pytest.mark.parametrize("part", ["QUJD", "a-b_c", "x_token: aaaa ", '"password": "'])
def test_removing_secrets_from_a_large_page_is_quick(part: str) -> None:
    started = time.process_time()
    redact_sensitive(part * (200_000 // len(part)))
    assert time.process_time() - started < 5
