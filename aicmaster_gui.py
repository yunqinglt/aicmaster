"""PyQt6 front end for D125 and D211 USB upgrade and image tools."""
import argparse
from datetime import datetime
from pathlib import Path
import sys
import threading

from PyQt6.QtCore import QThread, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QFont, QFontDatabase
from PyQt6.QtWidgets import (QApplication, QComboBox, QFileDialog, QFormLayout, QHBoxLayout,
    QHeaderView, QLabel, QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit, QProgressBar,
    QPushButton, QTabWidget, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from aicmaster_card import export_card
from aicmaster import NorSession, PROFILE_BY_ROM, apply_plan, erase_plan, plan_flash
from aicmaster_image import inspect_image
from aicmaster_backup import Cancelled
from aicmaster_usb import find_devices, get_backend, identity


class Worker(QThread):
    message = pyqtSignal(str)
    progress = pyqtSignal(object, object)
    result = pyqtSignal(object)
    failure = pyqtSignal(str)

    def __init__(self, action, options, parent=None):
        super().__init__(parent)
        self.action = action
        self.options = options
        self.cancel = threading.Event()

    def run(self):
        session = None
        try:
            action, options = self.action, self.options
            if action == "scan":
                result = [identity(device) for device in find_devices(get_backend())]
            elif action in {"inspect", "card"}:
                def check_cancel():
                    if self.cancel.is_set():
                        raise Cancelled("已取消镜像操作")

                if action == "inspect":
                    result = inspect_image(options["image"], check_cancel, self.progress.emit)
                else:
                    result = export_card(**options, check_cancel=check_cancel, progress=self.progress.emit)
            elif action == "plan":
                result = plan_flash(**options)
            else:
                session = NorSession(options["port"], writable=action == "write",
                                     notify=self.message.emit, cancel=self.cancel)
                if action == "info":
                    result = session.open()
                elif action == "probe":
                    result = session.prepare()
                elif action == "reset":
                    result = session.reset(uid=options["uid"])
                elif action == "write":
                    result = apply_plan(session, options["plan"], uid=options["uid"], progress=self.progress.emit)
                else:
                    result = session.backup(0, options["output"], options["offset"], options["length"],
                                            options["verify"], self.progress.emit)
            self.result.emit(result)
        except Exception as exc:
            self.failure.emit(str(exc))
        finally:
            if session:
                session.close()


class MainWindow(QMainWindow):
    def __init__(self, auto_scan=True):
        super().__init__()
        self.setWindowTitle("AIC Master")
        self.resize(1020, 770)
        self.setMinimumSize(810, 680)
        self.worker = None
        self.hardware = None
        self.plan = None
        self.closing = False

        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        layout.setContentsMargins(22, 17, 22, 16)
        layout.setSpacing(10)
        title = QLabel("AIC Master")
        title.setObjectName("title")
        layout.addWidget(title)

        connection = QHBoxLayout()
        connection.addWidget(QLabel("USB 设备"))
        self.ports = QComboBox()
        self.ports.setPlaceholderText("未发现 ArtInChip USB 设备")
        connection.addWidget(self.ports, 1)
        self.refresh = self.button("刷新", lambda: self.run_job("scan"), connection)
        self.identify = self.button("读取 BootROM", lambda: self.device_job("info"), connection)
        self.probe = self.button("识别 Flash", lambda: self.device_job("probe"), connection)
        self.reboot = self.button("立即复位", self.reset_board, connection)
        layout.addLayout(connection)
        self.hardware_label = QLabel("D125 / D211")
        self.hardware_label.setTextFormat(Qt.TextFormat.PlainText)
        self.hardware_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.hardware_label.setWordWrap(True)
        layout.addWidget(self.hardware_label)
        self.ports.currentIndexChanged.connect(self.reset_device)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs, 1)
        self.make_image_tab()
        self.make_backup_tab()
        self.make_erase_tab()
        self.make_card_tab()

        progress = QHBoxLayout()
        self.status = QLabel("就绪")
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        progress.addWidget(self.status, 1)
        self.stop = self.button("停止", self.request_stop, progress)
        self.button("保存日志", self.save_log, progress)
        layout.addLayout(progress)
        self.progress = QProgressBar()
        layout.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumBlockCount(1000)
        self.log.setFixedHeight(96)
        layout.addWidget(self.log)

        self.timer = QTimer(self, interval=2500)
        self.timer.timeout.connect(self.poll)
        self.update_controls()
        if auto_scan:
            self.timer.start()
            QTimer.singleShot(100, self.poll)

    @staticmethod
    def button(label, handler, row):
        button = QPushButton(label)
        button.clicked.connect(handler)
        row.addWidget(button)
        return button

    def page(self, title):
        widget = QWidget()
        self.tabs.addTab(widget, title)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(14, 12, 14, 12)
        form = QFormLayout()
        layout.addLayout(form)
        return layout, form

    def path_field(self, form, label, pattern, save=False):
        row = QHBoxLayout()
        path = QLineEdit()
        row.addWidget(path, 1)

        def choose():
            dialog = QFileDialog.getSaveFileName if save else QFileDialog.getOpenFileName
            filename, _ = dialog(self, label, path.text(), pattern)
            if filename:
                path.setText(filename)

        self.button("浏览…", choose, row)
        form.addRow(label, row)
        return path

    def make_image_tab(self):
        layout, form = self.page("镜像与烧录")
        self.image = self.path_field(form, "镜像文件", "固件镜像 (*.img *.bin);;所有文件 (*)")
        self.layout_file = self.path_field(form, "板级分区表", "JSON 分区表 (*.json)")
        self.layout_file.setPlaceholderText("留空从 .img 的 ENV 获取 MTD 布局")
        self.image_offset = QLineEdit("0x0")
        self.partitions = QLineEdit()
        self.partitions.setPlaceholderText("逗号分隔，留空写入全部目标分区")
        form.addRow("原始 .bin 偏移", self.image_offset)
        form.addRow("指定分区", self.partitions)

        self.image_info = QLabel("选择 .img 后可查看镜像信息和校验结果。")
        self.image_info.setTextFormat(Qt.TextFormat.PlainText)
        self.image_info.setWordWrap(True)
        layout.addWidget(self.image_info)
        self.components = QTableWidget(0, 4)
        self.components.setHorizontalHeaderLabels(["组件", "目标分区", "字节数", "CRC32"])
        self.components.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        self.components.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.components.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        self.components.verticalHeader().hide()
        layout.addWidget(self.components, 1)
        row = QHBoxLayout()
        self.inspect = self.button("校验镜像", self.inspect_image, row)
        self.plan_button = self.button("生成烧录计划", self.plan_image, row)
        self.write = self.button("执行烧录…", self.confirm_image, row)
        self.write.setObjectName("primary")
        row.addStretch()
        layout.addLayout(row)
        for field in (self.image, self.layout_file, self.image_offset, self.partitions):
            field.textChanged.connect(self.reset_plan)
        self.image.textChanged.connect(self.clear_image_info)

    def make_backup_tab(self):
        layout, form = self.page("回读备份")
        self.output = self.path_field(form, "输出文件", "Flash 备份 (*.bin)", save=True)
        self.backup_offset = QLineEdit("0x0")
        self.backup_length = QLineEdit()
        self.backup_length.setPlaceholderText("留空读取到 Flash 末尾")
        self.verify = QComboBox()
        self.verify.addItem("完整复读", "full")
        self.verify.addItem("抽样复读", "samples")
        form.addRow("起始地址", self.backup_offset)
        form.addRow("长度（字节）", self.backup_length)
        form.addRow("校验方式", self.verify)
        row = QHBoxLayout()
        self.backup = self.button("开始备份", self.backup_flash, row)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()

    def make_erase_tab(self):
        layout, form = self.page("数据擦除")
        self.erase_offset = QLineEdit("0x0")
        self.erase_length = QLineEdit()
        form.addRow("起始地址", self.erase_offset)
        form.addRow("长度（字节）", self.erase_length)
        row = QHBoxLayout()
        self.erase = self.button("擦除指定范围…", self.confirm_erase, row)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()

    def make_card_tab(self):
        layout, form = self.page("SD 卡镜像")
        self.card_source = self.path_field(form, "MMC 升级包", "AIC.FW 升级包 (*.img)")
        self.card_layout = self.path_field(form, "板级分区表", "JSON 分区表 (*.json)")
        self.card_output = self.path_field(form, "输出 GPT 镜像", "磁盘镜像 (*.img)", save=True)
        row = QHBoxLayout()
        self.button("导出 GPT 镜像", self.make_card_image, row)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()

    def make_card_image(self):
        paths = [field.text().strip() for field in (self.card_source, self.card_layout, self.card_output)]
        if not all(paths):
            self.failed("请选择 MMC 升级包、板级分区表和输出文件")
            return
        self.run_job("card", image_path=paths[0], layout_path=paths[1], output=paths[2])

    def clear_image_info(self):
        self.image_info.setText("选择 .img 后可查看镜像信息和校验结果。")
        self.components.setRowCount(0)

    def reset_plan(self):
        self.plan = None
        self.update_controls()

    def reset_device(self):
        self.hardware = None
        self.hardware_label.setText("读取 BootROM 可显示芯片、启动阶段和设备 UID。")
        self.reset_plan()

    @property
    def profile(self):
        if not self.hardware or self.hardware.get("security_flags") != 0:
            return None
        return PROFILE_BY_ROM.get(self.hardware.get("build_date"))

    def update_controls(self):
        # Text signals can be emitted during construction.
        if not hasattr(self, "stop"):
            return
        idle = self.worker is None
        selected = self.ports.currentData() is not None
        self.refresh.setEnabled(idle)
        self.ports.setEnabled(idle)
        self.identify.setEnabled(idle and selected)
        self.tabs.setEnabled(idle)
        self.probe.setEnabled(idle and selected)
        self.reboot.setEnabled(idle and selected and self.profile is not None)
        self.inspect.setEnabled(bool(self.image.text().strip()))
        self.backup.setEnabled(self.profile is not None)
        self.plan_button.setEnabled(self.profile is not None and bool(self.image.text().strip()))
        self.write.setEnabled(self.plan is not None)
        self.erase.setEnabled(self.profile is not None)
        self.stop.setEnabled(not idle and self.worker.action in {"backup", "write", "inspect", "card"})

    def poll(self):
        if not self.worker:
            self.run_job("scan", quiet=True)

    def device_job(self, action):
        self.run_job(action, port=self.ports.currentData())

    def reset_board(self):
        if self.worker or self.profile is None:
            return
        port, uid = self.ports.currentData(), self.hardware["chip_uid"]
        self.reset_device()
        self.run_job("reset", port=port, uid=uid)

    def append(self, message):
        self.log.appendPlainText(f"{datetime.now():%H:%M:%S}  {message}")

    def run_job(self, action, quiet=False, **options):
        if self.worker:
            return
        if not quiet:
            self.progress.setRange(0, 0)
            self.progress.setFormat("正在准备…")
            self.status.setText("正在处理…")
        worker = Worker(action, options, self)
        self.worker = worker
        worker.message.connect(self.append)
        worker.progress.connect(self.update_progress)
        worker.result.connect(lambda result: self.completed(action, result, quiet))
        worker.failure.connect(lambda message: self.failed(message, quiet))
        worker.finished.connect(self.finished)
        if not quiet:
            self.update_controls()
        worker.start()

    def update_progress(self, done, total):
        if total:
            unit = "扇区" if self.worker and self.worker.action == "write" else "字节"
            self.progress.setRange(0, 100)
            self.progress.setFormat(f"%p%  ·  {done:,} / {total:,} {unit}")
            self.progress.setValue(done * 100 // total)

    def completed(self, action, result, quiet):
        if not quiet and self.progress.maximum() == 0:
            self.progress.setRange(0, 100)
            self.progress.setFormat("%p%")
            self.progress.setValue(100)
        if action == "scan":
            current = self.ports.currentData()
            devices = {item["port_path"]: f"{item['vid']}:{item['pid']}  ·  {item['port_path']}"
                       for item in result if item["ports"]}
            if list(devices) != [self.ports.itemData(i) for i in range(self.ports.count())]:
                self.ports.blockSignals(True)
                self.ports.clear()
                for port, label in devices.items():
                    self.ports.addItem(label, port)
                index = self.ports.findData(current)
                self.ports.setCurrentIndex(max(0, index) if devices else -1)
                self.ports.blockSignals(False)
                if self.ports.currentData() != current:
                    self.reset_device()
            if not quiet:
                self.status.setText(f"发现 {len(devices)} 个 USB 设备")
            return

        if action in {"info", "probe"}:
            info = result if action == "info" else result["hwinfo"]
            self.hardware = info
            self.plan = None
            label = (f"{result.get('soc') or '未知芯片'}  ·  {info['stage_name']}  ·  "
                     f"ROM {info.get('build_date', '—')}  ·  UID {info.get('chip_uid', '—')}")
            if action == "probe":
                flash = result["devices"][0]
                label += f"\n{flash['interface']}  ·  JEDEC {flash['jedec_id'].upper()}  ·  {flash['size_bytes'] >> 20} MiB"
            self.hardware_label.setText(label)
            message = "设备信息已读取" if action == "info" else "Flash 已识别"
        elif action == "inspect":
            self.image_info.setText(f"{result.platform}  ·  {result.product}  ·  {result.version}  ·  {result.media}")
            self.components.setRowCount(len(result.components))
            for row, component in enumerate(result.components):
                for column, value in enumerate((component.name, component.partitions, f"{component.size:,}",
                                                 f"{component.crc32:08x}")):
                    self.components.setItem(row, column, QTableWidgetItem(value))
            message = f"已校验 {len(result.components)} 个组件"
        elif action == "plan":
            self.plan = result
            ranges = "\n".join(f"{part.label}  {part.offset:#010x}–{part.offset + len(part.data) - 1:#010x}"
                               for part in result.segments)
            message = f"烧录计划包含 {len(result.segments)} 个区段\n{ranges}"
        elif action == "backup":
            message = f"备份完成\n{result['file']}\nSHA-256 {result['sha256']}"
        elif action == "card":
            message = f"GPT 镜像已导出，复读核对 {result['verified_components']} 个组件\n{result['file']}"
        elif action == "reset":
            if result["result"] == "reset_confirmed":
                message = "复位已确认，设备已重新进入 BootROM"
            elif result["left_bootrom_usb"]:
                message = "设备已离开 BootROM USB，启动结果待确认"
                if result["exec_payload_accepted"]:
                    message += "\nBootROM 已接收复位命令。"
            else:
                message = "复位结果未确认，未观察到设备重新枚举"
        else:
            self.plan = None
            message = f"操作完成，复读核对 {result['verified_sectors']} 个扇区"
        self.status.setText(message.splitlines()[0])
        self.append(message)

    def failed(self, message, quiet=False):
        if not quiet:
            if self.progress.maximum() == 0:
                self.progress.setRange(0, 100)
                self.progress.setFormat("未完成")
                self.progress.setValue(0)
            else:
                self.progress.setFormat("%p%  ·  未完成")
            self.status.setText("操作未完成")
            self.append(message)

    def finished(self):
        worker, self.worker = self.worker, None
        worker.deleteLater()
        self.update_controls()
        if self.closing:
            self.close()

    def inspect_image(self):
        self.clear_image_info()
        self.run_job("inspect", image=self.image.text().strip())

    def plan_image(self):
        self.plan = None
        try:
            self.run_job("plan", profile=self.profile, path=self.image.text().strip(),
                         offset=int(self.image_offset.text(), 0), layout=self.layout_file.text().strip() or None,
                         partitions=[p.strip() for p in self.partitions.text().split(",") if p.strip()])
        except ValueError:
            self.failed("请输入有效的原始镜像偏移")
            self.update_controls()

    def backup_flash(self):
        try:
            output = self.output.text().strip()
            if not output:
                raise ValueError("请选择备份文件")
            length = self.backup_length.text().strip()
            self.run_job("backup", port=self.ports.currentData(), output=output, offset=int(self.backup_offset.text(), 0),
                         length=int(length, 0) if length else None, verify=self.verify.currentData())
        except ValueError as exc:
            self.failed(str(exc))

    def confirm_image(self):
        if self.plan:
            self.confirm_write(self.plan, "执行烧录")

    def confirm_erase(self):
        try:
            plan = erase_plan(self.profile, int(self.erase_offset.text(), 0), int(self.erase_length.text(), 0))
        except (RuntimeError, ValueError) as exc:
            self.failed(str(exc))
            return
        self.confirm_write(plan, "擦除 Flash")

    def confirm_write(self, plan, title):
        if self.worker or not self.profile:
            return
        uid = self.hardware["chip_uid"]
        port = self.ports.currentData()
        lines = [f"{part.label}    {part.offset:#010x}–{part.offset + len(part.data) - 1:#010x}"
                 for part in plan.segments]
        dialog = QMessageBox(self)
        dialog.setWindowTitle(title)
        dialog.setTextFormat(Qt.TextFormat.PlainText)
        dialog.setText(f"{title}将更改 {plan.profile.soc} 的 Flash。\nUSB {port}  ·  UID {uid}")
        dialog.setInformativeText(f"将修改 {len(lines)} 个区段。展开详细信息查看地址范围。")
        dialog.setDetailedText("\n".join(lines))
        dialog.setStandardButtons(QMessageBox.StandardButton.Ok | QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(QMessageBox.StandardButton.Cancel)
        self.timer.stop()
        accepted = dialog.exec() == int(QMessageBox.StandardButton.Ok)
        if accepted:
            self.run_job("write", port=port, plan=plan, uid=uid)
        self.timer.start()

    def save_log(self):
        path, _ = QFileDialog.getSaveFileName(self, "保存运行日志", "aicmaster.log", "日志 (*.log)")
        if path:
            try:
                Path(path).write_text(self.log.toPlainText() + "\n", encoding="utf-8")
            except OSError as exc:
                self.failed(str(exc))

    def request_stop(self):
        if self.worker:
            self.worker.cancel.set()
            self.status.setText("正在停止，等待当前操作返回…")
            self.stop.setEnabled(False)

    def closeEvent(self, event):
        self.timer.stop()
        if self.worker:
            self.closing = True
            self.request_stop()
            event.ignore()
        else:
            event.accept()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke-test", type=Path)
    args = parser.parse_args(argv)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("AIC Master")
    if args.smoke_test:
        font = Path("C:/Windows/Fonts/msyh.ttc")
        if font.is_file():
            QFontDatabase.addApplicationFont(str(font))
    app.setFont(QFont("Microsoft YaHei UI", 10))
    app.setStyleSheet("""
        QMainWindow { background: #f1f5f4; }
        QWidget { color: #152f2b; }
        QLabel#title { font-size: 28px; font-weight: 700; }
        QLineEdit, QComboBox, QPlainTextEdit, QTableWidget, QTabWidget::pane {
            background: white; border: 1px solid #c7d5d1; border-radius: 4px; }
        QLineEdit, QComboBox { padding: 5px 8px; min-height: 22px; }
        QHeaderView::section { background: #e3edea; border: 0; padding: 6px; }
        QPushButton { padding: 7px 12px; border: 1px solid #aabfb9; border-radius: 4px; background: white; }
        QPushButton:hover { background: #e1eeea; }
        QPushButton#primary { color: white; background: #176451; border-color: #176451; }
        QPushButton:disabled, QPushButton#primary:disabled { color: #667d76; background: #e9eeec; border-color: #d3dfdb; }
        QTabBar::tab { padding: 8px 18px; background: #e6eeec; }
        QTabBar::tab:selected { background: white; }
        QProgressBar { border: 1px solid #c7d5d1; border-radius: 4px; text-align: center; background: white; }
        QProgressBar::chunk { background: #76bba5; }
    """)
    window = MainWindow(auto_scan=not args.smoke_test)
    window.show()
    if args.smoke_test:
        app.processEvents()
        if not window.grab().save(str(args.smoke_test)):
            raise OSError("无法保存界面截图")
        return 0
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
