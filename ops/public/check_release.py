"""Fail-closed shape check for a reviewed public readiness manifest. Never deploys."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re


GATES=("browser","isolation","retention","restore","mixed_load",
       "operator_freeze","emergency_unroute","trusted_ingress","mobile","approval")


def blockers(value, *, hostname="transcribe.r3dth3ging3rlabs.com"):
    if not isinstance(value,dict):
        return ["invalid_manifest"]
    problems=[]
    if value.get("hostname")!=hostname:
        problems.append("hostname")
    candidate,qualified=value.get("candidate_sha"),value.get("qualified_sha")
    if not isinstance(candidate,str) or not re.fullmatch(r"[0-9a-f]{64}",candidate) or candidate!=qualified:
        problems.append("artifact_mismatch")
    stamp=value.get("qualification_completed_utc")
    try:
        if not isinstance(stamp,str) or not stamp.endswith("Z"):
            raise ValueError
        when=datetime.fromisoformat(stamp)
        if when>datetime.now(timezone.utc):
            raise ValueError
    except ValueError:
        problems.append("qualification_time")
    if not isinstance(value.get("gpu_profile"),str) or not value["gpu_profile"].strip():
        problems.append("gpu_profile")
    for key,minimum,error in (("mixed_soak_minutes",60,"mixed_soak"),
                              ("mixed_repeats",3,"mixed_repeats"),
                              ("p95_observation_count",20,"sampling")):
        if type(value.get(key)) is not int or value[key]<minimum:
            problems.append(error)
    gates=value.get("gates")
    if not isinstance(gates,dict):
        gates={}
    problems.extend("gate_"+key for key in GATES if gates.get(key) is not True)
    return problems


def main():
    parser=argparse.ArgumentParser()
    parser.add_argument("manifest",type=Path)
    args=parser.parse_args()
    try:
        if args.manifest.stat().st_size>32768:
            raise ValueError
        source=json.loads(args.manifest.read_text(encoding="utf-8"))
        problems=blockers(source)
    except (OSError,ValueError,RecursionError):
        problems=["unreadable_manifest"]
    print(json.dumps({"state":"blocked" if problems else "manifest_complete",
                      "problems":problems,"note":"Shape only. Verify evidence and operator sign-off."}))
    return 1 if problems else 0


if __name__=="__main__":
    raise SystemExit(main())