import pytest

from snapshot_ledger.store import Store


@pytest.fixture
def store(tmp_path):
    s = Store(tmp_path / "ledger")
    yield s
    s.close()


@pytest.fixture
def write(tmp_path):
    """write(name, [(period, region, value), ...]) -> path of a CSV file."""
    def _write(name, rows, header="period,region,value"):
        path = tmp_path / name
        path.write_text("\n".join([header] + [",".join(map(str, r)) for r in rows]) + "\n",
                        encoding="utf-8")
        return path
    return _write


JAN = [("2026-01", "a", "10"), ("2026-01", "b", "20"), ("2026-01", "c", "30")]
