"""What is stored of a prompt must not contain a secret."""

import json
import re
import time
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from firecrawl_skill import model_gateway
from firecrawl_skill.redaction import redact_sensitive
from firecrawl_skill.research_store.semantic_service import SemanticCallService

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


def test_every_form_of_our_own_credentials_is_removed(monkeypatch) -> None:
    monkeypatch.setenv("FIRST_API_KEY", "lamp-moon")
    monkeypatch.setenv("SECOND_API_KEY", "lamp-moon-12345-zz")
    monkeypatch.setenv("THIRD_TOKEN", 'zebra"é\\moon')
    monkeypatch.setenv("SOME_URL", "https://db.test/x?user=joe&password=stripes%20now")
    text = 'lamp-moon-12345-zz, lamp-moon, zebra"é\\moon, stripes%20now, stripes now'
    for prompt in (text, json.dumps(text), json.dumps([json.dumps(text)])):
        shown = model_gateway._redact(prompt)
        assert shown.count("[REDACTED]") == 5, shown
        assert not re.search("lamp|zebra|moon|stripes|12345", shown), shown


def test_a_quote_that_never_closes_hides_only_the_next_word() -> None:
    text = json.dumps({"a": 'password="s3cr3t and more\nnext line', "b": 'say "x"'})
    shown = redact_sensitive(text)
    assert "s3cr3t" not in shown and "next line" in shown and "say" in shown


def test_the_correction_of_a_retry_holds_none_of_our_credentials(monkeypatch) -> None:
    monkeypatch.setenv("SOME_API_KEY", "zebra-lamp-moon")
    sent = []

    def answer(_url, payload, _headers, _timeout):
        sent.append(payload["messages"][-1]["content"])
        content = json.dumps({"value": "x"})
        reply = {"choices": [{"message": {"content": content}}]}
        return reply, None, 200

    def refuse_once(_value) -> None:
        if len(sent) == 1:
            raise ValueError("unexpected zebra-lamp-moon")

    monkeypatch.setattr(model_gateway, "_request_json", answer)
    model_gateway.call_structured(
        "local",
        "scripted",
        "system",
        "user",
        {"type": "object", "properties": {"value": {"type": "string"}}},
        post_validate=refuse_once,
    )
    assert len(sent) == 2
    assert "unexpected [REDACTED]" in sent[1] and "zebra" not in sent[1]


def test_the_correction_of_a_retry_is_stored_as_sent() -> None:
    sent = "key: token:[REDACTED] here"
    assert redact_sensitive(sent) != sent, "a second pass must be able to change it"
    uow = MagicMock()
    uow.__enter__.return_value = uow
    context = {
        "run_id": uuid4(),
        "stage": "claims",
        "schema_name": "claims",
        "schema_version": 1,
        "idempotency_key": "one",
    }
    SemanticCallService(lambda: uow).finish_model_call(
        context,
        uuid4(),
        status="complete",
        provenance={},
        attempts=[{"attempt": 1}, {"attempt": 2, "prompt_addition": sent}],
        artifacts=[],
    )
    metadata = uow.semantic_calls.finalize_semantic_call.call_args.args[3]
    assert metadata["attempts"][1]["prompt_addition"] == sent


def test_our_credentials_are_removed_in_the_form_an_address_gives_them(
    monkeypatch,
) -> None:
    monkeypatch.setenv("SOME_API_KEY", "ab+cd/ef 12==")
    for form in (
        "ab%2Bcd%2Fef%2012%3D%3D",
        "ab%2bcd%2fef%2012%3d%3d",
        "ab%2Bcd%2Fef+12%3D%3D",
    ):
        assert model_gateway._redact(f"q={form}.") == "q=[REDACTED]."


@pytest.mark.parametrize(
    "text",
    [
        "default password: none",
        "the password = required",
        '"api_key": null',
        "client_secret: optional",
    ],
)
def test_a_statement_about_a_password_is_no_password(text: str) -> None:
    assert redact_sensitive(text) == text


@pytest.mark.parametrize("value", ["none-such-9", "nonesuch", "true-blue1"])
def test_a_password_that_begins_like_such_a_word_is_removed(value: str) -> None:
    assert value not in redact_sensitive(f"password: {value}")
