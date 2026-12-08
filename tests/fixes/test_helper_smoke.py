from conftest import run_meltzer_tests, run_python


def test_open_tree_imports_meltzer_and_its_tests_run(tree):
    t = tree("open")
    r = run_python(t, "import meltzer, sys; print(meltzer.__file__)")
    assert r.returncode == 0, r.stderr
    assert str(t.meltzer) in r.stdout
    r = run_meltzer_tests(t, "-x", "-k", "transcript")
    assert r.returncode == 0, r.stdout[-3000:] + r.stderr[-2000:]
