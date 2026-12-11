# -*- mode: python ; coding: utf-8 -*-
from pathlib import Path

from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH)
usb_data, usb_binaries, usb_imports = collect_all('libusb_package')
firmware = [(str(root / 'agents' / name), 'agents') for name in (
    'aicmaster_d125_read.bin', 'aicmaster_d125_nor.bin', 'aicmaster_d211_nor.bin',
)]


def analyze(script):
    analysis = Analysis(
        [str(root / script)],
        pathex=[str(root)],
        binaries=usb_binaries,
        datas=firmware + usb_data,
        hiddenimports=['usb.backend.libusb1', *usb_imports],
    )
    # Qt uses the Windows ICU API. Keep unrelated ICU DLLs from PATH out.
    analysis.binaries = [entry for entry in analysis.binaries
                         if Path(entry[0]).name.lower() != 'icuuc.dll'
                         and not Path(entry[0]).name.lower().startswith(('icudt', 'api-ms-win-core-'))]
    return analysis


gui = analyze('aicmaster_gui.py')
cli = analyze('aicmaster.py')
gui_exe = EXE(PYZ(gui.pure), gui.scripts, [], exclude_binaries=True, name='AICMaster', console=False, upx=False)
cli_exe = EXE(PYZ(cli.pure), cli.scripts, [], exclude_binaries=True, name='AICMaster-cli', console=True, upx=False)
bundle = COLLECT(gui_exe, cli_exe, gui.binaries, cli.binaries, gui.datas, cli.datas, upx=False, name='AICMaster')
