import pytest

from si_helpers import sample_rows


@pytest.fixture
def rows():
    return sample_rows()
