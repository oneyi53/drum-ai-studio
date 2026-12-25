# DrumAI Studio Mac 双包版本与更新规范

生效：2026-12-25。适用：Mac 双包（小包 App + 引擎包 drumai-engine）。

## 1. 两个独立版本号

| 包 | 版本号 | 管什么 | 典型体积 |
|---|---|---|---|
| 小包 `DrumAI Studio.app` | `app_version`，如 0.2.0 | 界面、后端、谱面/导出、打包脚本 | 约 60–100 MB |
| 引擎包 `drumai-engine/` | `engine_version`，如 1.0.0 | Python 运行时、torch/demucs/drumscript/librosa、Rust 底鼓二进制与模型 | zip 约 550–750 MB |

两包独立编号、独立发布。加功能、改界面、修谱面，绝大多数只动小包；
只有换分析引擎/模型/运行时依赖时才动引擎包。

唯一版本源：`packaging/version.json`。改版本只改这一个文件，
构建时自动写入 App（`Contents/Resources/version.json`）、引擎包
（`drumai-engine/engine-version.json`）、Info.plist 和产物文件名，
不许在别处手写版本号。

## 2. 语义化版本规则（X.Y.Z）

- **Z（补丁）**：修 bug，不改行为接口。例：0.2.0 → 0.2.1。
- **Y（次版本）**：加功能，向后兼容。例：0.2.0 → 0.3.0。
- **X（主版本）**：不兼容变更。App 主版本升级通常伴随引擎最低版本抬升；
  引擎主版本升级意味着旧小包可能用不了新引擎。

引擎包同理：模型/依赖小修升 Z，加新分析能力升 Y，
换运行时大版本、改事件接口升 X。

## 3. 兼容矩阵

小包在 `version.json` 里声明它能用的引擎范围：

```json
{ "app_version": "0.2.0", "engine_version": "1.0.0",
  "min_engine": "1.0.0", "max_engine": "1.999.999" }
```

- `min_engine`：低于此版本的引擎太旧，不用。
- `max_engine`：高于此版本的引擎太新，不用。约定写成 `X.999.999`
  表示「X 代引擎都行，下一代不行」。
- 启动时 launcher 读引擎包里的 `engine-version.json` 做校验：
  - 兼容 → 用引擎 Python 启动，完整分析；
  - 不兼容或引擎包缺版本文件 → **不崩溃**，降级为无引擎模式
    （界面/工程/PDF 导出照常，分析提示引擎不可用），
    并给出人话提示（弹窗 + 日志），说明该下哪个版本的引擎包。
- 抬 `min_engine` 是发布决策：必须在 CHANGELOG 里写明
  「本版起需要引擎 ≥ A.B.C」，并同步提供对应引擎包下载。

当前矩阵：App 0.2.x ↔ 引擎 1.x（≥1.0.0）。

## 4. 发布命名

```
DrumAI-Studio-mac-arm64-v0.2.0.zip
drumai-engine-macos-arm64-v1.0.0.zip
SHA256SUMS.txt        （两个 zip 的 SHA256，一行一个）
```

- 文件名永远带版本号，不许覆盖同名文件重发；发错了升补丁号重发。
- GitHub Actions artifact 名与 zip 同名（带版本）。
- 正式发布打 tag：`app-v0.2.0` / `engine-v1.0.0`（两包分别打，
  只发小包就只打 app tag），在 GitHub Release 里挂对应 zip +
  SHA256SUMS.txt + CHANGELOG 本版条目。tag 必须指向构建所用提交。

## 5. 更新流程（用户视角）

### 只更新小包（常态，约 60–100 MB）
1. 下载 `DrumAI-Studio-mac-arm64-vX.Y.Z.zip`，核对 SHA256（见 §6）。
2. 解压，把新的 `DrumAI Studio.app` 拖到旧 App 所在位置覆盖
   （或先把旧 App 改名留作回滚，见 §7）。
3. 引擎包不用动，双击新 App 即可；首次打开右键→打开（未签名）。

### 更新引擎包（少数情况，约 550–750 MB）
1. 下载 `drumai-engine-macos-arm64-vA.B.C.zip`，核对 SHA256。
2. 解压得到 `drumai-engine/`，替换 App 旁边的旧 `drumai-engine/`
   （或 `~/Library/Application Support/DrumAI Studio/engine`）。
3. 若 CHANGELOG 标注了引擎最低版本变化，小包和引擎包要配套更新，
   顺序不限，启动校验会兜底提示。

### 数据不动
工程数据、模型权重在 `~/Library/Application Support/DrumAI Studio/`，
更新两包都不碰它，不用备份迁移（但大版本前建议手动备份该目录）。

## 6. 下载校验

每个 Release/构建附 `SHA256SUMS.txt`。下载后核对：

```bash
shasum -a 256 -c SHA256SUMS.txt   # 两行都显示 OK 才解压
```

对不上就重新下载，不要解压使用。发布方在交付消息里同时给出
SHA256 明文，与文件互相印证。

## 7. 回滚

- 保留上一版：更新前把旧 `DrumAI Studio.app` 改名为
  `DrumAI Studio-v旧版.app`，旧引擎目录改名为 `drumai-engine-v旧版`，
  确认新版好用后再删。
- 新版有问题：删新 App，把旧 App 改回原名即可；引擎同理。
  数据目录与版本无关，回滚不丢工程。
- 回滚后把问题版本号和启动日志
  （`~/Library/Application Support/DrumAI Studio/last-launch.log`）
  发回维护者。

## 8. CHANGELOG 约定

文件：`packaging/CHANGELOG.md`，最新在上。每次发版加一节：

```markdown
## App 0.3.0（2026-01-15）
- 新增：段落标记
- 修复：连梁跨拍
- 需要引擎 ≥ 1.0.0（不变）

## Engine 1.1.0（2026-01-15）
- 变更：……
```

条目只写用户能感知的变化和兼容要求，不写内部过程。
没有引擎变更就不写 Engine 节。

## 9. 发布检查清单（维护者）

1. 改 `packaging/version.json`（只改该升的那个版本号/兼容范围）。
2. 写 CHANGELOG 本版条目。
3. 推分支触发 `build-mac-app`，等两道冒烟全绿
   （无引擎降级、带引擎完整）。
4. 下载 artifact，核对文件名版本号、SHA256SUMS 与日志打印版本一致。
5. 打 tag（`app-vX.Y.Z` / `engine-vA.B.C`），建 Release 挂 zip +
   SHA256SUMS.txt + CHANGELOG 条目。
6. 交付消息：下载链接单独发（裸链接 + 代码块），附 SHA256 和
   「只需更新小包/需配套引擎包」一句话说明。
