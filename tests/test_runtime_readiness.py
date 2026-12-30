from app import main


def test_serverless_runtime_never_claims_shared_storage(monkeypatch, tmp_path):
    monkeypatch.setattr(main.settings, "import_storage_shared", True)
    monkeypatch.setattr(main, "IMPORT_DIR", tmp_path)
    monkeypatch.setenv("VERCEL", "1")
    assert main._shared_import_storage_available() is False


def test_shared_storage_requires_explicit_flag_and_writable_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_URL", raising=False)
    monkeypatch.setattr(main, "IMPORT_DIR", tmp_path)
    monkeypatch.setattr(main.settings, "import_storage_shared", False)
    assert main._shared_import_storage_available() is False

    monkeypatch.setattr(main.settings, "import_storage_shared", True)
    assert main._shared_import_storage_available() is True


def test_shared_storage_rejects_missing_directory(monkeypatch, tmp_path):
    monkeypatch.delenv("VERCEL", raising=False)
    monkeypatch.delenv("VERCEL_URL", raising=False)
    monkeypatch.setattr(main, "IMPORT_DIR", tmp_path / "missing")
    monkeypatch.setattr(main.settings, "import_storage_shared", True)
    assert main._shared_import_storage_available() is False
