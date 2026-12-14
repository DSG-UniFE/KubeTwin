import csv, json, sys, collections
from pathlib import Path
Q={"p50":.5,"p90":.9,"p95":.95,"p99":.99}
def stats(v):
    s=sorted(v);n=len(s);o={"mean":sum(s)/n}
    o.update({k:s[min(int(n*q),n-1)] for k,q in Q.items()});return o
NODE={"edrudi-k3s-master":"C1","cluster2":"C2","cluster3":"C3"}
LBL={"47":"A","36":"B","24":"C"}
rows=[]
for base,strat in [(sys.argv[1],"default"),(sys.argv[2],"topology"),(sys.argv[3],"optimuum")]:
    for d in sorted(Path(base).glob("*/solution_*")):
        run=json.loads((d/"run_4RPS.json").read_text())
        lat=[];bad=0
        for r in csv.DictReader(open(d/"client_4RPS.csv")):
            if r["status"]=="200": lat.append(float(r["latency_ms"]))
            else: bad+=1
        st=stats(lat)
        cnt=collections.Counter((p["service"],NODE.get(p["node"],p["node"])) for p in run["pods"])
        tot=collections.Counter(NODE.get(p["node"],p["node"]) for p in run["pods"])
        cpu=json.loads((d/"cpu_4RPS.json").read_text())
        thr=sum(p.get("nr_throttled",0) for p in cpu["pods"].values())
        sol=d.name.split("_")[1]
        rows.append(dict(strat=strat,rep=d.parent.name,sol=LBL[sol]+sol,n=len(lat),bad=bad,err=run["errors_window"],
          rps=round(run["achieved_rps"],2),traces=run["traces_window"],pods="/".join(str(tot[c]) for c in("C1","C2","C3")),
          thr=thr,**{k:round(v) for k,v in st.items()},
          llm="/".join(str(cnt[("llm-generate",c)]) for c in("C1","C2","C3")),
          gw="/".join(str(cnt[("gateway",c)]) for c in("C1","C2","C3")),
          guard=[c for (s,c) in cnt if s=="guardrail"]))
w=csv.DictWriter(sys.stdout,fieldnames=rows[0].keys(),delimiter="\t");w.writeheader();w.writerows(rows)
