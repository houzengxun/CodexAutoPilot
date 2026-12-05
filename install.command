#!/bin/bash
# 双击我：给这台 Mac 做一次性适配（探测 Codex、装开机自启、建桌面 App）
set -u
cd "$(dirname "$0")" || exit 1
clear
echo "CodexAutoPilot 一键适配"
echo "（这个窗口会保留输出，装完按回车关闭）"
echo
./bin/cap setup
rc=$?
echo
if [ $rc -eq 0 ]; then
  echo "✅ 适配完成，桌面上的 CodexAutoPilot.app 可以直接双击使用。"
else
  echo "⚠️ 有项目没通过（看上面带 ✘ 的行），可以再跑一次，或执行 ./bin/cap doctor 看细节。"
fi
echo
read -r -p "按回车关闭…" _

exit "$rc"
