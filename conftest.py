import pytest


@pytest.fixture(scope="session", autouse=True)
def _test_profile(django_test_environment):
    from config.test_runner import provision_keyrings, use_local_profile

    provision_keyrings()
    use_local_profile()
