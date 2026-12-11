"""Audit the complete CI environment and reject incomplete pip-audit results."""

import json
from importlib import metadata
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory

from packaging.utils import canonicalize_name
from packaging.version import Version

ROOT = Path(__file__).resolve().parents[2]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def metadata_location(path, name, version, repository_root=ROOT, environment_root=None):
    """Describe metadata without exposing absolute or arbitrary path components."""
    if path is None:
        return "unavailable:<redacted>"
    location = Path(path)
    if not location.is_absolute():
        return "unavailable:<redacted>"
    location = location.resolve()
    environment_root = Path(sys.prefix) if environment_root is None else Path(environment_root)
    if location.is_relative_to(repository_root.resolve()):
        location_class = "repository"
    elif location.is_relative_to(environment_root.resolve()):
        location_class = "environment"
    else:
        location_class = "outside-approved-roots"
    normalized = canonicalize_name(name)
    basename = location.name
    allowed = {
        f"{normalized}.egg-info",
        f"{normalized.replace('-', '_')}.egg-info",
        f"{normalized}-{version}.dist-info",
        f"{normalized.replace('-', '_')}-{version}.dist-info",
    }
    safe_basename = basename if basename.lower() in allowed else "<redacted>"
    return f"{location_class}:{safe_basename}"


def check_context():
    require(platform.system() == "Linux", "dependency audit requires Linux")
    require(platform.freedesktop_os_release().get("ID") == "ubuntu", "dependency audit requires Ubuntu")
    for key, expected in {
        "GITHUB_ACTIONS": "true",
        "RUNNER_ENVIRONMENT": "github-hosted",
        "RUNNER_OS": "Linux",
    }.items():
        require(os.environ.get(key) == expected, f"dependency audit requires {key}={expected}")
    for key in ("PIPAPI_PYTHON_LOCATION", "PIP_AUDIT_VULNERABILITY_SERVICE"):
        require(key not in os.environ, f"dependency audit forbids {key} override")
    require(metadata.version("pip-audit") == "2.10.1", "pip-audit version changed")
    require(Version("4.2.1") <= Version(metadata.version("filelock")) < Version("5"),
            "patched filelock bound changed")
    require(not (ROOT / ".github/safety-ci-exceptions.yml").exists(),
            "expired filelock exceptions remain")
    require((ROOT / ".safety-policy.yml").is_file(),
            "nltk policy missing before independent retirement review")


def installed_inventory():
    """Return every installed distribution, rejecting ambiguous metadata."""
    inventory = {}
    metadata_paths = {}
    for distribution in metadata.distributions():
        name = distribution.metadata.get("Name")
        version = distribution.version
        require(isinstance(name, str) and bool(name.strip()), "installed distribution has no name")
        require(isinstance(version, str) and bool(version.strip()), f"{name} has no version")
        normalized = canonicalize_name(name)
        path = metadata_location(getattr(distribution, "_path", None), name, version)
        if normalized in inventory:
            previous = metadata_paths[normalized]
            raise RuntimeError(
                f"duplicate installed distribution: {normalized}; "
                f"first={inventory[normalized]} at {previous}; second={version} at {path}"
            )
        inventory[normalized] = version
        metadata_paths[normalized] = path
    require(inventory, "installed inventory is empty")
    for required in ("pal-found-cli", "pip-audit", "filelock", "bandit"):
        require(required in inventory, f"required installed distribution missing: {required}")
    # Safety's old nltk exception has no approved pip-audit alias or policy.
    require("safety" not in inventory, "obsolete Safety scanner remains installed")
    require("nltk" not in inventory, "nltk needs independent policy review")
    return inventory


def check_report(raw, inventory):
    """Require exact name/version coverage and zero skipped or vulnerable rows."""
    try:
        report = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise RuntimeError("pip-audit returned invalid JSON") from exc
    require(isinstance(report, dict) and set(report) == {"dependencies", "fixes"},
            "pip-audit JSON schema changed")
    require(isinstance(report["dependencies"], list), "pip-audit dependencies missing")
    require(isinstance(report["fixes"], list) and not report["fixes"],
            "pip-audit reported unexpected fixes")
    observed = {}
    for row in report["dependencies"]:
        require(isinstance(row, dict), "pip-audit dependency row malformed")
        require("skip_reason" not in row, "pip-audit skipped a distribution")
        require(set(row) == {"name", "version", "vulns"}, "pip-audit dependency schema changed")
        name, version, vulns = row["name"], row["version"], row["vulns"]
        require(isinstance(name, str) and bool(name.strip()), "pip-audit dependency name missing")
        require(isinstance(version, str) and bool(version.strip()), "pip-audit dependency version missing")
        require(isinstance(vulns, list), "pip-audit vulnerability list missing")
        normalized = canonicalize_name(name)
        require(normalized in inventory, "pip-audit coverage differs from installed inventory")
        require(normalized not in observed, f"pip-audit duplicated {normalized}")
        require(not vulns, f"unsuppressed vulnerability in {normalized}")
        observed[normalized] = version
    require(observed == inventory, "pip-audit coverage differs from installed inventory")
    return len(observed)


def main():
    check_context()
    subprocess.run([sys.executable, "-m", "pip", "check"], check=True, timeout=120)
    before = installed_inventory()
    expected = before.copy()
    cli_version = Version(before["pal-found-cli"])
    if cli_version.is_devrelease and cli_version.local:
        origin = metadata.distribution("pal-found-cli").read_text("direct_url.json")
        require(origin is not None, "development CLI is missing install provenance")
        try:
            source = json.loads(origin)
        except ValueError as exc:
            raise RuntimeError("development CLI install provenance is invalid") from exc
        require(isinstance(source, dict) and source.get("url") == ROOT.as_uri()
                and source.get("dir_info") == {},
                "development CLI was not installed from the checkout")
        del expected["pal-found-cli"]
        print(f"PyPI advisory coverage unavailable for first-party pal-found-cli {cli_version}")
    child_env = os.environ.copy()
    child_env["PIPAPI_PYTHON_LOCATION"] = sys.executable
    command = [sys.executable, "-m", "pip_audit", "--strict", "--format", "json",
               "--vulnerability-service", "pypi", "--progress-spinner", "off", "--timeout", "15"]
    with TemporaryDirectory() as directory:
        if expected != before:
            requirements = Path(directory) / "installed-requirements.txt"
            requirements.write_text(
                "".join(f"{name}=={Version(version)}\n" for name, version in sorted(expected.items())),
                encoding="utf-8",
            )
            command.extend(["--no-deps", "--disable-pip", "-r", str(requirements)])
        audit = subprocess.run(
            command, check=False, capture_output=True, text=True, timeout=600, env=child_env,
        )
    if audit.returncode:
        # A findings report can accompany exit 1. Report the validated reason
        # before falling back to an error category. Never print raw output.
        if audit.stdout.strip():
            check_report(audit.stdout, expected)
        error = getattr(audit, "stderr", "").lower()
        if "404 client error" in error or "404 not found" in error:
            raise RuntimeError(f"pip-audit failed: exit {audit.returncode} (HTTP 404)")
        if "timed out" in error or "timeout" in error:
            raise RuntimeError(f"pip-audit failed: exit {audit.returncode} (timeout)")
        raise RuntimeError(f"pip-audit failed: exit {audit.returncode} (no actionable findings report)")
    count = check_report(audit.stdout, expected)
    require(installed_inventory() == before, "installed inventory changed during scan")
    print(f"Audited {count} installed distributions; no skips or vulnerabilities")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        print(f"Dependency audit blocked: {exc}", file=sys.stderr)
        sys.exit(1)
