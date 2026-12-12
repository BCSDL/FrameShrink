"""Collect an offline ExportBench session over ADB and independently audit each saved movie."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import statistics
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from verify_device_export import adb_path, audit


def fields(line):
    return dict(re.findall(r"([a-z_]+)=([^\s]+)", line))


def read_telemetry(adb, remote):
    p = subprocess.run([*adb, "exec-out", "cat", remote + "/events.jsonl"], capture_output=True)
    if p.returncode:
        return []
    # Last record can be in flight during the read. A malformed *completed* record is an error.
    return [json.loads(row) for row in p.stdout.splitlines(keepends=True) if row.endswith(b"\n")]


def summarize(events, logs, trial, limit):
    begin = next(e for e in events if e["event"] == "begin" and e["trial"] == trial)
    end = next(e for e in events if e["event"] == "end" and e["trial"] == trial)
    # Bound using explicit trial markers. Device-wall-clock times survive ADB detachment.
    start_index = next(i for i, line in enumerate(logs) if f"begin trial={trial} " in line)
    end_index = next(i for i, line in enumerate(logs[start_index:], start_index) if f"end trial={trial} " in line)
    job = logs[start_index:end_index+1]
    rounds = [fields(line) for line in job if "round_result attempt=" in line]
    plan = fields(next(line for line in job if "npu_plan backend=" in line))
    finished = next(line for line in job if "verified bytes=" in line)
    samples = [e for e in events if e.get("trial")==trial and e["event"] in ("begin","sample","end")]
    if not rounds or "系统标记为硬件" not in finished or any(s["screen_on"] for s in samples):
        raise ValueError("Missing round result, hardware confirmation, or locked-screen comparison")
    mode = begin["mode"]
    backend = plan["backend"]
    if ((mode == "on" and backend != "ipuadaptor") or (mode == "off" and backend != "off")
            or (mode == "cpu" and "cpu" not in backend)):
        raise ValueError(f"{mode} trial used unexpected backend {backend}")
    if any(int(r["attempt"])!=i for i,r in enumerate(rounds,1)):
        raise ValueError("Missing or repeated full encode attempt in log")
    data = dict(mode=mode, trial=trial, backend=backend, plan=plan,
                sample_window=[fields(line) for line in job if "sample_window " in line],
                rounds=rounds, total_ms=int(fields(finished)["total_ms"]),
                elapsed_ui_ms=end["elapsed_ms"], first_bytes=int(rounds[0]["bytes"]),
                first_below=int(rounds[0]["bytes"])<limit, final_bytes=int(fields(finished)["bytes"]),
                temp_begin_c=begin["temp_dc"]/10, temp_end_c=end["temp_dc"]/10,
                battery_pct=[begin["level"],end["level"]], plugged_states=sorted(set(s["plugged"] for s in samples)),
                charge_counter_range_uah=[min(s["charge_uah"] for s in samples),max(s["charge_uah"] for s in samples)],
                energy_counter_range_nwh=[min(s["energy_nwh"] for s in samples),max(s["energy_nwh"] for s in samples)])
    # While plugged in, current at the battery excludes current delivered directly
    # to the phone. It cannot be converted into the export's energy consumption.
    data["energy_mwh"] = None
    data["energy_reason"] = ("external_power" if any(s["plugged"] for s in samples)
                             else "no_validated_device_energy_meter")
    return data


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--session", required=True)
    p.add_argument("--serial", required=True)
    p.add_argument("--pid", type=int, required=True, help="PID of the instrumented app on this boot.")
    p.add_argument("--runs", type=int, default=6)
    p.add_argument("--cap", type=int, default=55)
    args = p.parse_args()
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,48}",args.session): p.error("Invalid session")
    dest=args.output
    dest.mkdir(parents=True,exist_ok=True)
    adb=[adb_path(),"-s",args.serial]
    remote="/sdcard/Android/data/org.frameshrink.systemcodec.bench/files/"+args.session
    log_path=dest/"export.log"
    stored=log_path.read_text(encoding="utf8").splitlines() if log_path.exists() else []
    seen=set(stored)
    deadline=time.monotonic()+4200
    completed={}
    while time.monotonic()<deadline:
        proc=subprocess.run([*adb,"logcat",f"--pid={args.pid}","-d","-v","epoch","-s","FrameShrinkBench:I","FrameShrinkExport:I"],capture_output=True)
        for line in proc.stdout.decode("utf8",errors="replace").splitlines():
            if line not in seen and ("FrameShrinkBench:" in line or "FrameShrinkExport:" in line):
                stored.append(line); seen.add(line)
        events=read_telemetry(adb,remote)
        if not events:
            time.sleep(6); continue
        for event in events:
            if event.get("event")=="trace" and event["line"] not in seen:
                stored.append(event["line"]); seen.add(event["line"])
        # Offline snapshots can contain earlier markers than the current (wrapped)
        # logcat buffer. Epoch times place them back in export order.
        stored.sort(key=lambda line: float(line.split()[0]))
        log_path.write_text("\n".join(stored)+"\n",encoding="utf8")
        (dest/"battery.json").write_text(json.dumps(events,ensure_ascii=False),encoding="utf8")
        if events[-1]["event"]=="error": raise RuntimeError(events[-1])
        for end in [e for e in events if e["event"]=="end" and e["trial"] not in completed
                    and any(f"end trial={e['trial']} " in line for line in stored)]:
            trial=end["trial"]
            row=summarize(events,stored,trial,args.cap*1048576)
            path=dest/f"out-{trial}.mp4"
            # The app saves the verified file immediately after the end marker.
            check=subprocess.run([*adb,"shell","stat","-c","%s",f"{remote}/{path.name}"],capture_output=True)
            if check.returncode or check.stdout.strip()!=str(row["final_bytes"]).encode(): continue
            if not path.exists() or path.stat().st_size!=row["final_bytes"]:
                subprocess.run([*adb,"pull",f"{remote}/{path.name}",str(path)],check=True)
            row["validation"]=audit(args.source,path,args.cap*1048576)
            completed[trial]=row
            (dest/"trials.json").write_text(json.dumps(list(completed.values()),ensure_ascii=False,indent=2),encoding="utf8")
            print(f"Trial {trial}: {row['mode']} first={row['first_bytes']} final={row['final_bytes']} time={row['total_ms']} ms",flush=True)
        if events[-1]["event"]=="complete" and len(completed)==args.runs:
            break
        time.sleep(5)
    else: raise TimeoutError("Benchmark not complete; all saved evidence remains on the phone and host.")
    with args.source.open("rb") as f: source_hash=hashlib.file_digest(f,"sha256").hexdigest()
    fixture_hash=subprocess.check_output([*adb,"shell","sha256sum",remote+"/source.mp4"],text=True).split()[0]
    if fixture_hash!=source_hash:
        raise ValueError("The supplied source differs from the actual fixture on the phone")
    summary={"source_sha256":source_hash,"cap_bytes":args.cap*1048576,"order":[completed[i]["mode"] for i in sorted(completed)],"modes":{}}
    for mode in dict.fromkeys(summary["order"]):
        group=[r for r in completed.values() if r["mode"]==mode]
        summary["modes"][mode]={"first_hits":sum(r["first_below"] for r in group),"runs":len(group),
                                "mean_ms":statistics.mean(r["total_ms"] for r in group),"energy_mwh":None}
    (dest/"summary.json").write_text(json.dumps(summary,indent=2),encoding="utf8")


if __name__=="__main__":
    main()
