"""Fail-closed controls for the installed-environment dependency audit."""

import importlib.util
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github/scripts/check_pip_audit.py"
spec = importlib.util.spec_from_file_location("check_pip_audit", SCRIPT)
scanner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scanner)
INVENTORY = {"pal-found-cli": "0.1.6", "pip-audit": "2.10.1", "filelock": "4.3.0", "bandit": "1.9.4"}


def report(inventory=INVENTORY):
    return json.dumps({
        "dependencies": [{"name": name, "version": version, "vulns": []}
                         for name, version in inventory.items()],
        "fixes": [],
    })


@pytest.fixture
def context(monkeypatch):
    monkeypatch.setattr(scanner.platform, "system", lambda: "Linux")
    monkeypatch.setattr(scanner.platform, "freedesktop_os_release", lambda: {"ID": "ubuntu"})
    for key, value in {"GITHUB_ACTIONS": "true", "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_OS": "Linux"}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("PIPAPI_PYTHON_LOCATION", raising=False)
    monkeypatch.delenv("PIP_AUDIT_VULNERABILITY_SERVICE", raising=False)
    monkeypatch.setattr(scanner.metadata, "version", lambda name: {"pip-audit": "2.10.1", "filelock": "4.3.0"}[name])
    monkeypatch.setattr(scanner, "installed_inventory", lambda: INVENTORY.copy())


def test_full_inventory_passes():
    assert scanner.check_report(report(), INVENTORY) == 4


def test_full_scan_passes_with_exact_inventory(context, monkeypatch):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout=report())

    monkeypatch.setattr(scanner.subprocess, "run", run)
    assert scanner.main() == 0
    assert len(calls) == 2
    assert calls[1][0] == [
        sys.executable, "-m", "pip_audit", "--strict", "--format", "json",
        "--vulnerability-service", "pypi", "--progress-spinner", "off", "--timeout", "15",
    ]
    assert calls[1][1]["timeout"] == 600
    assert calls[1][1]["env"]["PIPAPI_PYTHON_LOCATION"] == sys.executable


@pytest.mark.parametrize("source_matches", [True, False])
def test_development_build_requires_checkout_origin(context, monkeypatch, capsys, source_matches):
    inventory = {**INVENTORY, "pal-found-cli": "0.1.7.dev1+g123"}
    expected = {name: version for name, version in inventory.items() if name != "pal-found-cli"}
    origin = scanner.ROOT.as_uri() if source_matches else "file:///another-checkout"
    monkeypatch.setattr(scanner, "installed_inventory", lambda: inventory.copy())
    monkeypatch.setattr(
        scanner.metadata, "distribution",
        lambda name: SimpleNamespace(read_text=lambda path: json.dumps({"url": origin, "dir_info": {}})),
    )

    def run(argv, **kwargs):
        if argv[2] == "pip":
            return SimpleNamespace(returncode=0)
        assert argv[-4:-1] == ["--no-deps", "--disable-pip", "-r"]
        pins = Path(argv[-1]).read_text(encoding="utf-8").splitlines()
        assert set(pins) == {f"{name}=={version}" for name, version in expected.items()}
        return SimpleNamespace(returncode=0, stdout=report(expected))

    monkeypatch.setattr(scanner.subprocess, "run", run)
    if source_matches:
        assert scanner.main() == 0
        assert "PyPI advisory coverage unavailable for first-party pal-found-cli" in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="was not installed from the checkout"):
            scanner.main()


@pytest.mark.parametrize("mutation", [
    lambda data: data["dependencies"].pop(),
    lambda data: data["dependencies"].append({"name": "extra", "version": "1", "vulns": []}),
    lambda data: data["dependencies"].append(data["dependencies"][0].copy()),
    lambda data: data["dependencies"][0].update(version="999"),
    lambda data: data["dependencies"][0].update(skip_reason="editable"),
    lambda data: data["dependencies"][0].update(vulns=[{"id": "PYSEC-1", "fix_versions": []}]),
    lambda data: data["dependencies"][0].pop("vulns"),
    lambda data: data.update(fixes=[{"name": "foo"}]),
    lambda data: data.update(unexpected=True),
])
def test_incomplete_or_vulnerable_report_blocks(mutation):
    data = json.loads(report())
    mutation(data)
    with pytest.raises(RuntimeError):
        scanner.check_report(json.dumps(data), INVENTORY)


@pytest.mark.parametrize("raw", ["", "not json", "[]", "{}", '{"dependencies":[],"fixes":null}'])
def test_malformed_report_blocks(raw):
    with pytest.raises(RuntimeError):
        scanner.check_report(raw, INVENTORY)


@pytest.mark.parametrize("changed", ["GITHUB_ACTIONS", "RUNNER_ENVIRONMENT", "RUNNER_OS"])
def test_wrong_runner_blocks(context, monkeypatch, changed):
    monkeypatch.setenv(changed, "wrong")
    with pytest.raises(RuntimeError):
        scanner.check_context()


@pytest.mark.parametrize("key", ["PIPAPI_PYTHON_LOCATION", "PIP_AUDIT_VULNERABILITY_SERVICE"])
def test_scanner_environment_override_blocks(context, monkeypatch, key):
    monkeypatch.setenv(key, "unreviewed")
    with pytest.raises(RuntimeError, match="forbids"):
        scanner.check_context()


@pytest.mark.parametrize("package,version", [("pip-audit", "2.10.2"), ("filelock", "3.32.7"), ("filelock", "5.0")])
def test_wrong_scanner_or_filelock_version_blocks(context, monkeypatch, package, version):
    versions = {"pip-audit": "2.10.1", "filelock": "4.3.0"}
    versions[package] = version
    monkeypatch.setattr(scanner.metadata, "version", versions.__getitem__)
    with pytest.raises(RuntimeError):
        scanner.check_context()


def test_inventory_rejects_duplicate_and_unapproved_nltk(monkeypatch):
    def dist(name, version):
        return SimpleNamespace(metadata={"Name": name}, version=version)

    monkeypatch.setattr(scanner.metadata, "distributions", lambda: [
        *[dist(name, version) for name, version in INVENTORY.items()],
        dist("pip_audit", "2.10.1"),
    ])
    with pytest.raises(RuntimeError, match="duplicate"):
        scanner.installed_inventory()
    monkeypatch.setattr(scanner.metadata, "distributions", lambda: [
        *[dist(name, version) for name, version in INVENTORY.items()], dist("nltk", "3.10.3"),
    ])
    with pytest.raises(RuntimeError, match="policy review"):
        scanner.installed_inventory()


def test_duplicate_error_identifies_both_metadata_records(monkeypatch, tmp_path):
    rows = [SimpleNamespace(metadata={"Name": name}, version=version)
            for name, version in INVENTORY.items()]
    rows[0]._path = tmp_path / "secret-user" / "pal_found_cli.egg-info"
    rows.append(SimpleNamespace(
        metadata={"Name": "pal_found_cli"},
        version="0.1.7",
        _path=tmp_path / "secret-mount" / "pal_found_cli-0.1.7.dist-info",
    ))
    monkeypatch.setattr(scanner.metadata, "distributions", lambda: rows)
    with pytest.raises(RuntimeError) as error:
        scanner.installed_inventory()
    message = str(error.value)
    assert "duplicate installed distribution: pal-found-cli" in message
    assert "first=0.1.6 at outside-approved-roots:pal_found_cli.egg-info" in message
    assert "second=0.1.7 at outside-approved-roots:pal_found_cli-0.1.7.dist-info" in message
    assert "secret-user" not in message
    assert "secret-mount" not in message


def test_metadata_location_classes_and_redacts_unapproved_basename(tmp_path):
    repository = tmp_path / "secret-repository"
    environment = tmp_path / "secret-environment"
    outside = tmp_path / "secret-outside"
    expected = "pal_found_cli-0.1.6.dist-info"
    assert scanner.metadata_location(
        repository / expected, "pal-found-cli", "0.1.6", repository, environment,
    ) == f"repository:{expected}"
    assert scanner.metadata_location(
        environment / expected, "pal-found-cli", "0.1.6", repository, environment,
    ) == f"environment:{expected}"
    assert scanner.metadata_location(
        outside / expected, "pal-found-cli", "0.1.6", repository, environment,
    ) == f"outside-approved-roots:{expected}"
    assert scanner.metadata_location(
        outside / "token_secret.dist-info", "pal-found-cli", "0.1.6", repository, environment,
    ) == "outside-approved-roots:<redacted>"
    assert scanner.metadata_location(None, "pal-found-cli", "0.1.6") == "unavailable:<redacted>"


def test_same_version_duplicate_still_fails_without_path_disclosure(monkeypatch, tmp_path):
    rows = [SimpleNamespace(metadata={"Name": name}, version=version)
            for name, version in INVENTORY.items()]
    rows[0]._path = tmp_path / "secret-user" / "first" / "pal_found_cli-0.1.6.dist-info"
    rows.append(SimpleNamespace(
        metadata={"Name": "pal_found_cli"}, version="0.1.6",
        _path=tmp_path / "secret-user" / "second" / "token_secret.dist-info",
    ))
    monkeypatch.setattr(scanner.metadata, "distributions", lambda: rows)
    with pytest.raises(RuntimeError, match="duplicate installed distribution") as error:
        scanner.installed_inventory()
    message = str(error.value)
    assert "first=0.1.6 at outside-approved-roots:pal_found_cli-0.1.6.dist-info" in message
    assert "second=0.1.6 at outside-approved-roots:<redacted>" in message
    assert "secret-user" not in message
    assert "token_secret" not in message


@pytest.mark.parametrize("missing", ["pal-found-cli", "pip-audit", "filelock", "bandit"])
def test_inventory_rejects_missing_required_distribution(monkeypatch, missing):
    rows = [SimpleNamespace(metadata={"Name": name}, version=version)
            for name, version in INVENTORY.items() if name != missing]
    monkeypatch.setattr(scanner.metadata, "distributions", lambda: rows)
    with pytest.raises(RuntimeError, match="required installed distribution missing"):
        scanner.installed_inventory()


def test_inventory_rejects_old_safety_scanner(monkeypatch):
    rows = [SimpleNamespace(metadata={"Name": name}, version=version)
            for name, version in {**INVENTORY, "safety": "3.8.1"}.items()]
    monkeypatch.setattr(scanner.metadata, "distributions", lambda: rows)
    with pytest.raises(RuntimeError, match="obsolete Safety scanner"):
        scanner.installed_inventory()


@pytest.mark.parametrize("code", [1, 2, 64])
def test_scanner_error_blocks(context, monkeypatch, code):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if argv[2] == "pip":
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(returncode=code, stdout=report())

    monkeypatch.setattr(scanner.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="pip-audit failed"):
        scanner.main()
    assert calls[0][0] == [sys.executable, "-m", "pip", "check"]
    assert calls[1][0][:6] == [sys.executable, "-m", "pip_audit", "--strict", "--format", "json"]
    assert calls[1][0][6:8] == ["--vulnerability-service", "pypi"]
    assert "--skip-editable" not in calls[1][0]
    assert "--ignore-vuln" not in calls[1][0]


def test_scanner_reports_redacted_http_error(context, monkeypatch):
    def run(argv, **kwargs):
        if argv[2] == "pip":
            return SimpleNamespace(returncode=0)
        return SimpleNamespace(
            returncode=1, stdout="", stderr="404 Client Error: https://example.test/private"
        )

    monkeypatch.setattr(scanner.subprocess, "run", run)
    with pytest.raises(RuntimeError, match=r"^pip-audit failed: exit 1 \(HTTP 404\)$"):
        scanner.main()


def test_inventory_drift_blocks(context, monkeypatch):
    seen = 0

    def inventory():
        nonlocal seen
        seen += 1
        result = INVENTORY.copy()
        if seen > 1:
            result["filelock"] = "4.3.1"
        return result

    monkeypatch.setattr(scanner, "installed_inventory", inventory)
    monkeypatch.setattr(scanner.subprocess, "run", lambda argv, **kwargs: SimpleNamespace(returncode=0, stdout=report()))
    with pytest.raises(RuntimeError, match="changed during scan"):
        scanner.main()


def test_old_exception_files_removed():
    assert not (ROOT / ".github/safety-ci-exceptions.yml").exists()
    assert not (ROOT / ".github/scripts/check_safety.py").exists()
    assert (ROOT / ".safety-policy.yml").is_file()


def test_old_exception_reintroduction_blocks(context, monkeypatch, tmp_path):
    monkeypatch.setattr(scanner, "ROOT", tmp_path)
    (tmp_path / ".safety-policy.yml").write_text("nltk policy under review")
    path = tmp_path / ".github/safety-ci-exceptions.yml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("expired: 2026-12-02")
    with pytest.raises(RuntimeError, match="expired filelock"):
        scanner.check_context()


def test_nltk_policy_must_remain_until_review(context, monkeypatch, tmp_path):
    monkeypatch.setattr(scanner, "ROOT", tmp_path)
    with pytest.raises(RuntimeError, match="nltk policy missing"):
        scanner.check_context()
