#!/bin/sh
set -eu
cd "$(dirname "$0")"
target="$HOME/.local/bin/fdm"
mkdir -p "$HOME/.local/bin"
python3 fdm.py --version
if [ -f "$target" ]; then
    printf '当前版本：\n'
    "$target" --version 2>/dev/null || "$target" --help | head -n 8
    backup="$target.bak.$(date +%Y%m%d%H%M%S).$$"
    cp -p "$target" "$backup"
    printf '旧版备份：%s\n' "$backup"
fi
tmp=$(mktemp "$target.tmp.XXXXXX")
trap 'rm -f "$tmp"' EXIT HUP INT TERM
python3 - "$tmp" <<'PY'
import pathlib, sys, zipfile
with open(sys.argv[1], 'wb') as stream:
    stream.write(b'#!/usr/bin/env python3\n')
    with zipfile.ZipFile(stream, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for path in [pathlib.Path('fdm.py'), *sorted(pathlib.Path('fdm_lib').glob('*.py'))]:
            compile(path.read_bytes(), str(path), 'exec')
            archive.writestr(zipfile.ZipInfo(path.as_posix()), path.read_bytes())
        archive.writestr(zipfile.ZipInfo('__main__.py'), 'import runpy\nrunpy.run_module("fdm", run_name="__main__")\n')
PY
chmod 755 "$tmp"
"$tmp" --version
mv -f "$tmp" "$target"
printf '安装成功：%s\n' "$target"
case ":$PATH:" in *":$HOME/.local/bin:"*) ;; *) printf '%s\n' '请将 ~/.local/bin 加入 PATH';; esac
printf '%s\n' '现有 Docker 容器及数据卷未修改。'
