import argparse, csv
def main():
    p=argparse.ArgumentParser(description="Generate a synthetic CSV for scale tests")
    p.add_argument("--rows",type=int,default=100_000); p.add_argument("--output",default="/tmp/law-firms-100k.csv")
    a=p.parse_args()
    with open(a.output,"w",newline="",encoding="utf-8") as f:
        w=csv.writer(f); w.writerow(["firm_name","street_address","city","state","zip_code","phone_number","website","source_name"])
        for i in range(a.rows):
            w.writerow([f"Synthetic Law Firm {i:06d}",f"{i+1} Example Avenue","Dallas","TX",
                        f"{75000+i%999:05d}",f"214555{i%10000:04d}","","synthetic_scale_test"])
    print(f"Wrote {a.rows:,} records to {a.output}")
if __name__=="__main__": main()
