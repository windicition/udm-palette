# 优动漫调色盘（UDM Palette）

给 **优动漫 PAINT 4.0.5（个人版）** 用的外部 OKLCH 色轮：在独立小浮窗里选颜色，
直接改优动漫当前前景色，并让它自己的颜色面板跟着同步。

本仓库只发布**源码**，是一个可以独立上传 GitHub 的干净仓库，包含项目两个阶段的成果：

| 阶段 | 目录 | 内容 |
| --- | --- | --- |
| 一、协议探针 | [`probe/`](probe) | CSP **Companion Mode** 协议探针（Python 包，30 个离线测试） |
| 二、调色盘应用 | [`app/`](app) | 直接读写优动漫进程内存的 OKLCH 色轮（PowerShell 面板 + C# 渲染 + Python 内存模块） |

> 早期的逆向草稿、数据 dump 和大体积内存镜像（`hint_frames.txt`、`model_big100.txt`、
> `outputs/mem_old.bin` 等）**不发布**，本仓库只保留上面两部分可独立阅读的源码。
> 原 `dist/UdmPalette/README.txt`（使用说明）已并入本文档，不再单独保留。

---

## 目录结构

```
udm-palette/
├─ README.md                 本文件
├─ LICENSE                   GPL-3.0 全文
├─ .gitignore
├─ app/                      第二阶段：调色盘应用源码
│  ├─ 启动调色盘.cmd          入口：请求管理员权限 → 启动 panel2.ps1
│  ├─ panel2.ps1             面板本体（无边框浮窗、拖拽、跟随、呼起/收起）
│  ├─ oklab.cs               OKLCH ↔ sRGB、色轮渲染、标记环、Win32 声明
│  ├─ gameid.ps1             识别正在运行的优动漫 / CLIP STUDIO PAINT（PowerShell）
│  ├─ game.py                同上（Python 版，供内存模块复用）
│  ├─ layout.py              PE 指纹、构建登记表、布局校验
│  ├─ builds.json            已登记构建（PE 指纹 → 偏移表）
│  ├─ icall.py               UI 线程调用器：把函数注入优动漫界面线程执行
│  ├─ icall.cmd              启动 icall.py（自动提权）
│  ├─ uicall.py              颜色面板控件定位与通知
│  ├─ commit.py              松手后的完整同步：走优动漫自己的设色函数
│  ├─ commit.cmd             启动 commit.py（自动提权）
│  ├─ fastset.py             拖动时的快速写入（常驻进程，单次约 22 µs）
│  ├─ fastset.cmd            启动 fastset.py（自动提权）
│  └─ probe3.py              进程内存读写 / 状态探查
└─ probe/                    第一阶段：CSP Companion 协议探针
   ├─ proto.py               协议常量、QR payload 编解码、加解密、帧、缩放（纯函数）
   ├─ client.py              Companion 客户端：握手、心跳、读色、写色
   ├─ fake_csp.py            本地假 CSP 服务器，端到端离线测试用
   ├─ cli.py                 无界面探针 CLI
   ├─ memscan.py             进程内存扫描（依赖配套项目的 cspaccel，见「已知限制」）
   ├─ __init__.py / __main__.py
   ├─ tests/
   │  ├─ test_proto.py       协议层测试（19 个）
   │  └─ test_client.py      客户端端到端测试（11 个）
   └─ *.py                   逆向期间的分析工具（blockdiff2 / bytesdiff / diffcolor /
                             multienc / sweep / poke / ... 共 18 个）
```

`.ps1` / `.cs` 文件按原始字节保存（中文 `.ps1` 带 UTF-8 BOM）。
**不要用编辑器重存这些文件**：一旦丢掉 BOM，Windows PowerShell 5.1 会按 ANSI 解析中文而出错。

---

## 用法

### 阶段二：调色盘应用（`app/`）

**依赖**

- Windows（x64），优动漫 PAINT **4.0.5 个人版**（EX 版见「已知限制」）
- 自备 **Python 3.12**（本仓库不再自带 `runtime/`）
- `pip install keystone-engine`（生成注入用机器码；也可以把 `pylibs\` 放到 `app\` 同级或上一级）
- 运行需要**管理员权限**（读写目标进程内存），`.cmd` 会自动请求提权

**启动**

1. 双击 `app\启动调色盘.cmd`；
2. 确认 UAC 提权，右下角出现常驻小浮窗；
3. 首次启动约 1 秒做指针扫描，之后走缓存。

`icall.cmd` / `commit.cmd` / `fastset.cmd` 会按顺序找 Python：先找
`app\runtime\python.exe`（如果你自己放了便携运行时），再找 `PATH` 里的 `python`。
两个都没有时会打印明确错误。

**用法**

1. 右下角小浮窗 = 常驻状态，显示优动漫当前前景色；
2. 在优动漫里 `Alt+左键` 吸色 → 大面板自动弹出并显示吸到的颜色；
3. 拖色轮 / 拖右侧明度条 → 优动漫的画笔颜色实时跟着变；
4. 在画布上落笔 → 大面板自动收起，只剩小浮窗；
5. 点小浮窗 → 重新呼出大面板。

**色轮说明**：角度 = 色相，半径 = 彩度。彩度超出 sRGB 能表示的范围时显示灰色；
白圈标当前颜色，当前色超色域时白圈贴在色域边界上。

**补充工具**

- 查看某个 exe 的 PE 指纹与登记情况：
  `python app\layout.py <UDMPaintPRO.exe 的完整路径>`，
  或先设置环境变量 `UDM_EXE` 指向主程序再运行 `python app\layout.py`。
- 想给新构建补登记：跑一次 `icall.cmd warm`，看输出的 `build` / `layout` 两行。
- 控制台是 GBK（cmd 默认编码）时，`layout.py` 打印 `®` 可能抛 `UnicodeEncodeError`；
  先 `chcp 65001`，或设 `PYTHONUTF8=1`。

### 阶段一：CSP Companion 协议探针（`probe/`）

`probe` 是对 CSP **Companion Mode**（手机 App 与桌面版之间的局域网协议）的独立实现，
用于在没有手机的情况下研究、验证协议本身。协议为**逆向观察所得**，不是官方规范。

离线测试（不需要优动漫，也不需要第三方库）：

```bat
cd probe
python tests\test_proto.py     :: 19 passed
python tests\test_client.py    :: 11 passed
```

`tests\` 不是包，所以**不要**用 `python -m unittest discover`，请像上面这样分别直接运行
两个测试文件（`-m discover` 会 0 tests 或 `ImportError`）。

命令行探针（需要能读优动漫进程，需管理员权限）：

```bat
python -m probe payload      :: 从预览图 / 进程内存里捞二维码里的 QR payload
python -m probe check        :: 连接、握手、读一次颜色
python -m probe bench --n 200:: 量往返延迟
python -m probe watch        :: 盯着颜色变化
```

`cli.py`、`memscan.py` 等做内存扫描的模块会 `from cspaccel import win32` ——
那是配套 UDM-Accel 项目里的 Win32 层，**没有**打进本仓库（见下节）。

---

## 已知限制

- **只对优动漫 PAINT 4.0.5 有效**：内部偏移是硬编码的；别的版本必须先有登记项。
- **EX 版运行时未验证**：`builds.json` 里 EX 4.0.5.0 的偏移是由磁盘文件推导
  （RTTI 找虚表 + 特征码找函数）得到的，**没有在运行时验证过**，第一次用请看状态栏。
- `builds.json` 按 **PE 指纹**（`timestamp|SizeOfImage|文件大小`）登记构建，不认版本号。
  核对不通过的构建，状态栏显示「未登记的构建」，程序**不读也不写**。
- **内存修改有崩溃风险**：写的是另一个进程的内存，出问题可能直接让优动漫崩溃。
  请先保存工作，并在确认过版本 / 登记项后再用。
- **Companion 协议是逆向观察结果**，不是官方接口；官方固件更新后可能失效。
- `probe/` 中做内存扫描的工具（`cli.py`、`memscan.py` 及其依赖）需要配套
  配套的 `udm-accel` 仓库里的 `cspaccel` 包；单独 clone 本仓库时
  这些工具会报「找不到 cspaccel」，而 `proto.py` / `client.py` / `fake_csp.py`
  和两个测试文件不依赖它，可独立运行。要用这些工具，三选一：

  ```bat
  :: 1) 推荐：把两个仓库 clone 成同级目录，memscan.py 会自动向上两层找 udm-accel
  git clone https://github.com/<你的用户名>/udm-palette
  git clone https://github.com/<你的用户名>/udm-accel

  :: 2) 显式指定配套仓库位置
  set CSPACCEL_PATH=C:\path\to\udm-accel

  :: 3) 临时加 PYTHONPATH
  set PYTHONPATH=C:\path\to\udm-accel
  ```
- 本仓库不含 `runtime/`、`pylibs/`、`outputs/`、`work/`，也不含任何内存镜像 / dump 数据。

## 免责声明

- 本项目**仅用于个人学习与研究**，用于理解窗口程序的内存布局、色彩空间转换与局域网协议实现。
- 使用本项目需要你**自备合法授权的优动漫 PAINT / CLIP STUDIO PAINT 软件**。
- 本项目**不包含、不修改、也不绕过任何授权 / 激活 / DRM 机制**，不提供软件本体，
  不分发任何官方二进制或受版权保护的美术资源。
- 与本项目相关的操作会读写第三方软件的进程内存，**存在崩溃与数据丢失风险**；
  由此造成的一切后果由使用者自行承担。
- 与 CELSYS 无任何关联；相关商标归其各自所有者。

## 来源与致谢

- Companion Mode 协议常量的实现参考了 **[LumaPaletteCSP](https://github.com/andyubird/LumaPaletteCSP)**
  （GPL-3.0）的 `PROTOCOL.md`、`crypto.rs`、`framing.rs`，本仓库据此**独立重写**为 Python。
  感谢原作者对协议的实测与整理。
- 优动漫 / CLIP STUDIO PAINT 是 CELSYS 公司的产品。

## 许可证

本项目以 **GNU General Public License v3.0** 发布，全文见 [`LICENSE`](LICENSE)。
