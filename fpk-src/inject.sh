#!/bin/sh
# FNvideo-HDMI 2.0.2 · 原生影视首页注入 / 回滚（幂等，可反复执行）
#
# 用法（NAS 上以 root 运行）：
#   sh inject.sh              注入（已注入则跳过）
#   sh inject.sh --rollback   移除注入的那一行，恢复原状
#   sh inject.sh --check      只检查，不动文件
#
# 做的只有一件事：在 index.html 的 </body> 前插入 1 行 <script>。
# 不复制任何前端资产，不改动其余字节。
set -u

TARGET="${FNTV_INJECT_TARGET:-/usr/local/apps/@appcenter/trim.media/static/index.html}"
MARK='/*fnvideo-hdmi*/'
PORT="${FNTV_PORT:-8787}"
MODE="${1:-inject}"

if [ ! -f "$TARGET" ]; then
  echo "目标不存在: $TARGET"
  exit 2
fi

python3 - "$TARGET" "$MARK" "$PORT" "$MODE" <<'PY'
import os, re, sys, shutil, time

target, mark, port, mode = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]

TPL = ('<script>%s(function(){var s=document.createElement("script");'
       's.src="//"+location.hostname+":%s/hdmi-cast.js?v=9";'
       'document.head.appendChild(s);})();</script>')
snippet = TPL % (mark, port)

with open(target, 'r', encoding='utf-8', errors='replace') as f:
    html = f.read()

has = mark in html

if mode in ('--check', 'check'):
    print('注入状态: %s' % ('已注入' if has else '未注入'))
    print('目标文件: %s' % target)
    sys.exit(0)

if mode in ('--rollback', 'rollback'):
    if not has:
        print('无需回滚：未找到注入标记')
        sys.exit(0)
    new = re.sub(r'<script>' + re.escape(mark) + r'.*?</script>', '', html, flags=re.S)
    action = 'rollback'
else:
    if has:
        print('已注入，跳过')
        sys.exit(0)
    if '</body>' in html:
        new = html.replace('</body>', snippet + '</body>', 1)
    else:
        new = html + snippet
    action = 'inject'

bak = target + '.fntv.bak'
if not os.path.exists(bak):
    shutil.copy2(target, bak)
    print('已备份 -> %s' % bak)

tmp = target + '.fntv.tmp'
with open(tmp, 'w', encoding='utf-8') as f:
    f.write(new)
try:
    st = os.stat(target)
    os.chown(tmp, st.st_uid, st.st_gid)
    os.chmod(tmp, st.st_mode & 0o7777)
except Exception:
    pass
os.replace(tmp, target)

print('完成: %s（%s，%d -> %d 字节）' % (action, target, len(html), len(new)))
PY

exit $?