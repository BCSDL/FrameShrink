"""Start the native FrameShrink desktop application."""
import os
import sys
from pathlib import Path
from .ffmpeg_setup import private_bin


def main():
    task_args = list(sys.argv[1:])
    if task_args == ["--query-nvenc"]:
        from .nvenc_caps import report_stdout
        return report_stdout()
    from .components import selected, packages, intact
    # A verified, explicitly installed engine is activated only on restart.
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    override = selected("ffmpeg")
    directories = [str(override)] if override else []
    bundled = base / "bin"
    spec = packages().get("ffmpeg")
    bundle_bad = getattr(sys, "frozen", False) and spec is not None and not intact(bundled, spec)
    invalid = bundle_bad and not override
    if not bundle_bad and bundled.is_dir():
        directories.append(str(bundled))
    installed = private_bin()
    if installed:
        directories.append(str(installed))
    directories.extend(os.get_exec_path())
    if sys.platform == "darwin":
        # Finder starts apps outside the user's login shell.
        directories.extend(("/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"))
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys(directories))
    from PySide6.QtCore import QTimer, QSettings
    from PySide6.QtGui import QFont
    from PySide6.QtWidgets import QApplication
    from compressor.ui import MainWindow

    app = QApplication(sys.argv)
    app.setApplicationName("帧度 FrameShrink")
    app.setOrganizationName("FrameShrink")
    if os.environ.get("FRAMESHRINK_QA_HOME"):
        QSettings.setDefaultFormat(QSettings.Format.IniFormat)
        QSettings.setPath(QSettings.Format.IniFormat, QSettings.Scope.UserScope, os.environ["FRAMESHRINK_QA_HOME"])
    if sys.platform == "win32":
        app.setFont(QFont("Microsoft YaHei UI", 10))
    if task_args == ["--verify-update"]:
        # Installer health check. Do not start any queues or access preferences.
        import subprocess
        if spec and not intact(bundled, spec):
            return 1
        for name in ("ffmpeg", "ffprobe"):
            subprocess.run([base / "bin" / (name + (".exe" if os.name == "nt" else "")), "-version"], capture_output=True,
                           check=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return 0
    if sys.platform == "win32" and getattr(sys, "frozen", False):
        marker = Path(sys.executable).with_name(".frameshrink-installed")
        if marker.is_file():
            import ctypes
            kernel = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel.CreateMutexW.restype = ctypes.c_void_p
            # Hold this handle until process exit, including after the UI closes.
            if not kernel.CreateMutexW(None, False, r"Local\FrameShrink.Installed"):
                raise ctypes.WinError(ctypes.get_last_error())
    if invalid:
        from .component_dialog import offer_repair
        if not offer_repair():
            return 1
        repaired = selected("ffmpeg")
        if not repaired:
            return 1
        os.environ["PATH"] = str(repaired) + os.pathsep + os.environ["PATH"]
    window = MainWindow()
    available = app.primaryScreen().availableGeometry()
    window.resize(min(1270, available.width() - 40), min(930, available.height() - 70))
    window.show()
    files = [str(Path(arg).resolve()) for arg in task_args if not arg.startswith("-") and Path(arg).is_file()]
    if files:
        window.add_files(files)
    if "--smoke" in task_args:
        def capture():
            window.grab().save(str(Path.cwd() / "test-output" / "ui-preview.png"))
            window.close()
        (Path.cwd() / "test-output").mkdir(exist_ok=True)
        QTimer.singleShot(15000, capture)
    if "--bundle-self-test" in task_args:
        import json
        # Invoked only for local QA, never for a normal launch.
        root = Path.cwd() / "test-output"
        root.mkdir(exist_ok=True)
        gpu_check = "--bundle-gpu" in task_args
        parallel_check = '--bundle-parallel' in task_args
        window.device_mode.setCurrentIndex(window.device_mode.findData("auto" if gpu_check else "cpu"))
        if parallel_check:
            window.device_mode.setCurrentIndex(window.device_mode.findData('parallel'))
            window.workers.setValue(2)
        window.mode.setCurrentIndex(window.mode.findData("quality"))
        window.settings.preset = "best" if gpu_check else "fast"
        if gpu_check:
            window.settings.quality = 20
            window.settings.nvenc_split = 'forced'
        if "--bundle-fast" in task_args:
            window.settings.validation_mode = "fast"
        if "--bundle-size" in task_args:
            window.mode.setCurrentIndex(window.mode.findData("size"))
            window.units.setCurrentIndex(window.units.findData(1024**2))
            window.target.setValue(float(task_args[task_args.index("--bundle-size") + 1]))
        if "--bundle-speed" in task_args:
            if "--bundle-size" in task_args:
                window.speed_check.setChecked(True)
            else:
                window.mode.setCurrentIndex(window.mode.findData("speed"))
            window.speed_factor.setText(task_args[task_args.index("--bundle-speed") + 1])
        if "--bundle-orient" in task_args:
            window.mode.setCurrentIndex(window.mode.findData("orient"))
            window.orientation_device.setCurrentIndex(window.orientation_device.findData("auto" if gpu_check else "cpu"))
            angle = int(task_args[task_args.index("--bundle-orient") + 1])
            window.orientation_rotation.setCurrentIndex(window.orientation_rotation.findData(angle))
            for option, widget in (("--bundle-mirror", window.orientation_mirror),
                                   ("--bundle-orient-method", window.orientation_method)):
                if option in task_args:
                    widget.setCurrentIndex(widget.findData(task_args[task_args.index(option) + 1]))
        if "--bundle-resume-seconds" in task_args:
            window.settings.parallel_chunk_seconds = int(task_args[task_args.index("--bundle-resume-seconds") + 1])
            window.resume_check.setChecked(True)
        if '--bundle-split' in task_args:
            window.mode.setCurrentIndex(window.mode.findData('split_both'))
            window.target.setValue(Path(files[0]).stat().st_size * .4 / 1024**2)
            window.split_time_units.setCurrentIndex(window.split_time_units.findData(1))
            window.split_time.setValue(2.5)
        window.output.setText(str(root / "bundle-check"))
        window.output_name.setText("{name}_bundle-check")
        if "--bundle-recover" in task_args:
            window._restore_queue()
        state = {"started": False}
        timer = QTimer(window)
        def tick():
            analyzing = window.analysis_active
            (root / "bundle-state.json").write_text(json.dumps({
                "argv": task_args, "files": window.paths, "infos": list(window.infos),
                "analyzing": bool(analyzing), "busy": window.busy,
                "log": window.log.toPlainText(), "status": window.status.text(),
                "metrics": window.job_metrics, "metrics_label": window.metrics_label.text(),
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            if not window.paths or (not analyzing and not window.analysis_pending and any(p not in window.infos for p in window.paths)):
                timer.stop()
                window.grab().save(str(root / "bundle-preview.png"))
                window.close()
                return
            if not state["started"] and window.paths and not analyzing and not window.analysis_pending:
                if gpu_check and not window.capabilities:
                    return
                state["started"] = True
                if "--bundle-merge" in task_args:
                    from compressor.merge_dialog import MergeDialog
                    timer.stop()
                    dialog = MergeDialog(window, window.paths, window.output.text())
                    dialog.show()
                    dialog.chain.setChecked("--bundle-chain" in task_args)
                    dialog.btn_merge.click()

                    def wait_for_merge():
                        if dialog.worker is not None:
                            QTimer.singleShot(150, wait_for_merge)
                            return
                        (root / "merge-check.txt").write_text(dialog.report_area.toPlainText(), encoding="utf-8")
                        dialog.close()
                        window.close()

                    wait_for_merge()
                    return
                window._start()
            elif state["started"] and not window.busy:
                timer.stop()
                window.grab().save(str(root / "bundle-preview.png"))
                window.close()
        timer.timeout.connect(tick)
        timer.start(200)
    return app.exec()
