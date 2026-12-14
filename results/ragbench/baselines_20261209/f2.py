import json,sys
def g(v):
    n=len(v);t=sum(v)
    return 0 if n<=1 or t==0 else sum(abs(x-y) for x in v for y in v)/(2*n*t)
def ng(v):
    r=sum(v);c=len(v);b,m=divmod(r,c)
    lo=g([b]*(c-m)+[b+1]*m);hi=g([r]+[0]*(c-1))
    return 0 if hi-lo<=0 else (g(v)-lo)/(hi-lo)
for f in sys.argv[1:]:
    for s in json.load(open(f)):
        a=s["microservice_allocation"];C=["cluster1","cluster2edge","cluster3edge"]
        v=[ng([a[m].get(c,0) for c in C]) for m in a]
        print(s["solution_id"],round(sum(v)/len(v),2),sum(sum(x.values()) for x in a.values()))
