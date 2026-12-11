"""Personal key generation checks for the disposable PostgreSQL metadata fixture."""

from tests.test_ai_credential_store import check_personal_key_generations


def test_postgres_personal_key_generations(postgres_metadata):
    check_personal_key_generations(
        postgres_metadata.repositories.ai_credentials, postgres_metadata.owner_id
    )
