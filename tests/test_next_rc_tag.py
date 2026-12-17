"""The tag the release-candidate workflow gives a commit on main (scripts/next_rc_tag.sh)."""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "next_rc_tag.sh"


class Repo:
    def __init__(self, path):
        self.path = path
        self.git("init", "-q", "-b", "main")
        self.commit()

    def git(self, *args):
        identity = ["-c", "user.name=test", "-c", "user.email=test@example.com", "-c", "tag.gpgsign=false"]
        done = subprocess.run(["git", *identity, *args], cwd=self.path, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    def commit(self):
        self.git("commit", "-q", "--allow-empty", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def tag(self, *names):
        for name in names:
            self.git("tag", name)

    def next_tag(self, commit="HEAD"):
        done = subprocess.run(
            ["sh", str(SCRIPT), commit, "main"], cwd=self.path, check=True, capture_output=True, text=True
        )
        return done.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    return Repo(tmp_path)


def test_the_first_candidate_is_one_patch_ahead_of_the_latest_release(repo):
    repo.tag("v0.4.69", "v0.4.70")
    repo.commit()
    assert repo.next_tag() == "tag=v0.4.71-rc001"


def test_each_commit_on_main_gets_the_next_number(repo):
    repo.tag("v0.4.70")
    repo.commit()
    repo.tag("v0.4.71-rc001")
    repo.commit()
    repo.tag("v0.4.71-rc009")
    repo.commit()
    assert repo.next_tag() == "tag=v0.4.71-rc010"


def test_a_release_starts_the_count_again(repo):
    repo.tag("v0.4.70")
    repo.commit()
    repo.tag("v0.4.71-rc003")
    repo.commit()
    repo.tag("v0.4.71")
    repo.commit()
    assert repo.next_tag() == "tag=v0.4.72-rc001"


def test_a_repo_with_no_release_starts_at_0_0_1(repo):
    assert repo.next_tag() == "tag=v0.0.1-rc001"


def test_a_commit_that_is_not_the_tip_of_main_gets_none(repo):
    repo.tag("v0.4.70")
    older = repo.commit()
    repo.commit()
    assert repo.next_tag(older) == ""


@pytest.mark.parametrize("existing", ["v0.4.71-rc001", "v0.4.71"])
def test_a_commit_already_tagged_gets_no_second_tag(repo, existing):
    repo.tag("v0.4.70")
    repo.commit()
    repo.tag(existing)
    assert repo.next_tag() == ""
