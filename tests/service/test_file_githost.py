from agent_orchestrator.service.fake_githost import FileGitHost


async def test_file_githost_records_and_finds_prs(tmp_path):
    host = FileGitHost(tmp_path / "sub" / "prs.json")
    assert await host.find_open_pr("o/r", "ao/task-1") is None
    pr = await host.create_pr("o/r", "ao/task-1", "main", "title", "body")
    assert pr.number == 1 and pr.state == "open"
    found = await FileGitHost(tmp_path / "sub" / "prs.json").find_open_pr("o/r", "ao/task-1")
    assert found == pr
    assert await host.find_open_pr("o/r", "ao/task-2") is None


async def test_service_uses_file_githost_without_token(cfg, tmp_path, monkeypatch):
    from agent_orchestrator.service.service import Service

    monkeypatch.delenv("AO_GITHUB_TOKEN", raising=False)
    svc = Service(cfg.model_copy(update={"githost": "fake-file", "fake_githost_path": tmp_path / "prs.json"}))
    try:
        assert isinstance(svc._default_githost(), FileGitHost)
    finally:
        svc.close()
