import csv
from app.ingestion import create_import,process_import
from app.models import Firm,CrawlJob,SourceRecord
from app.jobs import claim_next_job,complete_job
def test_csv_import_deduplicates_within_file(tmp_path,db_session):
    path=tmp_path/"firms.csv"
    with path.open("w",newline="") as f:
        w=csv.writer(f); w.writerow(["firm_name","street_address","city","state","website"])
        w.writerow(["Acme Legal, PLLC","10 Main St","Dallas","TX","https://acmelegal.com"])
        w.writerow(["ACME LEGAL PLLC","10 Main Street","Dallas","TX","https://acmelegal.com"])
    item=create_import(db_session,path.name,"csv","test",str(path))
    result=process_import(db_session,item.id)
    assert result["processed"]==2
    assert db_session.query(Firm).count()==1
    assert db_session.query(SourceRecord).count()==2
    assert db_session.query(CrawlJob).filter_by(job_type="crawl").count()==1
def test_worker_claims_one_job(db_session):
    from app.models import CrawlJob
    db_session.add(CrawlJob(dedupe_key="manual:test",job_type="discover",status="queued"))
    db_session.commit()
    job=claim_next_job(db_session,"worker-a")
    assert job and job.worker_id=="worker-a" and job.status=="running"
    complete_job(db_session,job.id,"worker-a")
    assert db_session.get(CrawlJob,job.id).status=="completed"



def test_json_importer_accepts_pretty_printed_single_object(tmp_path):
    from app.ingestion import iter_dataset

    path = tmp_path / "single.json"
    path.write_text(
        '{\n  "firm_name": "Example Legal Group",\n  "city": "New York",\n  "state": "NY"\n}',
        encoding="utf-8",
    )

    rows = list(iter_dataset(path, "json"))

    assert len(rows) == 1
    assert rows[0]["firm_name"] == "Example Legal Group"
    assert rows[0]["city"] == "New York"


def test_json_importer_accepts_whitespace_prefixed_array(tmp_path):
    from app.ingestion import iter_dataset

    path = tmp_path / "array.json"
    path.write_text(
        ' \n [\n  {"firm_name": "First Legal Group"},\n  {"firm_name": "Second Legal Group"}\n ]',
        encoding="utf-8",
    )

    rows = list(iter_dataset(path, "json"))

    assert [row["firm_name"] for row in rows] == ["First Legal Group", "Second Legal Group"]


def test_json_importer_accepts_json_lines(tmp_path):
    from app.ingestion import iter_dataset

    path = tmp_path / "records.jsonl"
    path.write_text(
        '{"firm_name":"First Legal Group"}\n{"firm_name":"Second Legal Group"}\n',
        encoding="utf-8",
    )

    rows = list(iter_dataset(path, "json"))

    assert [row["firm_name"] for row in rows] == ["First Legal Group", "Second Legal Group"]
