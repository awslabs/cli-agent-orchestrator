"""The released-schema fixture generator can be rerun without stale homes."""

import importlib.util
from pathlib import Path


def test_generator_reuses_scratch_without_reusing_homes(tmp_path, monkeypatch):
    source = Path(__file__).resolve().parents[1] / "fixtures/db_schemas/generate.py"
    spec = importlib.util.spec_from_file_location("db_schema_generator", source)
    generator = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(generator)
    monkeypatch.setattr(generator, "SCRATCH", tmp_path)
    monkeypatch.setattr(generator, "TAGS", ("v2.5.5", "v2.7.0"))
    homes_seen = []

    def fake_run(command, **kwargs):
        if command[0] == str(generator.PYTHON):
            target = Path(kwargs["env"]["CAO_HOME_DIR"])
            marker = target / "initialized"
            assert marker.exists() == (target.name == "chain" and target in homes_seen)
            assert (target / "settings.json").is_file() == (target.name in {"v2.7.0", "3.0-beta1"})
            marker.touch()
            homes_seen.append(target)

    monkeypatch.setattr(generator.subprocess, "check_output", lambda *args, **kwargs: "commit\n")
    monkeypatch.setattr(generator.subprocess, "run", fake_run)
    monkeypatch.setattr(generator, "write_ddl", lambda *args: None)
    generator.generate()
    generator.generate()
    first_home, second_home = dict.fromkeys(path.parent for path in homes_seen)
    assert first_home != second_home
    for home in (first_home, second_home):
        assert [path.name for path in homes_seen if path.parent == home] == [
            "v2.5.5",
            "chain",
            "v2.7.0",
            "v2.7.0-default",
            "chain",
            "3.0-beta1",
        ]
