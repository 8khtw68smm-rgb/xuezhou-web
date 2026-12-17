# 缪斯 Muse · 大学生期末 AI 助教

纯 Python 标准库后端 + 单文件前端，零第三方依赖。

面向大学生的期末备考助教：输入科目 → 自动检索开放教材与题库 → 按题型分值拆考点 → 分层精讲与练习。

## 在 Codespace 里启动
容器启动时会自动执行 `.devcontainer/devcontainer.json` 的 `postStartCommand`，把后端拉在 8787 端口。
若没起来，手动执行：

```bash
cd /workspaces/xuezhou && nohup python3 proxy.py > /tmp/xz.log 2>&1 &
```

然后把 8787 端口设为 Public（Codespace → Ports → 右键 → Port Visibility → Public）。

## 本地运行
```bash
PAGE_DIR=. PAGE_INDEX=index.html RES_INDEX=$PWD/data/resources.json python3 proxy.py
```

## 配置
环境变量见 `.devcontainer/devcontainer.json`：上游 API、模型白名单、单次 1 万 token / 每天 6 万 token / 80 次限额。
