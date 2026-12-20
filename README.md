# AIC Master

AIC Master 是面向 ArtInChip D125 和 D211 的 USB SPI NOR 烧录和备份工具。Windows x64 包包含 PyQt6 界面 `AICMaster.exe`、命令行 `AICMaster-cli.exe`、USB 库和 AIC Master SRAM 代理。将压缩包完整解压后即可启动。选择现有的 WinUSB 设备即可连接。 [下载发行包](https://github.com/yunqinglt/aicmaster/releases)

| SoC | BootROM | SPI NOR | 实板验证 |
| --- | --- | --- | --- |
| D125 | `25-11-10 10:01` | SPI0 / PB，`C22017`，8 MiB | 已完成全片备份与复读。 |
| D211 | `2023-02-27 21:26:44` | SPI1 / PD，`EF4019`，32 MiB | 已完成识别和跨 16 MiB 边界复读、NOR rootfs 擦写和读回校验，CH347 复位后 Linux 正常启动。 |

两款代理的擦写路径已通过模拟测试。D211 使用同版 SRAM 代理及命令行烧录逻辑实际改写 57 个扇区，62 个目标扇区均通过读回校验，复位后 Linux 读取的完整 12 MiB rootfs 分区与目标镜像 SHA-256 一致。D125 擦写和立即复位尚待实板验证。

## 使用

- 在 BOOT 模式连接设备，选择 USB 端口。使用「读取 BootROM」查看芯片和 UID，或使用「识别 Flash」查看型号和容量。
- 「回读备份」可选择地址范围和复读方式，输出原始 `.bin` 与记录 SHA-256 和校验结果的 JSON。
- 「镜像与烧录」支持检查 AIC.FW `.img` 的组件和 CRC32，使用镜像 ENV 的 `MTD` 布局或板级 JSON 生成分区烧录计划，也可将原始 `.bin` 写到指定偏移。执行前会显示目标 UID 和地址范围。擦写后会回读核对。
- 「数据擦除」按目标 NOR 的擦除块大小处理指定区域。
- 「SD 卡镜像」将 MMC 类型 AIC.FW 包的目标组件导出成 GPT 磁盘镜像。分区布局须包含从 LBA 34 开始的 AIC 引导组件。 [Luban MMC 分区说明](https://aicdoc.artinchip.com/topics/sdk/boot/uboot-partition-config-luban.html)
- 「立即复位」使用选中设备的端口和 UID 核对目标。软件看到同一芯片的 BootROM USB 重新枚举后会确认复位。若设备启动后离开烧录模式，界面显示观察到的 USB 状态。

## 命令行

```powershell
.\AICMaster-cli.exe devices
.\AICMaster-cli.exe --port 2:6 info
.\AICMaster-cli.exe --port 2:6 probe
.\AICMaster-cli.exe --port 2:6 reset
.\AICMaster-cli.exe --port 2:6 backup backup.bin --offset 0 --length 0x10000
.\AICMaster-cli.exe inspect firmware.img
.\AICMaster-cli.exe flash --soc D211 firmware.img --layout layout.json --partition env
.\AICMaster-cli.exe erase --soc D125 --offset 0x10000 0x1000
.\AICMaster-cli.exe card-image mmc-firmware.img layout.json sd-card.img
```

`flash` 和 `erase` 默认生成计划。实际执行需要 `--execute --uid <设备 UID>`。连接多个设备时，用 `--port` 选择物理端口。`reset` 可选用 `--uid` 核对目标，返回 0 表示确认 BootROM 重新枚举，返回 2 表示观察窗口内未确认。

烧录、擦除、备份、镜像检查和 SD 卡镜像导出均显示实时进度。烧录和擦除以已完成核对的扇区计数，其他操作以处理字节数计数。命令行进度输出到 stderr，JSON 结果保留在 stdout。图形界面显示百分比和已完成数量。

## 板级分区表

`soc`、`product` 和 `device_id` 应匹配目标芯片、镜像产品名和存储控制器编号。`capacity` 指整个目标介质容量。每个分区用 `[起始偏移, 容量]` 表示，单位为字节。以下是 D211 `demo100_spi1_nor` 的布局示例。

```json
{
  "soc": "D211",
  "product": "demo100_spi1_nor",
  "device_id": 1,
  "capacity": 33554432,
  "partitions": {
    "spl": [0, 262144],
    "uboot": [262144, 1048576],
    "env": [1376256, 65536],
    "env_r": [1441792, 65536],
    "kernel": [1572864, 12582912],
    "rootfs": [14155776, 12582912]
  }
}
```

## 从源码运行和构建

```powershell
python -m pip install -r requirements.txt
python aicmaster_gui.py
python aicmaster.py --help
python -m unittest discover -s tests
python -m pip install pyinstaller
./build-windows.ps1
```

Windows 包生成在 `dist/AICMaster-Windows-x64.zip`。代理源码和经过校验的 `.bin` 文件位于 `agents/`。使用支持 RV32IMAC/ILP32 和 RV64IMAC/LP64 的工具链，设置 `CC` 与 `OBJCOPY` 后运行 `sh agents/build-agents.sh`，可在 `build/agents/` 生成代理并打印 SHA-256。上位机中的代理 SHA-256 可用于核对交付的二进制文件。
