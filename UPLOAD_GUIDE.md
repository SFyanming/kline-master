# 上传与更新指南

## 一、首次上传到 GitHub（网页方式，最简单）

1. 打开 https://github.com/new
2. Repository name 填：`kline-master`
3. 选择 **Public**（公有仓库）
4. **不要**勾选 "Add a README"（本仓库已含 README）
5. 点 "Create repository"
6. 建好后按页面提示，用下面「命令行方式」把本地仓库推上去

## 二、首次上传到 GitHub（命令行方式）

本目录已初始化好 git 并提交。推送只需两步：

```bash
cd <本目录路径>
# 生成 GitHub Personal Access Token（classic，勾选 repo）：
# github.com → Settings → Developer settings → Personal access tokens → Tokens (classic) → Generate new token
bash push_to_github.command
```

运行脚本后，提示输入 Token 时粘贴即可（输入时不显示字符属正常）。Token 不会保存到任何文件。

## 三、日常更新（代码有改动后）

把改动同步到本目录后，双击 `push_to_github.command`，脚本会自动提交并推送。

## 四、同步到阿里云云效

GitHub 是主仓库，云效是镜像。同步在腾讯云服务器（118.25.46.83）定时执行：

- 机制：从 GitHub 克隆 → 强制覆盖推送到云效
- 清单：服务器 `/home/ubuntu/heima/sync_repos.list`（每行一个仓库名）
- 频率：每天 9:00、21:00 各一次
- 云效地址模板：`https://codeup.aliyun.com/688c1e23ddcdb4ded6017b10/SFyanming/kline-master.git`

> 注意：**不要在云效改代码**，下次同步会被 GitHub 版本覆盖。

## 五、安全说明

- 本仓库零密钥、零 Token、零公网 IP，全部为公开行情接口
- 学员访问域名 `key.yanming.site` 为公开入口，正常保留
- 任何凭据都不要提交进仓库；如不慎泄露请立即在 GitHub Settings 撤销并重建
