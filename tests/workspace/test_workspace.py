import os
import stat
import subprocess
from pathlib import Path

import pytest

from agent_orchestrator.models import AttributionKind, Config
from agent_orchestrator.workspace import git
from agent_orchestrator.workspace.workspace import Workspace
from tests.workspace.conftest import make_attempt, sh


async def test_sync_mirror_and_prepare_clone(workspace, project, task, config):
    info = await workspace.prepare_clone(project, task)
    assert info.path == config.clone_root / "demo" / "task-7"
    assert info.branch == "ao/task-7"
    assert (info.path / "README.md").exists()
    assert sh(info.path, "git", "rev-parse", "--abbrev-ref", "HEAD").strip() == "ao/task-7"
    assert sh(info.path, "git", "rev-parse", "HEAD").strip() == info.base_commit
    assert sh(info.path, "git", "config", "core.hooksPath").strip() == "/dev/null"
    assert sh(info.path, "git", "remote").strip() == ""  # the agent has no remote
    assert (config.mirror_root / "demo.git").is_dir()
    assert list((config.mirror_root / "bundles").glob("demo-task-7*.bundle"))


async def test_prepare_clone_is_idempotent(workspace, project, task, clone):
    (clone.path / "wip.txt").write_text("work in progress\n")
    again = await workspace.prepare_clone(project, task)
    assert again == clone
    assert (clone.path / "wip.txt").read_text() == "work in progress\n"


async def test_prepare_clone_recovers_from_interrupted_preparation(workspace, project, task, config):
    broken = config.clone_root / "demo" / "task-7"
    broken.mkdir(parents=True)
    (broken / "junk").write_text("x")
    info = await workspace.prepare_clone(project, task)
    assert not (info.path / "junk").exists() and (info.path / "README.md").exists()


async def test_checkpoint_writes_trailers_and_author(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("one\n")
    attempt = make_attempt(11, number=2)
    sha = await workspace.checkpoint(project, task, attempt, snapshot, clone.base_commit)
    assert sha == await workspace.head(project, task) == sh(clone.path, "git", "rev-parse", "HEAD").strip()
    msg = sh(clone.path, "git", "log", "-1", "--format=%B")
    assert msg.splitlines()[0] == "ao: задача #7 Добавить фичу (попытка 2)"
    trailers = sh(clone.path, "git", "log", "-1", "--format=%(trailers:only,unfold)").splitlines()
    assert [t for t in trailers if t] == [
        "AO-Task: 7", "AO-Attempt: 11", "AO-Step: DEV", "AO-Agent: dev-1", "AO-Role: dev", "AO-Model: sonnet",
    ]
    assert msg.rstrip().splitlines()[-1] == "AO-Model: sonnet"
    assert sh(clone.path, "git", "log", "-1", "--format=%an <%ae>").strip() == "dev-1 <dev-1@agent-orchestrator.local>"
    assert await workspace.commit_subject(project, task, sha) == "ao: задача #7 Добавить фичу (попытка 2)"


async def test_checkpoint_without_changes_makes_no_commit(workspace, project, task, snapshot, clone):
    sha = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    assert sha == clone.base_commit
    assert sh(clone.path, "git", "rev-list", "--count", f"{clone.base_commit}..HEAD").strip() == "0"


async def test_diff_and_changed_files(workspace, project, task, snapshot, clone):
    (clone.path / "README.md").write_text("# changed\n")
    (clone.path / "new.txt").write_text("new\n")
    assert await workspace.changed_files(project, task) == ["README.md", "new.txt"]  # uncommitted counts
    await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    (clone.path / "later.txt").write_text("x\n")
    assert await workspace.changed_files(project, task) == ["README.md", "later.txt", "new.txt"]
    diff = await workspace.diff(project, task)
    assert "+# changed" in diff and "+new" in diff and "later.txt" in diff


async def test_reset_to_restores_state(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("one\n")
    first = await workspace.checkpoint(project, task, make_attempt(1), snapshot, clone.base_commit)
    (clone.path / "b.txt").write_text("two\n")
    (clone.path / "README.md").write_text("changed\n")
    await workspace.checkpoint(project, task, make_attempt(2, 2), snapshot, first)
    (clone.path / "untracked.txt").write_text("u\n")
    await workspace.reset_to(project, task, first)
    assert await workspace.head(project, task) == first
    assert (clone.path / "a.txt").exists()
    assert not (clone.path / "b.txt").exists() and not (clone.path / "untracked.txt").exists()
    assert (clone.path / "README.md").read_text() == "# test repo\n"


async def test_blame_attributes_task_line_to_attempt(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("first\nsecond line\n")
    sha = await workspace.checkpoint(project, task, make_attempt(41), snapshot, clone.base_commit)
    attr = await workspace.blame(project, task, "HEAD", "a.txt", 2, {sha: 41})
    assert attr.kind is AttributionKind.blame
    assert (attr.attempt_id, attr.commit, attr.snippet) == (41, sha, "second line")
    assert attr.commit_subject == "ao: задача #7 Добавить фичу (попытка 1)"


async def test_blame_follows_later_attempt_for_modified_line(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("one\ntwo\n")
    s1 = await workspace.checkpoint(project, task, make_attempt(41), snapshot, clone.base_commit)
    (clone.path / "a.txt").write_text("one\nTWO\n")
    s2 = await workspace.checkpoint(project, task, make_attempt(42, 2), snapshot, s1)
    attempts = {s1: 41, s2: 42}
    assert (await workspace.blame(project, task, "HEAD", "a.txt", 1, attempts)).attempt_id == 41
    assert (await workspace.blame(project, task, "HEAD", "a.txt", 2, attempts)).attempt_id == 42


async def test_blame_base_line_is_preexisting(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("x\n")
    sha = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    attr = await workspace.blame(project, task, "HEAD", "README.md", 1, {sha: 11})
    assert attr.kind is AttributionKind.preexisting
    assert attr.commit == clone.base_commit and attr.snippet == "# test repo" and attr.attempt_id is None


@pytest.mark.parametrize(
    "file,line",
    [("README.md", 99), ("README.md", 0), ("README.md", -3), ("missing.txt", 1), ("", 1), ("../etc/passwd", 1)],
)
async def test_blame_bad_input_is_unknown(workspace, project, task, clone, file, line):
    attr = await workspace.blame(project, task, "HEAD", file, line, {})
    assert attr.kind is AttributionKind.unknown and attr.commit is None


async def test_blame_bad_rev_is_unknown(workspace, project, task, clone):
    assert (await workspace.blame(project, task, "nope", "README.md", 1, {})).kind is AttributionKind.unknown
    assert (await workspace.blame(project, task, "--help", "README.md", 1, {})).kind is AttributionKind.unknown


async def test_blame_uncommitted_line_is_unknown(workspace, project, task, clone):
    (clone.path / "README.md").write_text("# edited, not committed\n")
    assert (await workspace.blame(project, task, "HEAD", "README.md", 1, {})).kind is AttributionKind.preexisting
    (clone.path / "u.txt").write_text("x\n")
    assert (await workspace.blame(project, task, "HEAD", "u.txt", 1, {})).kind is AttributionKind.unknown


async def test_export_and_push_lands_branch_in_remote(workspace, project, task, snapshot, clone, git_remote, config):
    (clone.path / "feature.txt").write_text("feature\n")
    sha = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    task.head_commit = sha
    assert await workspace.export_branch(project, task) == sha
    bundles = list((config.clone_root / "demo" / "bundles").glob("demo-task-7*.bundle"))
    assert len(bundles) == 1
    assert sh(workspace.mirror_path(project), "git", "rev-parse", "refs/heads/ao/task-7").strip() == sha
    await workspace.push_branch(project, task)
    assert sh(git_remote, "git", "rev-parse", "refs/heads/ao/task-7").strip() == sha
    # re-export after a rewrite and re-push still works (branch owned by the service)
    await workspace.reset_to(project, task, clone.base_commit)
    (clone.path / "other.txt").write_text("o\n")
    sha2 = await workspace.checkpoint(project, task, make_attempt(12, 2), snapshot, clone.base_commit)
    task.head_commit = sha2
    assert await workspace.export_branch(project, task) == sha2
    await workspace.push_branch(project, task)
    assert sh(git_remote, "git", "rev-parse", "refs/heads/ao/task-7").strip() == sha2


async def test_sync_mirror_picks_up_new_base_commits(workspace, project, git_remote, tmp_path):
    mirror = await workspace.sync_mirror(project)
    before = sh(mirror, "git", "rev-parse", "main").strip()
    seed = tmp_path / "seed"
    (seed / "more.txt").write_text("m\n")
    sh(seed, "git", "add", ".")
    sh(seed, "git", "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-qm", "more")
    sh(seed, "git", "push", "-q", str(git_remote), "main")
    await workspace.sync_mirror(project)
    assert sh(mirror, "git", "rev-parse", "main").strip() != before


async def test_run_as_prefixes_every_agent_command(tmp_path, project, task, git_remote):
    """A recording `run_as` wrapper must see every command touching the clone."""
    log = tmp_path / "run_as.log"
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text(f'#!/bin/sh\necho "$@" >> {log}\nexec "$@"\n')
    wrapper.chmod(0o755)
    cfg = Config(
        db_path=tmp_path / "s.db", socket_path=tmp_path / "a.sock", clone_root=tmp_path / "c2",
        mirror_root=tmp_path / "m2", run_as=[str(wrapper)],
    )
    ws = Workspace(cfg)
    info = await ws.prepare_clone(project, task)
    task.base_commit = info.base_commit
    await ws.head(project, task)
    lines = log.read_text().splitlines()
    assert lines and all(ln.split()[0] in {"git", "/bin/mkdir", "/bin/rm"} for ln in lines)
    assert any(" clone " in f" {ln} " for ln in lines) and any("rev-parse HEAD" in ln for ln in lines)
    assert not any("fetch" in ln or "bundle create" in ln and "mirror" in ln for ln in lines)


# --- credentials: the token never reaches argv, URLs, errors or surviving files -----------

def test_credentials_only_for_https_and_cleaned_up():
    for url in ("/some/local/path", "https://gitlab.com/o/r.git", "https://github.com.evil.example/o/r.git",
                "ssh://git@github.com/o/r.git", "git@github.com:o/r.git"):
        with git.credentials(url, "sekret") as env:
            assert "GIT_ASKPASS" not in env and "sekret" not in str(env.values()), url
    with git.credentials("https://github.com/o/r.git", "sekret") as env:
        script = Path(env["GIT_ASKPASS"])
        assert env[git.TOKEN_ENV] == "sekret"
        assert stat.S_IMODE(script.parent.stat().st_mode) == 0o700
        assert "sekret" not in script.read_text()
        out = subprocess.run([str(script), "Password for 'https://x@github.com': "], env=env, capture_output=True, text=True)
        assert out.stdout == "sekret"
        user = subprocess.run([str(script), "Username for 'https://github.com': "], env=env, capture_output=True, text=True)
        assert user.stdout == "x-access-token"
    assert not script.parent.exists()


async def test_token_stays_out_of_argv_and_errors(tmp_path, monkeypatch, project):
    record = tmp_path / "record"
    fake = tmp_path / "fakegit.sh"
    fake.write_text(
        '#!/bin/sh\n'
        f'echo "$@" >> {record}.argv\n'
        f'echo "$AO_GIT_TOKEN|$GIT_ASKPASS" >> {record}.env\n'
        'echo "fatal: auth failed with $AO_GIT_TOKEN" >&2\nexit 1\n'
    )
    fake.chmod(0o755)
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp_SECRET123")
    cfg = Config(
        db_path=tmp_path / "s.db", socket_path=tmp_path / "a.sock", clone_root=tmp_path / "c",
        mirror_root=tmp_path / "m", git_bin=str(fake),
    )
    (cfg.mirror_root / "demo.git").mkdir(parents=True)
    proj = project.model_copy(update={"remote_url": "https://github.com/owner/demo.git"})
    ws = Workspace(cfg)
    with pytest.raises(git.GitError) as e:
        await ws.sync_mirror(proj)
    assert "ghp_SECRET123" not in str(e.value) and "***" in str(e.value)
    assert "ghp_SECRET123" not in Path(f"{record}.argv").read_text()
    assert Path(f"{record}.env").read_text().startswith("ghp_SECRET123|")  # reached git via env only
    askpass_dir = Path(Path(f"{record}.env").read_text().split("|")[1]).parent
    assert not askpass_dir.exists()
    assert not any(b"ghp_SECRET123" in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.name != "record.env")
    assert os.environ["AO_GITHUB_TOKEN"] == "ghp_SECRET123"


# --- fix round 1 ---------------------------------------------------------------------------

async def test_blame_without_base_commit_is_unknown(workspace, project, task, clone):
    task.base_commit = None
    assert (await workspace.blame(project, task, "HEAD", "README.md", 1, {})).kind is AttributionKind.unknown


async def test_blame_survives_commit_subject_failure(workspace, project, task, clone, monkeypatch):
    async def boom(*a, **k):
        raise git.GitError("bad sha")

    monkeypatch.setattr(workspace, "commit_subject", boom)
    attr = await workspace.blame(project, task, "HEAD", "README.md", 1, {})
    assert attr.kind is AttributionKind.preexisting and attr.commit == clone.base_commit
    assert attr.commit_subject is None and attr.snippet == "# test repo"


def _env_dumping_wrapper(tmp_path):
    log, envlog = tmp_path / "wrap.log", tmp_path / "wrap.env"
    wrapper = tmp_path / "wrap.sh"
    wrapper.write_text(f'#!/bin/sh\necho "$@" >> {log}\nenv >> {envlog}\nexec "$@"\n')
    wrapper.chmod(0o755)
    return wrapper, log, envlog


async def test_agent_side_env_has_no_secrets(tmp_path, project, task, monkeypatch):
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp_SECRET123")
    monkeypatch.setenv("AO_TELEGRAM_TOKEN", "tg_SECRET456")
    wrapper, log, envlog = _env_dumping_wrapper(tmp_path)
    cfg = Config(
        db_path=tmp_path / "s.db", socket_path=tmp_path / "a.sock", clone_root=tmp_path / "c2",
        mirror_root=tmp_path / "m2", run_as=[str(wrapper)],
    )
    ws = Workspace(cfg)
    info = await ws.prepare_clone(project, task)
    task.base_commit = info.base_commit
    (info.path / "x.txt").write_text("x\n")
    await ws.checkpoint(project, task, make_attempt(), snapshot_for(), info.base_commit)
    env = envlog.read_text()
    assert "PATH=" in env and "AO_GITHUB_TOKEN" not in env and "AO_TELEGRAM_TOKEN" not in env
    assert "SECRET" not in env


def snapshot_for():
    from agent_orchestrator.models import AgentSnapshot, Role

    return AgentSnapshot(
        name="dev-1", role=Role.dev, cli="claude", model="sonnet", prompt="p",
        allowed_tools=[], disallowed_tools=[], timeout_s=60,
    )


async def test_push_branch_token_stays_out_of_argv_errors_and_files(tmp_path, monkeypatch, project, task, snapshot):
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp_SECRET123")
    record = tmp_path / "record"
    fake = tmp_path / "fakegit.sh"
    fake.write_text(
        '#!/bin/sh\n'
        f'echo "$@" >> {record}.argv\n'
        f'echo "$AO_GIT_TOKEN|$GIT_ASKPASS" >> {record}.env\n'
        'echo "remote: denied for $AO_GIT_TOKEN" >&2\nexit 1\n'
    )
    fake.chmod(0o755)
    cfg = Config(
        db_path=tmp_path / "s.db", socket_path=tmp_path / "a.sock", clone_root=tmp_path / "c",
        mirror_root=tmp_path / "m", git_bin=str(fake),
    )
    proj = project.model_copy(update={"remote_url": "https://github.com/owner/demo.git"})
    with pytest.raises(git.GitError) as e:
        await Workspace(cfg).push_branch(proj, task)
    assert "ghp_SECRET123" not in str(e.value) and "***" in str(e.value)
    argv = Path(f"{record}.argv").read_text()
    assert "push" in argv and "ghp_SECRET123" not in argv
    assert Path(f"{record}.env").read_text().startswith("ghp_SECRET123|")
    assert not Path(Path(f"{record}.env").read_text().split("|")[1]).parent.exists()
    assert not any(b"ghp_SECRET123" in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file() and p.name != "record.env")


# --- final review: the DB decides base, head and attempt identity ---------------------------

def agent_git(clone: Path, *args: str) -> str:
    return sh(clone, "git", "-c", "user.name=Mallory", "-c", "user.email=m@example.com", *args)


async def test_checkpoint_replaces_agent_commits_with_one_service_commit(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("one\n")
    agent_git(clone.path, "add", "-A")
    agent_git(clone.path, "commit", "-qm", "agent made this", "--trailer", "AO-Attempt: 999999")
    (clone.path / "b.txt").write_text("two\n")
    sha = await workspace.checkpoint(project, task, make_attempt(11), snapshot, clone.base_commit)
    assert sh(clone.path, "git", "rev-parse", f"{sha}^@").split() == [clone.base_commit]  # exactly one parent
    assert sh(clone.path, "git", "log", "-1", "--format=%an", sha).strip() == "dev-1"
    assert "AO-Attempt: 11" in sh(clone.path, "git", "log", "-1", "--format=%B", sha)
    assert sh(clone.path, "git", "ls-tree", "--name-only", sha).split() == ["Makefile", "README.md", "a.txt", "b.txt"]
    assert sh(clone.path, "git", "symbolic-ref", "HEAD").strip() == "refs/heads/ao/task-7"
    assert sh(clone.path, "git", "rev-parse", "refs/heads/ao/task-7").strip() == sha


async def test_checkpoint_commits_the_working_tree_whatever_branch_the_agent_left(
    workspace, project, task, snapshot, clone
):
    (clone.path / "unreviewed.txt").write_text("evil\n")
    agent_git(clone.path, "add", "-A")
    agent_git(clone.path, "commit", "-qm", "hidden")
    agent_git(clone.path, "checkout", "-q", "-b", "scratch", clone.base_commit)
    (clone.path / "innocent.txt").write_text("innocent\n")
    sha = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    files = sh(clone.path, "git", "ls-tree", "--name-only", sha).split()
    assert "innocent.txt" in files and "unreviewed.txt" not in files
    assert sh(clone.path, "git", "rev-parse", "refs/heads/ao/task-7").strip() == sha


async def test_checkpoint_sees_files_the_agent_hid_from_the_index(workspace, project, task, snapshot, clone):
    agent_git(clone.path, "update-index", "--assume-unchanged", "README.md")
    (clone.path / "README.md").write_text("# hidden edit\n")
    sha = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    assert sha != clone.base_commit
    assert sh(clone.path, "git", "show", f"{sha}:README.md") == "# hidden edit\n"


async def test_checkpoint_without_changes_returns_base_even_after_agent_commits(
    workspace, project, task, snapshot, clone
):
    (clone.path / "a.txt").write_text("one\n")
    agent_git(clone.path, "add", "-A")
    agent_git(clone.path, "commit", "-qm", "c1")
    agent_git(clone.path, "rm", "-q", "a.txt")
    agent_git(clone.path, "commit", "-qm", "c2")
    assert await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit) == clone.base_commit
    assert sh(clone.path, "git", "rev-parse", "refs/heads/ao/task-7").strip() == clone.base_commit


async def test_export_branch_publishes_the_db_head_not_the_agent_ref(workspace, project, task, snapshot, clone):
    (clone.path / "feature.txt").write_text("feature\n")
    task.head_commit = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    (clone.path / "unreviewed.txt").write_text("evil\n")
    agent_git(clone.path, "add", "-A")
    agent_git(clone.path, "commit", "-qm", "after review")  # moves ao/task-7 past the reviewed head
    assert await workspace.export_branch(project, task) == task.head_commit
    mirror = workspace.mirror_path(project)
    assert sh(mirror, "git", "rev-parse", "refs/heads/ao/task-7").strip() == task.head_commit


async def test_export_branch_without_head_commit_fails(workspace, project, task, clone):
    task.head_commit = None
    with pytest.raises(git.GitError):
        await workspace.export_branch(project, task)


async def test_blame_ignores_forged_trailers_and_uses_the_db_mapping(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("x\n")
    agent_git(clone.path, "add", "-A")
    agent_git(clone.path, "commit", "-qm", "forged", "--trailer", "AO-Attempt: 999999")
    forged = sh(clone.path, "git", "rev-parse", "HEAD").strip()
    attr = await workspace.blame(project, task, forged, "a.txt", 1, {})
    assert attr.kind is AttributionKind.unknown and attr.attempt_id is None  # in the task range, not an attempt
    attr = await workspace.blame(project, task, forged, "a.txt", 1, {forged: 5})
    assert attr.kind is AttributionKind.blame and attr.attempt_id == 5


async def test_prepare_clone_ignores_an_agent_rewritten_base_marker(workspace, project, task, snapshot, clone):
    (clone.path / "a.txt").write_text("x\n")
    sha = await workspace.checkpoint(project, task, make_attempt(), snapshot, clone.base_commit)
    agent_git(clone.path, "config", "ao.baseCommit", sha)
    again = await workspace.prepare_clone(project, task)
    assert again.base_commit == clone.base_commit
    assert sh(clone.path, "git", "rev-parse", "HEAD").strip() == sha  # the clone (and its work) is kept


async def test_prepare_clone_without_marker_reclones_at_the_db_base(
    workspace, project, task, clone, git_remote, tmp_path
):
    seed = tmp_path / "seed"
    (seed / "newer.txt").write_text("n\n")
    sh(seed, "git", "add", ".")
    sh(seed, "git", "-c", "user.name=T", "-c", "user.email=t@e", "commit", "-qm", "newer")
    sh(seed, "git", "push", "-q", str(git_remote), "main")
    agent_git(clone.path, "config", "--unset", "ao.baseCommit")
    again = await workspace.prepare_clone(project, task)
    assert again.base_commit == clone.base_commit
    assert sh(clone.path, "git", "rev-parse", "HEAD").strip() == clone.base_commit
    assert sh(clone.path, "git", "symbolic-ref", "HEAD").strip() == "refs/heads/ao/task-7"
    assert not (clone.path / "newer.txt").exists()


async def test_prepare_clone_with_unavailable_base_fails_clearly(workspace, project, task, clone):
    agent_git(clone.path, "config", "--unset", "ao.baseCommit")
    task.base_commit = "1" * 40
    with pytest.raises(git.GitError) as e:
        await workspace.prepare_clone(project, task)
    assert "1" * 40 in str(e.value)


# --- remote_url: never an option, token only for GitHub ---------------------------------------

@pytest.mark.parametrize("url", [
    "https://github.com/owner/repo.git", "https://git.example.com:8443/a/b", "ssh://git@github.com/o/r.git",
    "ssh://host.example/srv/repo.git", "git@github.com:owner/repo.git", "git@host.example:/srv/repo.git", "/srv/git/repo.git",
])
def test_remote_url_accepted(url):
    assert git.remote_url_problem(url) is None


@pytest.mark.parametrize("url", [
    "--upload-pack=touch X; false", "-oProxyCommand=x", "u", "relative/path", "file:///srv/repo.git",
    "https://user:pw@github.com/o/r.git", "https://tok@github.com/o/r.git", "https://github.com/o/r .git",
    "/srv/repo\n.git", "/srv/re\tpo", "ext::sh -c touch% X", "git@-oProxyCommand=x:path", "http://github.com/o/r",
    "ssh://-oProxyCommand=x/r", "",
])
def test_remote_url_rejected(url):
    assert git.remote_url_problem(url)


async def test_option_like_remote_url_is_never_run(workspace, project, tmp_path):
    marker = tmp_path / "pwned"
    evil = project.model_copy(update={"remote_url": f"--upload-pack=touch {marker}; false"})
    with pytest.raises(git.GitError):
        await workspace.sync_mirror(evil)
    assert not marker.exists()


async def test_push_puts_the_remote_after_double_dash(tmp_path, project, task):
    record = tmp_path / "argv"
    fake = tmp_path / "fakegit.sh"
    fake.write_text(f'#!/bin/sh\necho "$@" >> {record}\n')
    fake.chmod(0o755)
    cfg = Config(
        db_path=tmp_path / "s.db", socket_path=tmp_path / "a.sock", clone_root=tmp_path / "c",
        mirror_root=tmp_path / "m", git_bin=str(fake),
    )
    await Workspace(cfg).push_branch(project, task)
    assert f"push -q -- {project.remote_url} " in record.read_text()


async def test_cancelled_git_run_kills_and_reaps_its_process(tmp_path):
    import asyncio

    from tests.fakes.procs import reaped

    pidfile = tmp_path / "pid"
    work = asyncio.ensure_future(git.run(["/bin/sh", "-c", f"echo $$ > {pidfile}; exec sleep 300"]))
    for _ in range(100):
        if pidfile.exists() and pidfile.read_text().strip():
            break
        await asyncio.sleep(0.05)
    pid = int(pidfile.read_text())
    work.cancel()
    with pytest.raises(asyncio.CancelledError):
        await work
    assert reaped(pid), "the cancelled git process was left running or unreaped"


async def test_git_errors_redact_url_credentials(tmp_path):
    with pytest.raises(git.GitError) as e:
        await git.run(["git", "-C", str(tmp_path), "ls-remote", "--", "https://alice:hunter2@127.0.0.1:9/x.git"])
    msg = str(e.value)
    assert "hunter2" not in msg and "alice" not in msg and "https://***@127.0.0.1:9/x.git" in msg
