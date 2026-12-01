#!/bin/sh
# 只打印邮箱匹配行，不打印任何其他凭据内容（python3 缺失时的兜底）
grep -rhoE '[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}' "$HOME/.gemini" --include='*.json' --include='*oauth-token*' 2>/dev/null | sort -u