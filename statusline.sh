#!/bin/bash
# Claude Code Status Line (Simplified)
# Account | Model | Context | In/Out | Remaining

input=$(cat)

# Extract data
model=$(echo "$input" | jq -r '.model.display_name // "Unknown"')
total_input=$(echo "$input" | jq -r '.context_window.total_input_tokens // 0')
total_output=$(echo "$input" | jq -r '.context_window.total_output_tokens // 0')
context_size=$(echo "$input" | jq -r '.context_window.context_window_size // 200000')
used_pct=$(echo "$input" | jq -r '.context_window.used_percentage // 0')

used_tokens=$((total_input + total_output))
current_used=$(awk "BEGIN {printf \"%.0f\", ($used_pct * $context_size) / 100}")
remaining_tokens=$((context_size - current_used))
[ "$remaining_tokens" -lt 0 ] && remaining_tokens=0

# アカウント（起動したときの CLAUDE_CONFIG_DIR で決まる。c は main、ca は alpha）
config_dir="${CLAUDE_CONFIG_DIR%/}"
case "$config_dir" in
  "" | "$HOME/.claude") account="main" ;;
  *) account="$(basename "$config_dir")"; account="${account#.claude-}" ;;
esac
case "$account" in
  main) account_color=$'\e[97;44m' ;;   # 白の字に青
  alpha) account_color=$'\e[30;43m' ;;  # 黒の字に黄
  *) account_color=$'\e[97;100m' ;;     # 白の字に灰色
esac

# Format number with k/M suffix
fmt() {
  local n=$1
  if [ "$n" -ge 1000000 ] 2>/dev/null; then
    awk "BEGIN {printf \"%.1fM\", $n/1000000}"
  elif [ "$n" -ge 1000 ] 2>/dev/null; then
    awk "BEGIN {printf \"%.1fk\", $n/1000}"
  else
    echo "${n:-0}"
  fi
}

# Performance zone indicator
pct_int=$(awk "BEGIN {printf \"%.0f\", ${used_pct:-0}}" 2>/dev/null || echo "0")
if [ "$pct_int" -ge 90 ]; then
  perf="🔴 Critical"
elif [ "$pct_int" -ge 70 ]; then
  perf="🟠 Warning"
elif [ "$pct_int" -ge 50 ]; then
  perf="🟡 Caution"
else
  perf="🟢 Good"
fi

# Output (1 line)
printf "%s %s \e[0m 🤖 %s │ 📊 %s/%s %d%% %s │ ⬇%s ⬆%s │ 💡残%s" \
  "$account_color" \
  "$account" \
  "$model" \
  "$(fmt $current_used)" \
  "$(fmt $context_size)" \
  "$pct_int" \
  "$perf" \
  "$(fmt $total_input)" \
  "$(fmt $total_output)" \
  "$(fmt $remaining_tokens)"
