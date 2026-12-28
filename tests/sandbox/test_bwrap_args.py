import os
from pathlib import Path

import pytest

from agent_orchestrator.sandbox.base import Profile, SandboxError, SandboxSpec
from agent_orchestrator.sandbox.bwrap import HOME, READY_FD, SYSTEM_PATH, build, resolve_ro_paths

TOKEN = "tok-" + "secretvalue1234"


@pytest.fixture
def home(tmp_path, monkeypatch):
    h = tmp_path / "home" / "user"
    h.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(h))
    for var in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR"):
        monkeypatch.delenv(var, raising=False)
    return h


@pytest.fixture
def clone(home):
    c = home / ".local/state/agent-orchestrator/clones/demo/task-1"
    (c / ".git").mkdir(parents=True)
    return c


def mounts(cmd, *flags):
    a = cmd.argv
    return [(a[i], a[i + 1], a[i + 2]) for i in range(len(a) - 2) if a[i] in flags]


def spec(clone, profile=Profile.dev, **kw):
    return SandboxSpec(profile=profile, clone=clone, argv=["claude", "-p"], **kw)


@pytest.mark.parametrize("profile,clone_flag,git_flag,network", [
    (Profile.dev, "--bind", "--ro-bind", True),
    (Profile.checks, "--bind", "--ro-bind", True),
    (Profile.review, "--ro-bind", "--ro-bind", True),
    (Profile.git, "--bind", None, False),
])
def test_profile_table(clone, profile, clone_flag, git_flag, network):
    cmd = build(spec(clone, profile))
    got = [m for m in mounts(cmd, "--bind", "--ro-bind") if m[2].startswith(str(clone))]
    want = [(clone_flag, str(clone), str(clone))]
    if git_flag:
        want.append((git_flag, str(clone / ".git"), str(clone / ".git")))  # after the clone, or it would be hidden
    assert got == want
    assert cmd.network is network
    assert ("--unshare-net" in cmd.argv) is (not network)


@pytest.mark.parametrize("profile", list(Profile))
def test_common_isolation(clone, home, profile):
    cmd = build(spec(clone, profile))
    a = cmd.argv
    for flag in ("--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent"):
        assert flag in a
    assert a[a.index("--cap-drop") + 1] == "ALL"
    assert a[a.index("--uid") + 1] == str(os.getuid())
    sources = [m[1] for m in mounts(cmd, "--bind", "--ro-bind", "--ro-bind-try", "--dev-bind")]
    for s in sources:
        assert s == str(clone) or s.startswith((str(clone), "/usr", "/etc/", "/bin", "/lib", "/sbin")), s
        assert not s.startswith(("/run", "/var", "/etc/passwd", "/etc/shadow", "/etc/ssh")), s
    data = {dest: content for dest, content in cmd.files}
    assert data["/etc/resolv.conf"] == b"nameserver 10.0.2.3\n"
    assert set(data) == {"/etc/passwd", "/etc/group", "/etc/hosts", "/etc/nsswitch.conf", "/etc/resolv.conf"}
    assert str(home).encode() not in b"".join(data.values())
    assert a[-2:] == ["claude", "-p"] and READY_FD < 10


def test_env_is_the_allowlist_plus_the_spec(clone, monkeypatch):
    monkeypatch.setenv("AO_GITHUB_TOKEN", "ghp-host")
    monkeypatch.setenv("SSH_AUTH_SOCK", "/run/x")
    cmd = build(spec(clone, env={"CLAUDE_CODE_OAUTH_TOKEN": TOKEN}))
    assert cmd.env == {
        "PATH": SYSTEM_PATH, "HOME": HOME, "USER": "sandbox", "LOGNAME": "sandbox", "SHELL": "/bin/sh",
        "TMPDIR": "/tmp", "LANG": "C.UTF-8", "TERM": "dumb", "CLAUDE_CODE_OAUTH_TOKEN": TOKEN,
    }
    assert not any(TOKEN in arg for arg in cmd.argv) and "--setenv" not in cmd.argv


@pytest.mark.parametrize("name", ["AO_GITHUB_TOKEN", "AO_TELEGRAM_TOKEN", "AO_GIT_TOKEN"])
def test_service_tokens_are_refused(clone, name):
    with pytest.raises(SandboxError, match=name):
        build(spec(clone, env={name: "x"}))


def test_clone_without_git_dir_or_as_a_symlink_is_refused(tmp_path, clone):
    (tmp_path / "bare").mkdir()
    with pytest.raises(SandboxError, match=".git"):
        build(spec(tmp_path / "bare"))
    build(spec(tmp_path / "bare", Profile.git))  # the service is about to clone into it
    (tmp_path / "link").symlink_to(clone)
    with pytest.raises(SandboxError):
        build(spec(tmp_path / "link"))
    linked = tmp_path / "linked"
    linked.mkdir()
    (linked / ".git").symlink_to(clone / ".git")
    with pytest.raises(SandboxError, match=".git"):
        build(spec(linked))


# --- project tool paths ---

def test_ro_paths_same_mount_point_and_path(clone, home):
    tools, real = home / ".local/bin", home / ".local/share/uv/uv-1"
    tools.mkdir(parents=True)
    real.mkdir(parents=True)
    (real / "uv").write_text("x")
    (tools / "uv").symlink_to(real / "uv")
    node = home / "node/bin"
    node.mkdir(parents=True)
    cmd = build(spec(clone, ro_paths=[tools / "uv", node]))
    ro = mounts(cmd, "--ro-bind")
    target = str(real / "uv")
    assert ("--ro-bind", target, str(tools / "uv")) in ro and ("--ro-bind", target, target) in ro
    assert ("--ro-bind", str(node), str(node)) in ro
    assert cmd.env["PATH"] == f"{tools}:{node}:{SYSTEM_PATH}"
    assert ro.index(("--ro-bind", str(node), str(node))) < ro.index(("--ro-bind", str(clone / ".git"), str(clone / ".git")))
    assert resolve_ro_paths([tools / "uv"]) == [real / "uv"]


@pytest.mark.parametrize("rel", [
    "", "..", "../..", ".ssh", ".ssh/id_ed25519", ".gnupg", ".claude", ".claude/x", ".config", ".config/agent-orchestrator",
    ".local/state/agent-orchestrator", ".local/state/agent-orchestrator/clones", ".local/state", ".local", ".aws",
])
def test_ro_paths_in_the_home_are_refused(clone, home, rel):
    p = home / rel
    if p.name in ("x", "id_ed25519"):
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x")
    else:
        p.mkdir(parents=True, exist_ok=True)
    with pytest.raises(SandboxError):
        resolve_ro_paths([p])
    link = home / "innocent"
    link.symlink_to(p)
    with pytest.raises(SandboxError):
        resolve_ro_paths([link])


@pytest.mark.parametrize("path", ["/", "/run", "/var/run", "/var", "/run/user", "/proc", "/dev", "/sys", "/tmp", "/tmp/.X11-unix"])
def test_system_paths_are_refused(home, path):
    if not Path(path).exists():
        pytest.skip(f"{path} does not exist here")
    with pytest.raises(SandboxError):
        resolve_ro_paths([Path(path)])


def test_other_bad_ro_paths(home, tmp_path):
    for bad in (Path("rel/x"), home / "missing"):
        with pytest.raises(SandboxError):
            resolve_ro_paths([bad])
    own = tmp_path / "custom-state"
    (own / "clones").mkdir(parents=True)
    with pytest.raises(SandboxError):
        resolve_ro_paths([own / "clones"], protected=[own])
    (home / "tool").write_text("x")
    assert resolve_ro_paths([Path("~/tool")]) == [home / "tool"]


def test_ro_paths_with_a_colon_cannot_extend_path(home):
    d = home / "a:b"
    d.mkdir()
    with pytest.raises(SandboxError):
        resolve_ro_paths([d])


def test_directories_with_a_bin_bring_it_into_path(clone, home):
    node = home / "node"
    (node / "bin").mkdir(parents=True)
    (home / "plain").mkdir()
    path = build(spec(clone, ro_paths=[node, home / "plain"])).env["PATH"].split(":")
    assert path[:3] == [str(node / "bin"), str(node), str(home / "plain")]


def test_working_directory_can_be_outside_the_clone(clone):
    a = build(spec(clone, cwd=Path("/home/sandbox/work"))).argv
    i = a.index("--chdir")
    assert a[i + 1] == "/home/sandbox/work" and ["--dir", "/home/sandbox/work"] == a[a.index("/home/sandbox/work") - 1:][:2]
