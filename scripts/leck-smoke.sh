#!/bin/bash
set -euo pipefail
export LECK_PROGRESS_PLAN=1
export LEAN_PATH=$PWD
export PATH=/opt/goldbach-toolchains/lean-4.36.0/bin:$1/bin:$PATH
export LECK_WORKER=$1/bin/leck-worker
leck --version
printf 'module\n@[expose] public def splitValue : Nat := 7\n' > Split.lean
printf 'import Split\ndef ordinaryValue := splitValue\n' > Ordinary.lean
printf 'import Ordinary\ntheorem probe : ordinaryValue = 7 := rfl\n' > Probe.lean
for m in Split Ordinary Probe;do lean -o "$m.olean" "$m.lean";done
python3 - <<'PY'
from pathlib import Path
import json,hashlib
def binding(n):
 p=Path(n+'.olean').resolve()
 return dict(name=n,path=str(p),sha256=[hashlib.sha256(f.read_bytes()).hexdigest() for f in [p,Path(str(p)+'.server'),Path(str(p)+'.private')] if f.exists()])
Path('manifest.json').write_text(json.dumps(dict(targets=['Probe'],modules=list(map(binding,['Split','Ordinary','Probe'])))))
PY
for value in 7 8;do
 printf 'import Ordinary\nordinaryValue = %s\n' "$value" > input.lean
 cache="$PWD/artifacts-check"
 leck goal input.lean --artifact-dir "$cache" --toolchain-dir /opt/goldbach-toolchains/lean-4.36.0 --search-path "$PWD" --json > "goal-check-$value.json" || { head -c500 "goal-check-$value.json";exit 2; }
 gid=$(python3 -c 'import json,sys;print(json.load(open(sys.argv[1]))["goal_id"])' "goal-check-$value.json")
 leck match --prepared manifest.json --theorem probe --goal-id "$gid" --artifact-dir "$cache" --progress jsonl --json --fresh 2>progress-$value.log > "result-check-$value.json" || true
 python3 - "$value" <<'PY'
import json
import sys
from pathlib import Path
v = sys.argv[1]
d = json.loads(Path(f"result-check-{v}.json").read_text())
expected = ("verified", "matched", True) if v == "7" else ("rejected", "goal_mismatch", False)
if (d.get("outcome"), d.get("code"), d.get("matches_goal")) != expected:
    raise SystemExit(1)
if v == "7" and '"plan_schema":1' not in Path("progress-7.log").read_text():
    raise SystemExit(2)
print(d["code"])
PY
done
