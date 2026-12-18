# 本项目

接手先读 [README](README.md) 开头链接的当前版本接手指南，再按改动定位 `extension/` 源码和 `agent/` 回归脚本。版本以 `extension/blender_manifest.toml` 为准。

若项目根目录有 `AGENTS.local.md`，接手时一并读取。本机的交付与测试约定维护在该文件中。

教程目录 `tutorial/` 只有 `tutorial/proj/blender/` 纳入 Git 范围。讲稿、素材和其他工程文件留在本地。

所有修改都需要同步更新代码和对应文档，优先修订已有相关段落。功能变更时还需同步更新 `visualization/` 中受影响的可视化，使其与代码实际行为和对应文档一致。可视化文件原地更新，版本历史由 Git 管理。

各版本安装包通过 `agent/build_extension.ps1` 构建，归档在项目根目录的 `release/`。

- 用独立 Blender 5.2 LTS 进程和临时配置验证。基础回归为 `agent/verify_cache.py` 和 `agent/verify_pass_cache.py`。GUI 回归用 `agent/Run-PrivateBlenderProof.ps1`，避免干扰用户正在使用的实例。
