"""Real HDR fixture: verify chunk scheduling and strict maximum-size delivery."""
import json
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from compressor.engine import run_job
from compressor.media import probe
from compressor.planner import Settings, build_plan

source = Path(sys.argv[1]).resolve()
root = Path(__file__).resolve().parents[1] / 'test-output'
out = root / f'v016-parallel-size-{time.time_ns()}.mkv'
limit = 12 * 1024**2
info = probe(source)
result = run_job(build_plan(info, Settings(target_bytes=limit, acceleration='parallel', workers=2,
        parallel_chunk_seconds=2, preset='best', validation_mode='full')), str(out))
report = json.loads(Path(result['report_path']).read_text(encoding='utf-8'))
assert result['size'] < limit and report['frames_verified'] == info.packet_counts[info.video['index']]
assert len(report['parallel_devices']) == 2 and report['checks']['properties']
assert report['checks']['timestamps'] and report['checks']['full_decode']
assert report['attempts'][0]['command']['index_reused']
summary = {'bytes': result['size'], 'target_bytes': limit, 'attempts': len(report['attempts']),
           'frames': report['frames_verified'], 'checks': report['checks'],
           'segment_bitrates': report['attempts'][0]['command']['segment_bitrates'],
           'publication': report['publication'], 'report': result['report_path']}
(root / 'v016-parallel-size-summary.json').write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding='utf-8')
print(json.dumps(summary, ensure_ascii=False))
