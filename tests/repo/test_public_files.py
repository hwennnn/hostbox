import hashlib
import re
import tomllib

import pytest
from repo_docs import ADVISORY, ROOT

LICENSE_SHA256 = "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30"
PUBLIC_FILES = [
    "LICENSE",
    "PACKAGE.md",
    "SECURITY.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "CHANGELOG.md",
    ".github/ISSUE_TEMPLATE/bug.yml",
    ".github/ISSUE_TEMPLATE/feature.yml",
    ".github/ISSUE_TEMPLATE/config.yml",
    ".github/pull_request_template.md",
]


@pytest.mark.parametrize("name", PUBLIC_FILES)
def test_file_exists_and_has_no_email_address(name):
    text = (ROOT / name).read_text()
    assert text.strip()
    assert re.findall(r"[\w.+-]+@[\w-]+\.[\w.-]+", text) == []


def test_license_is_the_unmodified_apache_2_text():
    digest = hashlib.sha256((ROOT / "LICENSE").read_bytes()).hexdigest()
    assert digest == LICENSE_SHA256


def test_project_declares_the_license():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    assert project["license"] == "Apache-2.0"


def test_the_package_page_says_what_hostbox_is_not():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    page = (ROOT / project["readme"]).read_text()
    assert "do not use it as your daily driver" in page


@pytest.mark.parametrize(
    "name", ["SECURITY.md", "CODE_OF_CONDUCT.md", ".github/ISSUE_TEMPLATE/config.yml"]
)
def test_reports_go_through_the_advisory_page(name):
    assert ADVISORY in (ROOT / name).read_text()
