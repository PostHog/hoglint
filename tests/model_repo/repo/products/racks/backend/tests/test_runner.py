from products.racks.evals.runner import run


def test_run() -> None:
    assert run(1) >= 0
