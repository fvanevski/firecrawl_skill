"""What is stored of a prompt must not contain a secret."""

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
