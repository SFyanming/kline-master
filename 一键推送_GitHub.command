#!/bin/bash
# 一键提交并推送到 GitHub（安全版）
# 由 github-publisher skill 生成：使用前替换 SFYanming / kline-master / /tmp/kline_github/kline-master 三个占位符
# 用法：把本文件拖进终端回车 → 输入 Token → 自动完成「提交+推送」
# 安全：Token 输入不回显、不写入任何配置文件、不出现在屏幕上

# ===== 生成时需替换的配置 =====
OWNER="SFYanming"
REPO="kline-master"
REPO_DIR="/Applications/WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/vendor/sandbox-center-runtime-kit/zsh-macos/bin"

cd "$REPO_DIR" || { echo "找不到仓库目录：$REPO_DIR"; read -r -p "按回车关闭…"; exit 1; }

echo "=========================================="
echo "  一键更新 GitHub · $OWNER/$REPO"
echo "=========================================="
echo

# ---------- 第 1 步：检测并提交改动 ----------
if [ -z "$(git status --porcelain)" ]; then
  echo "① 检测改动：没有新改动，跳过提交。"
else
  echo "① 检测改动：发现新改动，正在自动提交…"
  git status --short | sed 's/^/     /' | head -20
  git add -A
  MSG="update: $(date '+%Y-%m-%d %H:%M')"
  git commit -m "$MSG" -q
  if [ $? -eq 0 ]; then echo "   已提交：$MSG"; else echo "   ⚠ 提交失败，仍尝试推送。"; fi
fi
echo

# ---------- 第 2 步：输入 Token（静默，不回显） ----------
printf "② 请输入 GitHub Token（ghp_ 开头，输入时不显示是正常的）："
read -s -r TOKEN
echo

if [ -z "$TOKEN" ]; then
  echo "没有输入 Token，已取消（改动仍在本地，下次再推即可）。"
  read -r -p "按回车键关闭…"; exit 1
fi

case "$TOKEN" in
  ghp_*|github_pat_*) ;;
  *) echo "Token 格式不对：应以 ghp_ 开头。输入长度 ${#TOKEN} 字符，请检查复制是否完整。"
     read -r -p "按回车键关闭…"; exit 1 ;;
esac

# ---------- 第 3 步：推送（不用 -u，避免把 token 写进配置） ----------
echo "③ 正在推送到 GitHub…"
git push "https://${OWNER}:${TOKEN}@github.com/${OWNER}/${REPO}.git" main
RC=$?

# 兜底清理：确保任何位置都不残留 Token
git config branch.main.remote origin 2>/dev/null
if grep -q 'ghp_' .git/config 2>/dev/null; then
  sed -i '' '/ghp_/d' .git/config 2>/dev/null
  git config branch.main.remote origin 2>/dev/null
  git config branch.main.merge refs/heads/main 2>/dev/null
fi

echo
if [ $RC -eq 0 ]; then
  echo "✅ 推送成功！去 https://github.com/${OWNER}/${REPO} 刷新查看"
  echo "   （Token 仅用于本次推送，未保存到本机任何文件）"
else
  echo "❌ 推送失败。请检查："
  echo "  1) Token 是否复制完整（ghp_ 开头，无空格）"
  echo "  2) Token 生成时是否勾选 repo 权限"
  echo "  3) Token 是否属于 $OWNER 账号"
  echo "  4) 分支名是否为 main（本脚本固定推 main）"
  echo "  （改动已提交在本地，修正后重跑本脚本即可）"
fi
echo
read -r -p "按回车键关闭…"
