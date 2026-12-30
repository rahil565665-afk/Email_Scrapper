import argparse, os, resource, time, platform
from app.db import SessionLocal
from app.ingestion import create_import, process_import
def peak_rss_mb():
    value=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return value/(1024 if platform.system()!="Darwin" else 1024*1024)
def main():
    p=argparse.ArgumentParser(description="Measure import throughput and peak process RSS")
    p.add_argument("csv_path"); p.add_argument("--source",default="synthetic_benchmark"); a=p.parse_args()
    if not os.path.isfile(a.csv_path): raise SystemExit("CSV file does not exist")
    with SessionLocal() as db:
        row=create_import(db,os.path.basename(a.csv_path),"csv",a.source,a.csv_path)
        start=time.monotonic(); result=process_import(db,row.id); elapsed=time.monotonic()-start
    print({**result,"elapsed_seconds":round(elapsed,2),"records_per_second":round(result["processed"]/max(elapsed,.001),2),
           "process_peak_rss_mb":round(peak_rss_mb(),2)})
if __name__=="__main__": main()
