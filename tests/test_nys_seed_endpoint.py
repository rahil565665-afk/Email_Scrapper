import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app import main
from app.models import CrawlJob, SourceImport


def test_new_york_seed_endpoint_queues_download_job(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_require_import_pipeline", lambda _db: None)
    monkeypatch.setattr(main, "IMPORT_DIR", tmp_path)

    result = main.start_new_york_public_data_import(db_session)

    assert result["status"] == "downloading"
    assert result["dataset"] == "NYS Attorney Registrations"
    source = db_session.get(SourceImport, result["import_id"])
    assert source is not None
    assert source.source_name == "nys_attorney_registrations"
    assert source.file_path.startswith(tmp_path.as_posix())

    job = db_session.scalar(
        select(CrawlJob).where(
            CrawlJob.source_import_id == source.id,
            CrawlJob.job_type == "nys_download",
        )
    )
    assert job is not None
    assert job.status == "queued"


def test_new_york_seed_endpoint_prevents_duplicate_active_import(db_session, monkeypatch, tmp_path):
    monkeypatch.setattr(main, "_require_import_pipeline", lambda _db: None)
    monkeypatch.setattr(main, "IMPORT_DIR", tmp_path)
    db_session.add(
        SourceImport(
            source_name="nys_attorney_registrations",
            file_name="active.csv",
            file_path=(tmp_path / "active.csv").as_posix(),
            file_format="csv",
            status="downloading",
        )
    )
    db_session.commit()

    with pytest.raises(HTTPException) as exc:
        main.start_new_york_public_data_import(db_session)
    assert exc.value.status_code == 409
