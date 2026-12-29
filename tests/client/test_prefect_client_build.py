from pathlib import Path

import pytest
import toml


def get_dependencies_from_pyproject(pyproject_path: Path) -> dict[str, str]:
    pyproject_data = toml.load(pyproject_path)

    dependencies = pyproject_data.get("project", {}).get("dependencies", [])
    return {dep.split(">=")[0].strip(): dep for dep in dependencies}


@pytest.fixture(scope="module")
def prefect_dependencies() -> dict[str, str]:
    root_dir = Path(__file__).parent.parent.parent
    prefect_pyproject = root_dir / "pyproject.toml"
    return get_dependencies_from_pyproject(prefect_pyproject)


def test_client_dependency_matches_prefect(prefect_dependencies: dict[str, str]):
    """Report all client dependency constraints that differ from Prefect's."""
    client_pyproject = Path(__file__).parents[2] / "client" / "pyproject.toml"
    mismatches: list[str] = []
    for name, client_spec in get_dependencies_from_pyproject(client_pyproject).items():
        prefect_spec = prefect_dependencies.get(name)
        specs = f"{name}: client={client_spec}, prefect={prefect_spec}"
        if prefect_spec is None:
            mismatches.append(f"Missing dependency in prefect: {specs}")
            continue
        if name == "whenever":
            # The server uses Whenever's transition lookup on every Python version.
            # The client excludes that code and only needs Whenever on Python 3.13+.
            # Keep the version bounds identical while checking this exact exception.
            client_spec, separator, marker = client_spec.partition(";")
            if not separator or marker.strip() != "python_version>='3.13'":
                mismatches.append(f"Unexpected Python version marker: {specs}")
        if client_spec != prefect_spec:
            mismatches.append(f"Different specifiers: {specs}")

    assert not mismatches, "\n".join(mismatches)
