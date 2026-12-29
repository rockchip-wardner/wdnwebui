# wdn_ip_announce

wdnwebui 的板级辅助功能：开机或网络地址变化时，用中文播报有线/无线网卡的主 IPv4；无可用地址时提示“请检查网络配置”。

独立于网页服务，不修改 wdnwebui 代码、NetworkManager、防火墙或音频配置。

## 安装

从仓库根目录执行现有的安装脚本即可，它会同时部署本功能：

```bash
cd ~/.wardner/wdnwebui
sudo ./install_autostart.sh
```

安装脚本会：

1. 调用 `scripts/setup_tts_runtime.sh`，在 `/opt/wdn-ip-announce-tts/` 准备 Piper（含 `[zh]` 中文音素化依赖）、中文模型、`g2pW` 与分词器离线缓存；若已完整就绪则跳过下载。
2. 调用 `scripts/wdn_ip_announce/install.sh`，把程序安装到 `/opt/wdn-ip-announce/`，写入 `/etc/wdn-ip-announce.json`、systemd 单元和 `/usr/local/bin/wdn-ip-announce`，并启用开机启动。

只安装或卸载本功能（不影响 wdnwebui 服务）：

```bash
sudo ./scripts/wdn_ip_announce/install.sh
sudo ./scripts/wdn_ip_announce/uninstall.sh
```

`install_autostart.sh --uninstall` 会同时卸载 wdnwebui 相关单元和本功能。

## 使用

```bash
wdn-ip-announce replay                      # 立即重播
systemctl status wdn-ip-announce.service --no-pager
journalctl -u wdn-ip-announce.service -b --no-pager
sudo systemctl restart wdn-ip-announce.service
```

配置位于 `/etc/wdn-ip-announce.json`。`install.sh` 只在文件不存在时从 `config.example.json` 生成，升级不会覆盖已有配置。

## 语音规则

- 每张物理网卡只播一个主 IPv4：默认路由源地址优先，其次默认网关同网段地址、DHCP 地址、第一个地址。
- 数字 1 读“幺”；数字和“点”各自成段，段间固定插入 0.30 秒静音（`tts_sentence_pause_seconds`）。
- 单独的“点”使用从“点击”切出的 `dian.wav`；“九点”使用保留自然发音并在中间停顿的 `nine_dot.wav`，均在 `/opt/wdn-ip-announce-tts/assets/`。
- 其余数字由 Piper 的 `zh_CN-huayan-medium` 逐段合成；模型卡标注训练数据许可为 Unknown（模型仓库标注 MIT），模型卡随环境放在 `/opt/wdn-ip-announce-tts/models/MODEL_CARD`。

`scripts/gen_word_assets.py` 生成上述两个词素材；`setup_tts_runtime.sh` 仅在素材缺失时调用它。首次安装若 `/opt/wdn-ip-announce-tts` 不存在，需要网络下载 Piper 和模型；之后播报完全离线。

## 文件

```text
wdn_ip_announce/          服务、网络选择、语音分段、PipeWire 播放
scripts/setup_tts_runtime.sh  安装板端 Piper 环境、模型、词素材
scripts/gen_word_assets.py    生成 dian.wav / nine_dot.wav
systemd/wdn-ip-announce.service
config.example.json
install.sh / uninstall.sh
tests/                    选地址、状态机、排队、音量和语音分段单元测试
```

## 测试

```bash
python3 -m unittest discover -s tests -v
bash -n install.sh uninstall.sh scripts/setup_tts_runtime.sh
```
