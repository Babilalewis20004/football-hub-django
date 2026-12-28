import pytest


@pytest.fixture(scope="session", autouse=True)
def _mfa_keyrings(django_test_environment):
    from config.test_runner import provision_keyrings

    provision_keyrings()
