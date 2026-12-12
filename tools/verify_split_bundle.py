"""Exercise three-limit controls, stream-copy jobs, report and log in the EXE."""
import json
from pathlib import Path
import subprocess
import sys

from PySide6.QtCore import QSettings

root = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(root))
from compressor import __version__
from compressor.journal import log_directory

source = root / 'test-output' / 'bundle-split-source.mkv'
subprocess.run(['ffmpeg', '-hide_banner', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                'testsrc2=size=160x90:rate=24:duration=8', '-f', 'lavfi', '-i',
                'sine=sample_rate=48000:duration=8', '-c:v', 'libx264', '-g', '24',
                '-keyint_min', '24', '-sc_threshold', '0', '-bf', '2', '-c:a', 'aac', str(source)],
               check=True, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
prefs = QSettings('FrameShrink', '帧度 FrameShrink')
saved = {key: (prefs.contains(key), prefs.value(key)) for key in ('output_dir', 'queue_backup')}
folder = root / 'test-output' / 'bundle-check'
before = set(folder.glob('*/split.report.json'))
try:
    subprocess.run([str(root / 'dist' / __version__ / 'FrameShrink' / 'FrameShrink.exe'),
                    '--bundle-self-test', '--bundle-split', str(source)], cwd=root, timeout=180, check=True)
    reports = set(folder.glob('*/split.report.json')) - before
    assert len(reports) == 1, 'Packaged split did not publish exactly one complete report.'
    report = json.loads(reports.pop().read_text(encoding='utf-8'))
    assert report['operation'] == 'split'
    assert report['checks']['packet_payloads_and_timestamps']
    assert report['checks']['decode_samples'] and not report['checks']['full_decode']
    assert len(report['parts']) >= 3
    for part in report['parts']:
        assert Path(part['path']).is_file()
        assert Path(part['path']).stat().st_size == part['bytes'] < report['settings']['target_bytes']
        assert part['duration_seconds'] <= 2.5
    journal = Path(report['log_path'])
    assert journal.parent == log_directory() and '[成功]' in journal.read_text(encoding='utf-8')
    state = json.loads((root / 'test-output' / 'bundle-state.json').read_text(encoding='utf-8'))
    assert '原码流拆分完成' in state['log']
    print(json.dumps({'packaged_split': 'PASS', 'parts': len(report['parts']), 'checks': report['checks'],
                      'report': report, 'log_path': str(journal)}, ensure_ascii=False))
finally:
    for key, (had, value) in saved.items():
        prefs.setValue(key, value) if had else prefs.remove(key)
    prefs.sync()
