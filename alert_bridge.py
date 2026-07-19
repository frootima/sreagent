"""Forward model alerts into the RCA workflow webhook."""
import argparse, json, time, urllib.request
from pathlib import Path

def main():
    p=argparse.ArgumentParser(); p.add_argument('--input',type=Path,default=Path('data/stream/alerts.jsonl')); p.add_argument('--url',default='http://127.0.0.1:8001/webhooks/alert'); p.add_argument('--poll',type=float,default=1); a=p.parse_args(); offset=0
    while True:
        if a.input.exists():
            with a.input.open(encoding='utf-8') as f:
                f.seek(offset)
                while True:
                    line=f.readline()
                    if not line: break
                    offset=f.tell()
                    try: alert=json.loads(line)
                    except json.JSONDecodeError: continue
                    body=json.dumps({'source':'model','alert':alert}).encode(); req=urllib.request.Request(a.url,data=body,headers={'Content-Type':'application/json'},method='POST')
                    try:
                        with urllib.request.urlopen(req,timeout=10) as r: print(r.read().decode(),flush=True)
                    except Exception as exc: print('workflow unavailable:',exc,flush=True)
        time.sleep(a.poll)
if __name__=='__main__': main()
