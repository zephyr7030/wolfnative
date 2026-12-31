# WolfNative

将使用 Direct3D 11 的 64 位 Windows 程序离线重编译为 iOS arm64 应用（未签名 IPA）的桌面构建器，支持 Windows 与 macOS（Apple 芯片）。基于 Tauri v2（Rust + React/TypeScript），构建所需组件全部内置。

> **重要说明**：本工具只包含通用构建编排界面与校验逻辑，**不包含任何游戏文件、资源、着色器、IPA 产物或 Apple 专有 SDK**。详见 [DISCLAIMER.md](DISCLAIMER.md)。

## 下载

见 [Releases](https://github.com/zephyr7030/wolfnative/releases)。本项目为技术展示，不保证任何程序能够转换或运行。macOS 版仅在自动化环境中通过构建测试，未在实体 Mac 上验证。

## 功能

- **选择程序即可开始**：选择游戏的 `.exe` 后自动检查能否移植，并生成配置 `profiles/<id>/profile.toml`。配置只含数据，构建时不执行配置目录中的任何脚本。
- **明确的支持范围**：仅支持 64 位、使用 Direct3D 11、代码未加密或加壳的程序；不满足时停止，不提供继续选项。检查依据节名、熵、入口和导入表等特征，可能漏判或误判。
- **不提供 Steam**：`steam_api64.dll` 的接口一律返回“未初始化、未拥有”。必须依赖 Steam 的程序无法运行。
- **一键构建**：由 `toolchain/tools/program.py` 按顺序执行：
  1. `catalog`（函数目录恢复）
  2. `lift`（x86-64 → C）
  3. `dump`（在本机无界面运行重编译结果，导出游戏创建的着色器；在“高级”中指定了着色器目录时跳过。macOS 上无法运行 Windows 程序，只提取程序文件中内嵌的着色器）
  4. `shaders`（离线着色器流水线：DXBC → SPIR-V → MSL）
  5. `ios`（交叉编译并生成未签名 `*-arm64.ipa`）
- **免责条款**：构建器界面与生成的 IPA 均以满屏水印显示 `toolchain/host/notice.txt`。条款编译进 iOS 运行时，由最终出图的着色器写入每一帧；修改该文件后须重新生成运行时。
- **未签名、未验证**：生成的 IPA 未签名，也未经运行验证。
- **导入游戏数据**：自行签名并安装 IPA 后，可在“文件”App 中将资源包（构建器导出，或整个游戏目录的 zip）放入应用文件夹，应用的开始界面会自动解压并显示进度；也可用 USB 把 `profile.toml` 的 `[import]` 所列文件写入应用的 `Documents/assets`。仅用 Python 标准库实现，中断后可续传；Windows 需有 Apple Devices 或 iTunes 提供的设备服务。
- **实时构建日志**：流式输出 stdout/stderr，可复制，可随时停止。

## 组件

| 组件 | 说明 |
|---|---|
| `toolchain/`（GPL-3.0） | 重编译工具链，随包内容由 `packaging/build.py` 的白名单决定；含 `pcrecomp`（MIT）的 5 个模块与运行时头文件 |
| Python 3.13、`pefile`、`capstone` | 内置 |
| LLVM 22（`clang`、`ld64.lld`） | 内置，Apache-2.0 with LLVM Exceptions |
| `x2_msl`、`vkd3d-compiler` | 内置，着色器 DXBC → SPIR-V → MSL |
| iOS 运行时（`runtime/ios`） | 内置，由 `toolchain/` 自有源码预编译，附自写的 C 头文件与符号表，构建时不需要 iPhoneOS SDK |
| Windows 宿主（`runtime/host`） | 仅 Windows 版内置，用于导出着色器，不需要显卡 |
| Apple Metal 工具 | 可选。缺少时 IPA 携带 MSL 源码，由设备在首次启动时编译（iPad M5 实测 800 条管线约 21 秒，之后有系统缓存） |
| 游戏 | 用户自备，不随包分发 |

首次启动时解出内置组件（约 230 MB）：Windows 绿色版在 exe 旁的 `WolfNative-data/`（所在位置只读时为 `%LOCALAPPDATA%`），macOS 在 `~/Library/Application Support/WolfNative-data/`。配置与构建产物也在其中，删除该目录即完成清理。Windows 需有 WebView2（Windows 11 自带）。

macOS 版未经公证，首次打开时需在“系统设置 › 隐私与安全性”中允许。

## 开发与打包

前置条件：Rust、Node.js（含 npm）。

```bash
npm install
npm run tauri dev      # 开发模式

py packaging/build.py portable     # 单文件绿色版 -> dist-release/WolfNative.exe
py packaging/build.py installer    # 安装包 -> dist-release/
python3 packaging/build.py mac     # macOS 应用（dmg） -> dist-release/
```

Windows 打包前需备好 `runtime/python/`、`runtime/bin/x2_msl.exe`、`runtime/bin/vkd3d-compiler.exe`（后者用 `packaging/build_vkd3d.py` 生成）、`runtime/ios/`、`runtime/host/` 和本机 LLVM 22。macOS 的组件由 `packaging/mac_runtime.py` 一次备齐。

`runtime/ios/` 与 `runtime/host/` 均与 `toolchain/` 源码绑定，源码变动后须重新生成，否则打包会中止：

- `runtime/host/`：`py toolchain/tools/host_native.py --out runtime/host`（需 MSVC）
- `runtime/ios/`：在 macOS 上由 `packaging/mac_runtime.py` 用 Xcode 的 SDK 生成；公开发布时应使用工作流产物 `ios-runtime`

工作流 `.github/workflows/macos.yml`（手动触发）在 GitHub 的 macOS 机器上生成 dmg 与 `ios-runtime`，并用自写测试程序走一遍完整构建。

运行单元测试：

```bash
cargo test --manifest-path src-tauri/Cargo.toml
```

## 许可证

整体按 [GPL-3.0](LICENSE) 发布。启动器外壳代码（`src/`、`src-tauri/`）另可按 [MIT](src/LICENSE) 使用；`toolchain/` 为作者自有的 `x2ios` 工具链，遵循 GPL-3.0。`toolchain/build/upstream/` 下的 `pcrecomp` 为 MIT、`spirv-cross` 为 Apache-2.0；随包的 LLVM 为 Apache-2.0 with LLVM Exceptions，`vkd3d-compiler` 为 LGPL-2.1-or-later（源码与提交号见 `packaging/licenses/vkd3d.txt`）。
